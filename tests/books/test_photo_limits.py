"""
#7 圖片解壓炸彈：解碼前擋檔案大小與總像素，並限制照片張數。

只靠檔頭就能判斷，超大圖不會進到解碼；張數超過上限時一張都不處理。
"""

import io
import struct
import zlib
from unittest.mock import patch

import pytest
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from PIL import Image

from books.models import BookPhoto, OfficialBook, SharedBook
from books.services import photo_service, publish_book, update_book
from books.services.photo_service import validate_and_process
from core.constants import MAX_PHOTOS_PER_BOOK, MAX_PHOTOS_PER_DEAL
from deals.models import Deal
from deals.services import deal_service
from tests.factories import (
    BookPhotoFactory,
    DealFactory,
    SharedBookFactory,
    UserFactory,
)

pytestmark = pytest.mark.django_db


def _jpeg(name="photo.jpg", size=(40, 40)):
    buf = io.BytesIO()
    Image.new("RGB", size, (200, 30, 30)).save(buf, format="JPEG")
    return SimpleUploadedFile(name, buf.getvalue(), content_type="image/jpeg")


def _png_header_only(width, height):
    """只有檔頭宣稱的尺寸，沒有完整像素資料：真的去解碼就會失敗。"""

    def chunk(kind, data):
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IEND", b"")


class TestDecodeLimits:
    def test_8192_square_rejected_before_decode(self):
        data = _png_header_only(8192, 8192)
        upload = SimpleUploadedFile("bomb.png", data, content_type="image/png")
        with patch.object(Image.Image, "load", side_effect=AssertionError("不應解碼")):
            with pytest.raises(ValidationError, match="尺寸過大"):
                validate_and_process(upload)

    def test_long_thin_image_over_side_limit_rejected(self):
        data = _png_header_only(20000, 100)
        upload = SimpleUploadedFile("thin.png", data, content_type="image/png")
        with pytest.raises(ValidationError, match="尺寸過大"):
            validate_and_process(upload)

    def test_oversized_upload_rejected_before_open(self):
        upload = SimpleUploadedFile(
            "big.jpg",
            b"\xff" * (photo_service.MAX_UPLOAD_BYTES + 1),
            content_type="image/jpeg",
        )
        with patch.object(Image, "open", side_effect=AssertionError("不應開啟")):
            with pytest.raises(ValidationError, match="檔案太大"):
                validate_and_process(upload)

    def test_large_photo_downscaled(self):
        processed = validate_and_process(_jpeg(size=(4000, 3000)))
        img = Image.open(processed)
        assert max(img.size) <= photo_service.MAX_OUTPUT_SIDE
        assert img.size == (2560, 1920)

    def test_normal_photo_keeps_size(self):
        processed = validate_and_process(_jpeg(size=(800, 600)))
        assert Image.open(processed).size == (800, 600)


def _level1(user):
    user.profile.trust_score = 4
    user.profile.save()
    return user


def _publish_data():
    return {
        "isbn": "9787770009995",
        "title": "新書",
        "author": "作者",
        "publisher": "出版社",
        "category": OfficialBook.Category.TECH,
        "transferability": SharedBook.Transferability.RETURN,
        "condition_description": "九成新",
        "loan_duration_days": 21,
    }


class TestPhotoCount:
    def test_publish_rejects_too_many_photos_without_processing(self):
        owner = UserFactory()
        photos = [_jpeg(f"p{i}.jpg") for i in range(MAX_PHOTOS_PER_BOOK + 1)]
        with patch(
            "books.services.book_service.process_book_photo",
            side_effect=AssertionError("不應處理任何一張"),
        ):
            with pytest.raises(ValidationError, match="照片最多"):
                publish_book(owner, _publish_data(), photos=photos)
        assert not SharedBook.objects.filter(owner=owner).exists()

    def test_update_counts_existing_photos(self):
        owner = _level1(UserFactory())
        book = SharedBookFactory(owner=owner)
        for _ in range(MAX_PHOTOS_PER_BOOK - 1):
            BookPhotoFactory(shared_book=book)
        data = {
            "title": "x",
            "author": "",
            "publisher": "",
            "category": OfficialBook.Category.TECH,
            "transferability": book.transferability,
            "min_trust_level": 0,
            "condition_description": "",
            "loan_duration_days": 30,
        }
        update_book(book, owner, data, photos=[_jpeg()])
        assert book.photos.count() == MAX_PHOTOS_PER_BOOK

        with pytest.raises(ValidationError, match="照片最多"):
            update_book(book, owner, data, photos=[_jpeg()])
        assert book.photos.count() == MAX_PHOTOS_PER_BOOK

    def test_deal_photos_do_not_use_up_book_quota(self):
        owner = _level1(UserFactory())
        book = SharedBookFactory(owner=owner)
        deal = DealFactory(shared_book=book)
        for _ in range(MAX_PHOTOS_PER_DEAL):
            BookPhotoFactory(shared_book=book, deal=deal)
        data = {
            "title": "x",
            "author": "",
            "publisher": "",
            "category": OfficialBook.Category.TECH,
            "transferability": book.transferability,
            "min_trust_level": 0,
            "condition_description": "",
            "loan_duration_days": 30,
        }
        update_book(book, owner, data, photos=[_jpeg()])
        assert book.photos.filter(deal__isnull=True).count() == 1

    def test_deal_upload_limit(self):
        deal = DealFactory(status=Deal.Status.MEETED)
        deal.shared_book.transferability = SharedBook.Transferability.TRANSFER
        deal.shared_book.save()
        keeper = deal.shared_book.keeper

        deal_service.upload_deal_photos(
            deal, keeper, [_jpeg() for _ in range(MAX_PHOTOS_PER_DEAL)]
        )
        with pytest.raises(ValidationError, match="照片最多"):
            deal_service.upload_deal_photos(deal, keeper, [_jpeg()])
        assert BookPhoto.objects.filter(deal=deal).count() == MAX_PHOTOS_PER_DEAL
