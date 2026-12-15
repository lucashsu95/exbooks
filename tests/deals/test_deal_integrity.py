"""
交易完整性修正（#11 #12 #13 #24 #26 #27）。

SQLite 測試環境沒有真正的列鎖，平行情境以「兩份各自讀出的舊物件」模擬：
先讀的那份在另一個請求寫入後才送出，看結果是否仍正確。
"""

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core.exceptions import ValidationError
from django.db import transaction
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from books.models import BookPhoto, SharedBook
from books.services.book_service import assert_terms_change_allowed, list_book
from books.services.book_timeline_service import BookTimelineService
from deals.models import Deal, ExchangeEvent, Rating
from deals.services.deal_service import (
    accept_deal,
    cancel_deal,
    create_deal,
    create_exception,
)
from deals.services.exchange_event_service import record_exchange_event
from deals.services.rating_service import create_rating, process_pending_ratings
from tests.api._auth import mark_email_verified
from tests.factories import BookPhotoFactory, DealFactory, SharedBookFactory, UserFactory
from tests.helpers import meet

pytestmark = pytest.mark.django_db

LIMITS = "deals.services.deal_service.get_borrowing_limits"


def _limits(max_books=5, max_days=90):
    return patch(LIMITS, return_value={"max_books": max_books, "max_days": max_days})


def _listed_book(days=14, transferability=SharedBook.Transferability.RETURN):
    owner = UserFactory()
    book = SharedBookFactory(
        owner=owner, transferability=transferability, loan_duration_days=days
    )
    list_book(book)
    return SharedBook.objects.get(pk=book.pk)


def _reload(obj):
    return type(obj).objects.get(pk=obj.pk)


# ============================================================
# #11 交易條款中途被改
# ============================================================


class TestTermsLockedAtApplication:
    def test_due_date_uses_days_at_application(self):
        """owner 在接受後、面交前把借期改長，到期日仍照申請時的天數算。"""
        book = _listed_book(days=14)
        reader = UserFactory()
        with _limits():
            deal = create_deal(reader, book, Deal.DealType.LOAN)
            accept_deal(deal)
        assert deal.loan_duration_days == 14

        SharedBook.objects.filter(pk=book.pk).update(loan_duration_days=60)
        deal = meet(_reload(deal))

        assert deal.due_date == timezone.now().date() + timedelta(days=14)

    def test_legacy_deal_without_snapshot_falls_back_to_book(self):
        book = _listed_book(days=21)
        reader = UserFactory()
        with _limits():
            deal = create_deal(reader, book, Deal.DealType.LOAN)
            accept_deal(deal)
        Deal.objects.filter(pk=deal.pk).update(loan_duration_days=None)

        deal = meet(_reload(deal))

        assert deal.due_date == timezone.now().date() + timedelta(days=21)

    def test_transferability_locked_while_deal_active(self):
        book = _listed_book()
        with _limits():
            deal = create_deal(UserFactory(), book, Deal.DealType.LOAN)

        with pytest.raises(ValidationError, match="流通方式"):
            with transaction.atomic():
                assert_terms_change_allowed(book, SharedBook.Transferability.TRANSFER)

        # 不改流通方式（同值）不受影響
        with transaction.atomic():
            assert_terms_change_allowed(book, SharedBook.Transferability.RETURN)

        cancel_deal(_reload(deal))
        with transaction.atomic():
            assert_terms_change_allowed(book, SharedBook.Transferability.TRANSFER)

    def test_api_patch_transferability_refused_with_active_deal(self):
        book = _listed_book()
        with _limits():
            create_deal(UserFactory(), book, Deal.DealType.LOAN)
        owner = book.owner
        mark_email_verified(owner)
        client = APIClient()
        client.force_authenticate(owner)
        url = reverse("books:shared-detail", kwargs={"pk": book.pk})

        res = client.patch(url, {"transferability": "TRANSFER"}, format="json")
        assert res.status_code == status.HTTP_400_BAD_REQUEST
        assert _reload(book).transferability == SharedBook.Transferability.RETURN

        res = client.patch(url, {"condition_description": "書角微折"}, format="json")
        assert res.status_code == status.HTTP_200_OK


