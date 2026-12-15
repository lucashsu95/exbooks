"""
書籍領域服務。

此模組封裝 SharedBook 的發布（publish）、編輯與狀態轉換邏輯，
使用 django-fsm 管理狀態。
Service 層負責：
- 權限檢查
- 跨 Model 事務協調
- 觸發 FSM 狀態轉換

副作用（通知）由 Signal 處理。
錯誤契約：失敗一律 raise ValidationError / PermissionDenied（訊息為
使用者可讀的中文）；View 層負責轉譯為 messages 與 HTTP 回應。
"""

import logging
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Any

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files import File
from django.core.files.storage import Storage
from django.core.files.uploadedfile import UploadedFile
from django.db import transaction
from django.utils import timezone
from django_fsm import can_proceed

from accounts.services.suspension_check import SUSPENDED_MESSAGE, is_suspended
from books.models import BookPhoto, OfficialBook, SharedBook, WishListItem
from books.services import cover_service
from books.services.isbn_service import (
    canonical_isbn,
    isbn_lookup_variants,
    verified_catalog_data,
)
from books.services.photo_service import check_photo_quota
from books.services.photo_service import validate_and_process as process_book_photo
from core.constants import MAX_PHOTOS_PER_BOOK
from deals.services.notification_service import (
    notify_book_available,
    recently_notified_wishers,
)

logger = logging.getLogger(__name__)

# ============================================================================
# 書籍上架/下架
# ============================================================================


def list_book(shared_book):
    """
    將書籍狀態從 S（暫不開放）切換為 T（可移轉），開放借閱。

    使用 FSM 狀態轉換：SUSPENDED → TRANSFERABLE

    副作用（由 Signal 處理）：
    - 記錄上架時間
    - 通知願望清單中的使用者

    Raises:
        ValidationError: 如果狀態轉換不允許
    """
    if not can_proceed(shared_book.list_for_transfer):
        raise ValidationError(
            f"只有「暫不開放」的書籍可以開放，目前狀態為「{shared_book.get_status_display()}」"
        )

    shared_book.list_for_transfer()
    # 記錄上架時間（在 save 之前設定）
    shared_book.listed_at = timezone.now()
    shared_book.save()

    # 通知願望書車中的使用者此書已可借閱；冷卻期內已通知過的人不再發（#22）
    already = recently_notified_wishers(shared_book.official_book)
    wish_items = (
        WishListItem.objects.filter(official_book=shared_book.official_book)
        .exclude(user_id__in=already)
        .select_related("user")
    )
    notified = 0
    for item in wish_items:
        notify_book_available(item.user, shared_book)
        notified += 1

    logger.info(
        "book listed",
        extra={
            "book_id": shared_book.id,
            "owner_id": shared_book.owner_id,
            "wish_notified": notified,
            "wish_skipped_cooldown": len(already),
        },
    )


def suspend_book(shared_book):
    """
    將書籍狀態從 T（可移轉）切換為 S（暫不開放），暫停接受借閱。

    使用 FSM 狀態轉換：TRANSFERABLE → SUSPENDED

    Raises:
        ValidationError: 如果狀態轉換不允許
    """
    if not can_proceed(shared_book.suspend):
        raise ValidationError(
            f"只有「可移轉」的書籍可以暫停，目前狀態為「{shared_book.get_status_display()}」"
        )

    shared_book.suspend()
    shared_book.save()

    logger.info("book suspended", extra={"book_id": shared_book.id})


# ============================================================================
# 發布（publish）/ 編輯 / 狀態切換
# ============================================================================


# 使用者可「補空白」的共用書目欄位，以及各欄位視同空白的值
# （分類的預設值「其他（未分類）」視同空白）。
_CATALOG_BLANK_VALUES: dict[str, frozenset[str]] = {
    "title": frozenset({""}),
    "author": frozenset({""}),
    "publisher": frozenset({""}),
    "category": frozenset({"", OfficialBook.Category.OTHER}),
}
CATALOG_FILLABLE_FIELDS = tuple(_CATALOG_BLANK_VALUES)


def _clean_catalog_value(value: object) -> str:
    return str(value or "").strip()


