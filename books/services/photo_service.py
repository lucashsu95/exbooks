import io
import logging
import os

from django.core.exceptions import ValidationError
from django.core.files.images import ImageFile
from PIL import Image, ImageOps

logger = logging.getLogger(__name__)

MAX_SIZE_MB = 5
MAX_SIZE_BYTES = MAX_SIZE_MB * 1024 * 1024
ALLOWED_EXTENSIONS = {".jpg", ".jpeg", ".png"}
ALLOWED_MIME_TYPES = {"image/jpeg", "image/png"}
# Pillow 解碼器白名單：與副檔名／MIME 一致只收 JPG / PNG
# （cover_service 也引用這個常數，兩邊允許的格式不會分歧）
ALLOWED_IMAGE_FORMATS = ("JPEG", "PNG")

# 解壓炸彈防護（#7）：解碼前先擋，避免單一請求吃掉容器記憶體。
# 上傳檔大小與 nginx client_max_body_size 一致。
MAX_UPLOAD_BYTES = 10 * 1024 * 1024
# 總像素上限約 2400 萬（約 6000×4000，涵蓋一般手機與相機原圖）；
# 8192×8192 這類圖解碼要數百 MB，一律拒絕。
MAX_PIXELS = 24_000_000
MAX_SIDE = 8192
# 解碼後立刻縮到這個長邊，後續轉向、轉 RGB、壓縮都在小圖上做，不再多份大圖副本。
MAX_OUTPUT_SIDE = 2560


def check_photo_quota(existing_count, new_photos, limit):
    """
    照片張數上限（#7）：在處理任何一張之前就擋，避免一次塞大量圖片。

    Returns:
        list: 新照片（已轉成 list，方便呼叫端再迭代）
    """
    new_photos = list(new_photos)
    if existing_count + len(new_photos) > limit:
        raise ValidationError(
            f"照片最多 {limit} 張（已有 {existing_count} 張，"
            f"這次上傳 {len(new_photos)} 張）。"
        )
    return new_photos


def validate_and_process(image_file):
    """
    驗證並處理書況照片。
    1. 驗證格式 (JPG/PNG)
    2. 驗證大小 (最大 5MB)
    3. 處理 EXIF 旋轉
    4. 自動壓縮 (若超過限制或為了節省空間)
    5. 返回處理後的 ImageFile
    """
    # 1. 驗證副檔名
    ext = os.path.splitext(image_file.name)[1].lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise ValidationError(f"不支援的檔案格式：{ext}。僅支援 JPG 和 PNG。")

    logger.debug(
        "validating photo",
        extra={
            "filename": image_file.name,
            "size": image_file.size,
            "mime": image_file.content_type,
        },
    )

    # 2. 驗證 MIME type（含 iOS 降級方案）
    mime_type = image_file.content_type
    if mime_type not in ALLOWED_MIME_TYPES:
        # iOS Safari 有時會發送 application/octet-stream，此時根據副檔名推測
        if mime_type == "application/octet-stream" and ext in {".jpg", ".jpeg", ".png"}:
            if ext in {".jpg", ".jpeg"}:
                mime_type = "image/jpeg"
            elif ext == ".png":
                mime_type = "image/png"
        else:
            raise ValidationError(f"不支援的 MIME 類型：{mime_type}。")

    # 3. 上傳檔大小（解碼前就擋，不讓超大檔進到 Pillow）
    if image_file.size is not None and image_file.size > MAX_UPLOAD_BYTES:
        raise ValidationError(
            f"圖片檔案太大（上限 {MAX_UPLOAD_BYTES // (1024 * 1024)}MB）。"
        )

    # 4. 只讀檔頭檢查尺寸（Image.open 不會解碼像素）
    try:
        img = Image.open(image_file, formats=ALLOWED_IMAGE_FORMATS)
        width, height = img.size
    except Exception as e:
        raise ValidationError(f"無法開啟圖片檔案：{str(e)}")
    if width > MAX_SIDE or height > MAX_SIDE or width * height > MAX_PIXELS:
        raise ValidationError(
            f"圖片尺寸過大（{width}×{height}）。"
            f"總像素上限約 {MAX_PIXELS // 1_000_000} 百萬（例如 6000×4000）。"
        )

    # 5. 解碼並先縮小：JPEG 用 draft 直接以縮小比例解碼；其他格式解碼後立刻縮圖
    try:
        img.draft("RGB", (MAX_OUTPUT_SIDE, MAX_OUTPUT_SIDE))
        img.thumbnail((MAX_OUTPUT_SIDE, MAX_OUTPUT_SIDE), Image.Resampling.LANCZOS)
    except Exception as e:
        raise ValidationError(f"無法開啟圖片檔案：{str(e)}")

    # 6. 處理 EXIF 旋轉
    img = ImageOps.exif_transpose(img)

    # 7. 統一轉換為 RGB (處理 RGBA 或 P 模式，並準備轉存為 JPEG)
    if img.mode in ("RGBA", "P"):
        # 建立白色背景以處理透明度
        background = Image.new("RGB", img.size, (255, 255, 255))
        if img.mode == "RGBA":
            background.paste(img, mask=img.split()[3])
        else:
            background.paste(img)
        img = background
    elif img.mode != "RGB":
        img = img.convert("RGB")

    # 8. 壓縮處理
    output = io.BytesIO()
    quality = 85

    # 初始儲存為 JPEG
    img.save(output, format="JPEG", quality=quality, optimize=True)

    # 如果仍然超過 5MB，降低品質
    while output.tell() > MAX_SIZE_BYTES and quality > 30:
        quality -= 10
        output = io.BytesIO()
        img.save(output, format="JPEG", quality=quality, optimize=True)

    # 如果品質降到 30 還是太大，縮小尺寸
    if output.tell() > MAX_SIZE_BYTES:
        while output.tell() > MAX_SIZE_BYTES:
            width, height = img.size
            if width <= 100 or height <= 100:
                break
            img = img.resize(
                (int(width * 0.8), int(height * 0.8)), Image.Resampling.LANCZOS
            )
            output = io.BytesIO()
            img.save(output, format="JPEG", quality=quality, optimize=True)

    # 最終檢查，如果還是太大 (極端情況)，拋出錯誤
    if output.tell() > MAX_SIZE_BYTES:
        raise ValidationError("圖片檔案太大，即使壓縮後仍超過 5MB 限制。")

    output.seek(0)

    # 建立新的 ImageFile，統一使用 .jpg 副檔名
    new_filename = os.path.splitext(image_file.name)[0] + ".jpg"

    logger.info(
        "photo processed",
        extra={
            "original_name": image_file.name,
            "final_size": output.tell(),
            "quality": quality,
        },
    )
    return ImageFile(output, name=new_filename)