# ============================================================
# #26 借閱上限平行突破、借期上限未執行
# ============================================================


class TestBorrowingLimits:
    def test_loan_days_capped_by_trust_level(self):
        """書籍預設 60 天、等級上限 10 天：實際借期 10 天。"""
        book = _listed_book(days=60)
        with _limits(max_days=10):
            deal = create_deal(UserFactory(), book, Deal.DealType.LOAN)

        assert deal.loan_duration_days == 10
        assert deal.due_date == timezone.now().date() + timedelta(days=10)

    def test_accept_rechecks_book_count(self):
        """
        申請時兩筆都在上限內；第一筆被接受後上限降為 1 本，
        第二筆的 owner 按接受時要擋下來。
        """
        reader = UserFactory()
        book_a, book_b = _listed_book(), _listed_book()
        with _limits(max_books=2):
            deal_a = create_deal(reader, book_a, Deal.DealType.LOAN)
            deal_b = create_deal(reader, book_b, Deal.DealType.LOAN)
            accept_deal(deal_a)

        with _limits(max_books=1):
            with pytest.raises(ValidationError, match="只能同時借閱 1 本"):
                accept_deal(_reload(deal_b))

        assert _reload(deal_b).status == Deal.Status.REQUESTED
        assert _reload(book_b).status == SharedBook.Status.TRANSFERABLE

    def test_pending_requests_do_not_block_accept(self):
        """接受時只數已接受的借閱，還在申請中的其他筆不算。"""
        reader = UserFactory()
        book_a, book_b = _listed_book(), _listed_book()
        with _limits(max_books=2):
            create_deal(reader, book_a, Deal.DealType.LOAN)
            deal_b = create_deal(reader, book_b, Deal.DealType.LOAN)
        with _limits(max_books=1):
            accept_deal(deal_b)
        assert _reload(deal_b).status == Deal.Status.RESPONDED


# ============================================================
# #12 面交照片可被刪除
# ============================================================


def _first_query_in_transaction(queries):
    """回傳 transaction（測試裡是 savepoint）開始後的第一個查詢。"""
    sqls = [q["sql"] for q in queries]
    for i, sql in enumerate(sqls):
        if sql.upper().startswith("SAVEPOINT"):
            for later in sqls[i + 1 :]:
                if not later.upper().startswith(("SAVEPOINT", "RELEASE")):
                    return later
    raise AssertionError("找不到 transaction 內的查詢")