def _is_blank_catalog_value(field: str, value: object) -> bool:
    return _clean_catalog_value(value) in _CATALOG_BLANK_VALUES[field]


def _lock_official_book(official_book: OfficialBook) -> OfficialBook:
    """重新從資料庫取出並鎖住該 OfficialBook 列（需在 transaction 內呼叫）。"""
    return OfficialBook.objects.select_for_update().get(pk=official_book.pk)


def fill_blank_catalog_fields(
    official_book: OfficialBook, data: Mapping[str, Any]
) -> list[str]:
    """
    共用書目保護：既有 OfficialBook 只補空白欄位，不覆寫已有內容。

    OfficialBook 由多位 owner 的 SharedBook 共用，一般使用者發布同 ISBN
    或編輯自己的書時不能改掉別人看到的書目；更正既有內容由管理員在
    Django admin 處理。

    併發安全：以 select_for_update 鎖住並重新讀取該列後才判斷哪些欄位
    仍是空白，呼叫端手上的 instance 即使過時也不會覆寫別人剛補上的值；
    結束後把最新的書目欄位同步回 official_book。

    Returns:
        實際被補上的欄位名稱
    """
    with transaction.atomic():
        locked = _lock_official_book(official_book)
        filled = []
        for field in CATALOG_FILLABLE_FIELDS:
            incoming = _clean_catalog_value(data.get(field))
            if _is_blank_catalog_value(field, incoming):
                continue
            if _is_blank_catalog_value(field, getattr(locked, field)):
                setattr(locked, field, incoming)
                filled.append(field)
        if filled:
            locked.save(update_fields=[*filled, "updated_at"])

    for field in CATALOG_FILLABLE_FIELDS:
        setattr(official_book, field, getattr(locked, field))
    return filled


# 本次發布已寫入 storage 的檔案（storage, name），事務回滾時據以刪除
SavedFiles = list[tuple[Storage, str]]


@contextmanager
def _delete_saved_files_on_error() -> Iterator[SavedFiles]:
    """
    區塊內拋例外（事務已回滾）時，刪除區塊中已寫入 storage 的檔案，避免孤兒檔。

    Django 沒有 on_rollback 掛勾；呼叫端把 transaction.atomic() 放在此區塊內，
    例外穿出 atomic（回滾完成）後在這裡清檔，再原樣拋出。
    """
    saved: SavedFiles = []
    try:
        yield saved
    except BaseException:
        for storage, name in saved:
            try:
                storage.delete(name)
            except Exception:
                logger.exception("orphan cover cleanup failed", extra={"file": name})
        raise


def _save_cover(
    instance: OfficialBook | SharedBook,
    content: File,
    saved_files: SavedFiles | None,
) -> None:
    """把已處理的封面寫入 instance.cover_image 並只更新該欄位。"""
    field_file = instance.cover_image
    field_file.save(content.name, content, save=False)
    if saved_files is not None:
        saved_files.append((field_file.storage, field_file.name))
    instance.save(update_fields=["cover_image", "updated_at"])


def _download_cover_outside_transaction(
    isbn: str, uploaded_cover: UploadedFile | None, cover_url: str
) -> File | None:
    """
    在 transaction 外先下載 cover_url 的封面（#19）。

    下載是對外連線，可能被慢速回應拖住；放在 transaction 內會一直佔著 DB
    連線與 OfficialBook 的鎖。有上傳封面、沒有網址、或共用書目已有封面時
    不下載。下載或處理失敗只記錄日誌、回傳 None，不中斷發布。
    """
    if uploaded_cover or not cover_url:
        return None
    existing_cover = (
        OfficialBook.objects.filter(isbn=isbn)
        .values_list("cover_image", flat=True)
        .first()
    )
    if existing_cover:
        return None
    try:
        # SSRF 防護、總時限、圖片驗證與重新編碼（一律 .jpg），見 cover_service
        return cover_service.fetch_cover_image(cover_url, uuid.uuid4().hex)
    except Exception:
        logger.exception(
            "cover download failed",
            extra={"isbn": isbn, "cover_url": cover_url},
        )
        return None