class TestBorrowQuotaLockOrder:
    """
    審查必修：MySQL REPEATABLE READ 在第一次一般讀取就固定畫面。
    申請與接受都必須「先鎖申請者 profile」，之後才讀信用等級、數交易，
    不然平行的第二筆數的是舊畫面，兩筆會一起通過冊數上限。
    SQLite 沒有 FOR UPDATE，這裡檢查查詢順序。
    """

    def test_create_locks_profile_before_any_read(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        book = _listed_book()
        applicant = UserFactory()
        with _limits(), CaptureQueriesContext(connection) as ctx:
            create_deal(applicant, book, Deal.DealType.LOAN)
        first = _first_query_in_transaction(ctx.captured_queries)
        assert "exbook_user_profile" in first
        assert first.count("SELECT") == 1

    def test_accept_locks_profile_before_deal_and_book(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        book = _listed_book()
        applicant = UserFactory()
        with _limits():
            deal = create_deal(applicant, book, Deal.DealType.LOAN)
        deal = Deal.objects.get(pk=deal.pk)
        with _limits(), CaptureQueriesContext(connection) as ctx:
            accept_deal(deal)
        first = _first_query_in_transaction(ctx.captured_queries)
        assert "exbook_user_profile" in first

    def test_update_book_locks_book_before_catalog_read(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from books.services.book_service import update_book

        book = _listed_book()
        data = {
            "title": "",
            "author": "",
            "publisher": "",
            "category": "",
            "transferability": book.transferability,
            "min_trust_level": book.min_trust_level,
            "condition_description": "",
            "loan_duration_days": book.loan_duration_days,
        }
        with (
            patch("books.services.book_service.assert_book_edit_permission"),
            CaptureQueriesContext(connection) as ctx,
        ):
            update_book(book, book.owner, data)
        first = _first_query_in_transaction(ctx.captured_queries)
        assert "exbook_shared_book" in first


class TestDealPhotoDeletion:
    def test_deal_photo_cannot_be_deleted(self, client):
        deal = DealFactory(status=Deal.Status.MEETED)
        photo = BookPhotoFactory(
            shared_book=deal.shared_book, uploader=deal.applicant, deal=deal
        )
        for user in (deal.applicant, deal.shared_book.owner):
            client.force_login(user)
            res = client.post(reverse("books:photo_delete", args=[photo.pk]))
            assert res.status_code == 403
        assert BookPhoto.objects.filter(pk=photo.pk).exists()

    def test_listing_photo_can_still_be_deleted(self, client):
        book = SharedBookFactory()
        photo = BookPhotoFactory(shared_book=book)
        client.force_login(book.owner)
        res = client.post(reverse("books:photo_delete", args=[photo.pk]))
        assert res.status_code == 200
        assert not BookPhoto.objects.filter(pk=photo.pk).exists()


# ============================================================
# #13 時間軸洩漏他人交易
# ============================================================


class TestTimelineVisibility:
    def _book_with_history(self):
        book = SharedBookFactory(listed_at=timezone.now() - timedelta(days=5))
        deal = DealFactory(shared_book=book, status=Deal.Status.MEETED)
        listing_photo = BookPhotoFactory(shared_book=book)
        deal_photo = BookPhotoFactory(
            shared_book=book, uploader=deal.applicant, deal=deal
        )
        return book, deal, listing_photo, deal_photo

    def test_stranger_sees_only_listing_and_listing_photos(self):
        book, deal, listing_photo, deal_photo = self._book_with_history()
        stranger = UserFactory()

        events = BookTimelineService.get_timeline_events(book, viewer=stranger)
        photos = list(BookTimelineService.get_book_photos(book, viewer=stranger))

        assert all(e.get("deal") is None for e in events)
        assert {e["type"] for e in events} == {"listed", "photo_upload"}
        assert photos == [listing_photo]

    def test_party_sees_own_deal(self):
        book, deal, listing_photo, deal_photo = self._book_with_history()

        for viewer in (deal.applicant, deal.responder, book.owner):
            events = BookTimelineService.get_timeline_events(book, viewer=viewer)
            photos = set(BookTimelineService.get_book_photos(book, viewer=viewer))
            assert any(e.get("deal") == deal for e in events)
            assert photos == {listing_photo, deal_photo}

    def test_anonymous_sees_no_deal_events(self):
        from django.contrib.auth.models import AnonymousUser

        book, deal, _, _ = self._book_with_history()
        events = BookTimelineService.get_timeline_events(book, viewer=AnonymousUser())
        assert all(e.get("deal") is None for e in events)

    def test_exchange_events_filtered(self):
        book, deal, _, _ = self._book_with_history()
        record_exchange_event(
            shared_book=book,
            event_type=ExchangeEvent.EventType.DEAL_ACCEPTED,
            deal=deal,
            actor=deal.responder,
        )
        stranger_events = BookTimelineService.get_timeline_events(
            book, viewer=UserFactory()
        )
        party_events = BookTimelineService.get_timeline_events(
            book, viewer=deal.applicant
        )
        assert not [e for e in stranger_events if e["type"] == "exchange_event"]
        assert [e for e in party_events if e["type"] == "exchange_event"]

    def test_book_detail_hides_other_deals(self, client):
        book, deal, _, deal_photo = self._book_with_history()
        stranger = UserFactory()
        client.force_login(stranger)
        res = client.get(reverse("books:detail", args=[book.pk]))
        assert res.status_code == 200
        assert str(deal_photo.pk) not in res.content.decode()
        assert all(e.get("deal") is None for e in res.context["timeline_events"])


# ============================================================
# #24 EX 通用路徑繞過
# ============================================================


class TestExceptionOnlyViaDedicatedPath:
    def test_create_deal_refuses_exception(self):
        keeper = UserFactory()
        book = SharedBookFactory(status=SharedBook.Status.OCCUPIED, keeper=keeper)
        with pytest.raises(ValidationError, match="例外處理"):
            create_deal(keeper, book, Deal.DealType.EXCEPT)
        assert not Deal.objects.filter(shared_book=book).exists()
        assert _reload(book).status == SharedBook.Status.OCCUPIED

    def test_create_exception_still_works(self):
        keeper = UserFactory()
        book = SharedBookFactory(status=SharedBook.Status.OCCUPIED, keeper=keeper)
        deal = create_exception(book, keeper, "封面破損")
        assert deal.deal_type == Deal.DealType.EXCEPT
        assert _reload(book).status == SharedBook.Status.EXCEPTION

    def test_create_exception_rolls_back_when_book_cannot_change(self):
        """書轉例外失敗時，EX 交易也不留下。"""
        keeper = UserFactory()
        book = SharedBookFactory(status=SharedBook.Status.OCCUPIED, keeper=keeper)
        with patch(
            "deals.services.deal_service.declare_exception",
            side_effect=ValidationError("無法宣告例外"),
        ):
            with pytest.raises(ValidationError):
                create_exception(book, keeper)
        assert not Deal.objects.filter(shared_book=book).exists()

    def test_web_generic_create_refuses_exception(self, client):
        keeper = UserFactory()
        book = SharedBookFactory(status=SharedBook.Status.OCCUPIED, keeper=keeper)
        client.force_login(keeper)
        client.post(
            reverse("deals:create", args=[book.pk, "EX"]),
            {"deal_type": "EX", "meeting_location": "圖書館", "note": ""},
        )
        assert not Deal.objects.filter(shared_book=book).exists()


# ============================================================
# #27 雙方評價旗標互覆
# ============================================================


class TestRatingFlags:
    def test_simultaneous_ratings_keep_both_flags(self):
        deal = DealFactory(status=Deal.Status.MEETED)
        first, second = _reload(deal), _reload(deal)

        create_rating(first, deal.applicant, 5, 5, 5)
        # second 是在 applicant 送出前就讀出來的舊物件（applicant_rated 仍是 False）
        create_rating(second, deal.responder, 4, 4, 4)

        fresh = _reload(deal)
        assert fresh.applicant_rated and fresh.responder_rated
        assert second.applicant_rated  # 呼叫端物件也同步成最新值

    def test_stale_object_cannot_rate_twice(self):
        deal = DealFactory(status=Deal.Status.MEETED)
        stale = _reload(deal)
        create_rating(_reload(deal), deal.applicant, 5, 5, 5)

        with pytest.raises(ValidationError, match="已經評價過"):
            create_rating(stale, deal.applicant, 1, 1, 1)
        assert Rating.objects.filter(deal=deal).count() == 1

    def test_non_party_cannot_rate(self):
        deal = DealFactory(status=Deal.Status.MEETED)
        with pytest.raises(ValidationError, match="只有交易雙方"):
            create_rating(deal, UserFactory(), 5, 5, 5)

    def test_auto_rating_batch_continues_after_failure(self):
        """
        第一筆是舊資料：旗標沒更新但評價已存在，代評會撞唯一限制。
        這筆記錄下來後，後面的交易照樣代評。
        """
        old = timezone.now() - timedelta(days=11)
        broken = DealFactory(status=Deal.Status.MEETED)
        Rating.objects.create(
            deal=broken,
            rater=broken.applicant,
            ratee=broken.responder,
            friendliness_score=3,
            punctuality_score=3,
            accuracy_score=3,
        )
        healthy = DealFactory(status=Deal.Status.MEETED)
        Deal.objects.filter(pk__in=[broken.pk, healthy.pk]).update(updated_at=old)

        process_pending_ratings()

        healthy = _reload(healthy)
        assert healthy.applicant_rated and healthy.responder_rated
        assert _reload(broken).responder_rated