def _attach_cover(
    official_book: OfficialBook,
    shared_book: SharedBook,
    uploaded_cover: UploadedFile | None = None,
    downloaded_cover: File | None = None,
    saved_files: SavedFiles | None = None,
) -> None:
    """
    附上封面（需在 transaction 內呼叫）。

    共用書目沒有封面時視同空白欄位：上傳檔（優先）或事先下載好的封面
    （見 _download_cover_outside_transaction）補到 OfficialBook。共用書目
    已有封面時，上傳檔只存到這一冊的 SharedBook，不取代其他人看到的
    共用封面；下載的封面則捨棄。

    上傳檔一律走書況照片的驗證／重新編碼流程（JPG/PNG、5MB、輸出 .jpg），
    不合法時 raise ValidationError。是否「仍為空白」在鎖住 OfficialBook 後
    重新判斷，併發發布不會互相覆寫封面。
    寫入的檔案記錄到 saved_files，供事務回滾時清除。
    """
    if uploaded_cover:
        processed = process_book_photo(uploaded_cover)
        locked = _lock_official_book(official_book)
        if locked.cover_image:
            _save_cover(shared_book, processed, saved_files)
        else:
            _save_cover(locked, processed, saved_files)
            official_book.cover_image = locked.cover_image.name
        return

    if downloaded_cover is None:
        return

    locked = _lock_official_book(official_book)
    if locked.cover_image:
        # 下載期間已有人補上共用封面：捨棄下載結果，不覆寫
        official_book.cover_image = locked.cover_image.name
        return
    _save_cover(locked, downloaded_cover, saved_files)
    official_book.cover_image = locked.cover_image.name


def _create_book_photo(shared_book, uploader, image):
    processed = process_book_photo(image)
    BookPhoto.objects.create(
        shared_book=shared_book,
        uploader=uploader,
        photo=processed,
    )


# 由外部書目查證覆寫的欄位（分類外部來源沒有，仍由使用者補空白）
VERIFIED_CATALOG_FIELDS = ("title", "author", "publisher")


def resolve_catalog_isbn(raw_isbn: str) -> tuple[str, OfficialBook | None]:
    """
    把使用者輸入的 ISBN 轉成共用書目的鍵，並找出既有書目。

    ISBN 先正規化成 13 碼並驗檢查碼（見 isbn_service.canonical_isbn），
    格式或檢查碼不對直接擋下。既有書目若是修正前以 10 碼建立的，沿用它的
    isbn，不另開一筆。

    Returns:
        (書目要用的 isbn, 既有的 OfficialBook 或 None)

    Raises:
        ValidationError: ISBN 格式或檢查碼不正確
    """
    isbn = canonical_isbn(raw_isbn)
    if isbn is None:
        raise ValidationError("ISBN 格式或檢查碼不正確，請確認後再發布。")
    existing = (
        OfficialBook.objects.filter(isbn__in=isbn_lookup_variants(isbn))
        .order_by("created_at")
        .first()
    )
    return (existing.isbn if existing else isbn), existing


def _apply_verified_catalog(
    official_book: OfficialBook, verified: Mapping[str, str]
) -> list[str]:
    """
    把查證到的書名、作者、出版社寫進「尚未查證」的共用書目，並標成已查證。

    未查證的書目是第一位發布者自填的，可能是搶先填的假資料；
    外部書目查得到時以外部資料為準。已查證的書目不會被改。
    """
    with transaction.atomic():
        locked = _lock_official_book(official_book)
        if locked.catalog_verified:
            changed: list[str] = []
        else:
            changed = [
                field
                for field in VERIFIED_CATALOG_FIELDS
                if verified.get(field) and getattr(locked, field) != verified[field]
            ]
            for field in changed:
                setattr(locked, field, verified[field])
            locked.catalog_verified = True
            locked.save(update_fields=[*changed, "catalog_verified", "updated_at"])
            if changed:
                logger.warning(
                    "unverified catalog corrected from external source",
                    extra={"official_book_id": locked.pk, "fields": changed},
                )
    for field in (*VERIFIED_CATALOG_FIELDS, "catalog_verified"):
        setattr(official_book, field, getattr(locked, field))
    return changed


def _new_catalog_defaults(
    data: Mapping[str, Any], verified: Mapping[str, str] | None
) -> dict[str, Any]:
    """新共用書目的欄位：查證得到就用外部資料，查不到才用使用者填的。"""
    defaults: dict[str, Any] = {
        "title": _clean_catalog_value(data["title"]),
        "author": _clean_catalog_value(data.get("author")),
        "publisher": _clean_catalog_value(data.get("publisher")),
        "category": data["category"],
        "catalog_verified": verified is not None,
    }
    if verified:
        for field in VERIFIED_CATALOG_FIELDS:
            if verified.get(field):
                defaults[field] = verified[field]
    return defaults


def publish_book(owner, data, photos=(), cover=None, cover_url=""):
    """
    發布（publish）：將一冊實體書上架為 SharedBook 並進入 TRANSFERABLE 狀態。

    完整流程：
    1. OfficialBook 依正規化後的 ISBN（13 碼、驗檢查碼）建立；已存在時只補
       空白欄位、不覆寫（見 fill_blank_catalog_fields）。新書目與尚未查證的
       書目會先查外部書目，查得到就以外部的書名、作者、出版社為準
       （見 resolve_catalog_isbn、_apply_verified_catalog）
    2. 建立 SharedBook（owner = keeper = 發布者，初始狀態 SUSPENDED）
    3. 附封面（見 _attach_cover：共用書目無封面才補上；已有封面時
       上傳檔只存在這一冊；cover_url 在事務開始前就先下載，失敗不中斷）
    4. 寫入書況照片
    5. 透過 list_book() 走合法 FSM 通道 S → T
       （副作用：記錄上架時間、通知願望清單使用者）

    步驟 1–4 為單一事務（失敗全回滾）；步驟 5 在事務外執行
    （通知是 Celery 非同步、不可回滾的副作用）。步驟 5 失敗時書留在
    SUSPENDED，發布者可用 toggle_listing 重新開放。

    Args:
        owner: 發布者（同時成為 owner 與 keeper）
        data: form 校驗後的 dict，需含 isbn/title/author/publisher/category
              及 SharedBook 欄位 transferability/condition_description/
              loan_duration_days
        photos: 書況照片（上傳檔）的可迭代集
        cover: 手動上傳的封面圖片（可選）
        cover_url: 封面 URL（無上傳封面時下載；失敗不中斷發布）

    Returns:
        SharedBook: 已進入 TRANSFERABLE 狀態的新書

    Raises:
        ValidationError: 照片驗證/處理失敗；或發布者停權中（#16）
    """
    if is_suspended(owner, fresh=True):
        raise ValidationError(SUSPENDED_MESSAGE)
    # 照片張數先擋（#7），超過上限就不必再查外部書目、下載封面
    photos = check_photo_quota(0, photos, MAX_PHOTOS_PER_BOOK)
    isbn, existing = resolve_catalog_isbn(data["isbn"])
    # 新書目或尚未查證的書目才去查外部書目（有快取；在事務外，避免網路請求佔住連線）
    verified = None
    if existing is None or not existing.catalog_verified:
        verified = verified_catalog_data(isbn)
    downloaded_cover = _download_cover_outside_transaction(isbn, cover, cover_url)
    with _delete_saved_files_on_error() as saved_files, transaction.atomic():
        off_book, created = OfficialBook.objects.get_or_create(
            isbn=isbn, defaults=_new_catalog_defaults(data, verified)
        )
        if not created:
            if verified and not off_book.catalog_verified:
                _apply_verified_catalog(off_book, verified)
            fill_blank_catalog_fields(off_book, data)

        shared = SharedBook.objects.create(
            official_book=off_book,
            owner=owner,
            keeper=owner,
            transferability=data["transferability"],
            condition_description=data.get("condition_description", ""),
            loan_duration_days=data.get("loan_duration_days", 30),
        )

        _attach_cover(off_book, shared, cover, downloaded_cover, saved_files)

        for image in photos:
            _create_book_photo(shared, owner, image)

    # 透過合法 FSM 通道上架；listed_at 與願望清單通知由 list_book 處理
    list_book(shared)

    logger.info(
        "book published",
        extra={"owner_id": owner.pk, "shared_book_id": shared.pk, "isbn": isbn},
    )
    return shared


# ============================================================================
# Level 0 權限守衛（TrustLevel 編輯/切換規則的單一來源，見 GLOSSARY）
# ============================================================================

BOOK_EDIT_DENIED = (
    "新手等級 (Level 0) 尚無權限編輯書籍資訊，請多參與交易提升等級。"
)
BOOK_TOGGLE_DENIED = "新手等級 (Level 0) 尚無權限切換書籍狀態。"


def assert_book_edit_permission(user):
    """業務規則：Level 0 使用者不能編輯書籍資訊（book_edit / update_book 共用）。"""
    if user.profile.trust_level == 0:
        raise PermissionDenied(BOOK_EDIT_DENIED)


def assert_book_toggle_permission(user):
    """業務規則：Level 0 使用者不能切換書籍狀態（toggle_status / toggle_listing 共用）。"""
    if user.profile.trust_level == 0:
        raise PermissionDenied(BOOK_TOGGLE_DENIED)


# 佔用書籍的交易狀態（申請中、已接受、已面交）；字串值避免 import deals.models
_ACTIVE_DEAL_STATUSES = ("Q", "P", "M")


def assert_terms_change_allowed(book, new_transferability):
    """
    書有進行中的交易時，不允許改流通方式（#11 交易條款中途被改）。

    流通方式決定交易結束後書回到 owner 還是繼續傳下去，申請者是看著
    當時的設定申請的，交易進行中改掉等於單方改條款。借期則在申請時
    鎖在交易上（Deal.loan_duration_days），owner 之後改不影響既有交易。

    需在 transaction 內、且在任何一般讀取之前呼叫：會鎖住書籍那一列，
    與交易流程同一把鎖；MySQL REPEATABLE READ 的畫面在第一次一般讀取時固定，
    先讀了別的東西，後面數進行中交易就可能看不到別人剛 commit 的交易。

    Raises:
        ValidationError: 有進行中的交易且流通方式要變更
    """
    current = (
        SharedBook.objects.select_for_update()
        .values_list("transferability", flat=True)
        .get(pk=book.pk)
    )
    if new_transferability is None or new_transferability == current:
        return
    if book.deals.filter(status__in=_ACTIVE_DEAL_STATUSES).exists():
        raise ValidationError("這本書有進行中的交易，交易結束前不能更改流通方式。")


def update_book(book, user, data, photos=()):
    """
    更新書籍資訊（SharedBook 欄位 + 新增照片；OfficialBook 只補空白欄位）。

    Args:
        book: 要更新的 SharedBook（ownership 由 View 層以
              get_object_or_404(owner=user) 保證）
        user: 操作者
        data: form 校驗後的 dict，需含 title/author/publisher/category 及
              transferability/min_trust_level/condition_description/
              loan_duration_days
        photos: 新增的書況照片（上傳檔）的可迭代集

    Returns:
        SharedBook: 更新後的書籍

    Raises:
        PermissionDenied: Level 0 使用者
        ValidationError: 照片驗證/處理失敗；有進行中交易時改流通方式
    """
    assert_book_edit_permission(user)

    photos = list(photos)
    with transaction.atomic():
        # ModelForm 驗證時已把新值寫進 book，這裡以資料庫的值比對。
        # 要排在 transaction 的第一個查詢：MySQL REPEATABLE READ 在第一次一般讀取
        # 就固定畫面，先鎖書再讀進行中交易，才看得到別人剛 commit 的交易
        assert_terms_change_allowed(book, data["transferability"])

        if photos:
            # 上面已鎖住書，這裡再數照片，平行上傳不會一起超過上限
            existing = book.photos.filter(deal__isnull=True).count()
            check_photo_quota(existing, photos, MAX_PHOTOS_PER_BOOK)

        # 共用書目只補空白欄位，不覆寫其他 owner 也看得到的內容
        fill_blank_catalog_fields(book.official_book, data)

        book.transferability = data["transferability"]
        book.min_trust_level = data["min_trust_level"]
        book.condition_description = data.get("condition_description", "")
        book.loan_duration_days = data["loan_duration_days"]
        book.save()

        for image in photos:
            _create_book_photo(book, user, image)

    logger.info(
        "book updated",
        extra={"user_id": user.pk, "shared_book_id": book.pk},
    )
    return book


def toggle_listing(book, user):
    """
    切換書籍借閱狀態 S ↔ T。其他狀態（O/E/R…）不可切換。

    Args:
        book: 要切換的 SharedBook（ownership 由 View 層保證）
        user: 操作者

    Returns:
        str: 切換後的狀態值

    Raises:
        PermissionDenied: Level 0 使用者
        ValidationError: 目前狀態不可切換
    """
    assert_book_toggle_permission(user)

    if book.status == SharedBook.Status.SUSPENDED:
        list_book(book)
    elif book.status == SharedBook.Status.TRANSFERABLE:
        suspend_book(book)
    else:
        raise ValidationError("書籍狀態無法切換")

    logger.info(
        "book listing toggled",
        extra={"user_id": user.pk, "shared_book_id": book.pk, "status": book.status},
    )
    return book.status


# ============================================================================
# 套書驗證
# ============================================================================


def validate_book_set_completeness(book_set):
    """
    BR-7: 驗證套書中所有書籍是否都處於可借出狀態。
    套書必須整套借出，若有任一冊不可借出則拒絕。

    Returns:
        list[SharedBook]: 套書中所有書籍

    Raises:
        ValidationError: 若套書中有書籍不可借出
    """
    books = list(book_set.books.select_related("official_book"))

    if not books:
        logger.warning("validate_book_set_completeness: empty set", extra={"book_set_id": book_set.id})
        raise ValidationError("此套書沒有包含任何書籍")

    unavailable = [b for b in books if b.status != SharedBook.Status.TRANSFERABLE]

    if unavailable:
        titles = ", ".join(str(b) for b in unavailable)
        logger.warning(
            "validate_book_set_completeness: books unavailable",
            extra={
                "book_set_id": book_set.id,
                "unavailable_count": len(unavailable),
            },
        )
        raise ValidationError(
            f"套書中以下書籍目前無法借出：{titles}。套書必須整套借出。"
        )

    logger.debug(
        "validate_book_set_completeness: ok",
        extra={"book_set_id": book_set.id, "book_count": len(books)},
    )
    return books


# ============================================================================
# 例外狀況處理
# ============================================================================


def declare_exception(shared_book):
    """
    將書籍狀態切換為 E（例外狀況）。

    使用 FSM 狀態轉換：TRANSFERABLE/OCCUPIED/RESTORABLE → EXCEPTION

    Raises:
        ValidationError: 如果狀態轉換不允許
    """
    if not can_proceed(shared_book.declare_exception):
        raise ValidationError(
            f"書籍目前狀態「{shared_book.get_status_display()}」無法宣告例外"
        )

    shared_book.declare_exception()
    shared_book.save()

    logger.info("exception declared", extra={"book_id": shared_book.id})


def resolve_exception(shared_book, resolution):
    """
    處置例外狀況：遺失、損毀、或尋獲歸還。

    Args:
        shared_book: 書籍實例
        resolution: 'lost' | 'destroyed' | 'found'

    Raises:
        ValidationError: 如果狀態轉換不允許或處置方式無效
    """
    resolution_methods = {
        "lost": shared_book.mark_as_lost,
        "destroyed": shared_book.mark_as_destroyed,
        "found": shared_book.mark_as_found,
    }

    if resolution not in resolution_methods:
        raise ValidationError(f"無效的處置方式：{resolution}")

    method = resolution_methods[resolution]
    if not can_proceed(method):
        raise ValidationError("只有「例外狀況」的書籍可以處置")

    method()
    shared_book.save()

    logger.info(
        "exception resolved",
        extra={"book_id": shared_book.id, "resolution": resolution},
    )
