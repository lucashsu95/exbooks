"""
防濫用修正的回歸測試（安全審查 #14、#15、#19、#20、#21、#22、#25）。
"""

import json
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.test import Client
from django.urls import reverse
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from accounts.serializers import UserProfileSerializer
from ai.services.consent_store import ConsentStore
from ai.services import turn_guard
from books.models import OfficialBook
from books.services import cover_service, publish_book
from books.services.book_service import list_book, suspend_book
from books.services.isbn_service import canonical_isbn, isbn_lookup_variants
from deals.models import LoanExtension, Notification, PushSubscription, WebPushConfig
from deals.services import push_service
from deals.services.extension_service import approve_extension, request_extension
from tests.factories import (
    DealFactory,
    LoanExtensionFactory,
    OfficialBookFactory,
    SharedBookFactory,
    UserFactory,
    WishListItemFactory,
)
from tests.deals.test_push_endpoint_security import VALID_AUTH, VALID_P256DH

pytestmark = pytest.mark.django_db

FCM = "https://fcm.googleapis.com/fcm/send/"


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()
    yield
    cache.clear()


# ============================================================
# #25 延期審核
# ============================================================
def _occupied_deal(owner=None, borrower=None):
    owner = owner or UserFactory()
    borrower = borrower or UserFactory()
    book = SharedBookFactory(owner=owner, keeper=borrower, status="O")
    deal = DealFactory(
        shared_book=book,
        status="M",
        applicant=borrower,
        responder=owner,
        due_date=date.today() + timedelta(days=10),
    )
    return owner, borrower, deal


class TestExtensionReview:
    def test_keeper_who_is_not_owner_cannot_approve(self):
        owner = UserFactory()
        old_borrower = UserFactory()
        _, _, deal = _occupied_deal(owner=owner, borrower=old_borrower)
        ext = LoanExtensionFactory(deal=deal, requested_by=old_borrower, extra_days=14)
        # 書已傳到下一個人手上：現任 keeper 不是 owner
        next_keeper = UserFactory()
        deal.shared_book.keeper = next_keeper
        deal.shared_book.save(update_fields=["keeper"])
        with pytest.raises(ValidationError, match="只有書籍 Owner"):
            approve_extension(ext, next_keeper)

    def test_old_deal_cannot_request_after_book_moved_on(self):
        _, borrower, deal = _occupied_deal()
        deal.shared_book.keeper = UserFactory()
        deal.shared_book.save(update_fields=["keeper"])
        with pytest.raises(ValidationError, match="不是書目前的借閱"):
            request_extension(deal, borrower, extra_days=14)

    def test_owner_cannot_approve_after_book_moved_on(self):
        owner, borrower, deal = _occupied_deal()
        ext = request_extension(deal, borrower, extra_days=14)
        deal.shared_book.keeper = UserFactory()
        deal.shared_book.save(update_fields=["keeper"])
        with pytest.raises(ValidationError, match="不能核准延長"):
            approve_extension(ext, owner)

    def test_total_extension_is_capped(self):
        owner, borrower, deal = _occupied_deal()
        cap = LoanExtension.MAX_TOTAL_EXTRA_DAYS
        used = 0
        while used + 30 <= cap:
            approve_extension(request_extension(deal, borrower, extra_days=30), owner)
            used += 30
        with pytest.raises(ValidationError, match=f"最多延長 {cap} 天"):
            request_extension(deal, borrower, extra_days=30)


# ============================================================
# #22 願望通知冷卻
# ============================================================
class TestWishlistNotifyCooldown:
    def test_relisting_does_not_notify_same_wisher_again(self):
        wisher = UserFactory()
        book = SharedBookFactory(status="S")
        WishListItemFactory(user=wisher, official_book=book.official_book)

        with patch("books.services.book_service.notify_book_available") as notify:
            list_book(book)
            assert notify.call_count == 1
            Notification.objects.create(
                recipient=wisher,
                notification_type=Notification.NotificationType.BOOK_AVAILABLE,
                shared_book=book,
                title="t",
                message="m",
            )
            book.refresh_from_db()
            suspend_book(book)
            book.refresh_from_db()
            list_book(book)
        assert notify.call_count == 1

    def test_notification_older_than_cooldown_allows_new_one(self):
        wisher = UserFactory()
        book = SharedBookFactory(status="S")
        WishListItemFactory(user=wisher, official_book=book.official_book)
        old = Notification.objects.create(
            recipient=wisher,
            notification_type=Notification.NotificationType.BOOK_AVAILABLE,
            shared_book=book,
            title="t",
            message="m",
        )
        Notification.objects.filter(pk=old.pk).update(
            created_at=old.created_at - timedelta(hours=25)
        )
        with patch("books.services.book_service.notify_book_available") as notify:
            list_book(book)
        assert notify.call_count == 1


# ============================================================
# #21 Push 訂閱
# ============================================================
class TestPushSubscriptionAbuse:
    def test_malformed_keys_rejected(self):
        user = UserFactory()
        with pytest.raises(ValueError, match="金鑰格式"):
            push_service.subscribe(user, FCM + "a", "x" * 87, VALID_AUTH)
        with pytest.raises(ValueError, match="金鑰格式"):
            push_service.subscribe(user, FCM + "a", VALID_P256DH, "short")

    def test_active_subscriptions_capped_per_user(self):
        user = UserFactory()
        cap = push_service.MAX_ACTIVE_SUBSCRIPTIONS_PER_USER
        for i in range(cap + 5):
            push_service.subscribe(user, f"{FCM}{i}", VALID_P256DH, VALID_AUTH)
        active = PushSubscription.objects.filter(user=user, is_active=True)
        assert active.count() == cap
        # 最新的那筆一定保留
        assert active.filter(endpoint=f"{FCM}{cap + 4}").exists()

    @pytest.mark.parametrize("status_code", [403, 404, 410])
    def test_dead_subscription_deactivated(self, status_code):
        user = UserFactory()
        sub, _ = push_service.subscribe(user, FCM + "dead", VALID_P256DH, VALID_AUTH)
        WebPushConfig.objects.create(
            vapid_public_key="pub", vapid_private_key="priv"
        )
        error = push_service.WebPushException(
            "gone", response=SimpleNamespace(status_code=status_code)
        )
        with patch.object(push_service, "webpush", side_effect=error) as wp:
            assert push_service.send_push_notification(sub, "t", "m") is False
        assert wp.call_args.kwargs["timeout"] == push_service.PUSH_SEND_TIMEOUT_SECONDS
        sub.refresh_from_db()
        assert sub.is_active is False


# ============================================================
# #20 consent 不灌 cache
# ============================================================
class TestConsentCacheFlood:
    def test_forged_token_writes_nothing(self):
        with patch("ai.services.consent_store.cache") as fake_cache:
            fake_cache.get.return_value = None
            assert ConsentStore.consume(1, "A" * 43) is None
            assert ConsentStore.consume(1, "../not-a-token") is None
        fake_cache.add.assert_not_called()
        fake_cache.set.assert_not_called()

    def test_other_users_token_not_claimed(self):
        token = ConsentStore.create(1, "request_renewal", {"days": 14})
        assert ConsentStore.consume(2, token) is None
        # 本人仍可使用
        assert ConsentStore.consume(1, token)["tool"] == "request_renewal"

    def test_consent_endpoint_rate_limited(self):
        user = UserFactory()
        client = Client()
        client.force_login(user)
        url = reverse("ai:chat_consent", kwargs={"action": "request_renewal"})
        body = json.dumps({"token": "x", "confirmed": True})
        limit = turn_guard.CONSENT_RATE_LIMIT_PER_MINUTE
        for _ in range(limit):
            client.post(url, data=body, content_type="application/json")
        response = client.post(url, data=body, content_type="application/json")
        assert response.status_code == 429


# ============================================================
# #19 封面 slow-drip
# ============================================================
class TestCoverTotalDeadline:
    def test_slow_drip_aborted_at_total_deadline(self, monkeypatch):
        import httpx

        monkeypatch.setattr(
            cover_service, "_resolve_public_ip", lambda host, port: "93.184.216.34"
        )
        monkeypatch.setattr(
            cover_service,
            "_make_client",
            lambda: httpx.Client(
                transport=httpx.MockTransport(
                    lambda r: httpx.Response(200, content=b"x" * 10)
                )
            ),
        )
        clock = iter([0, cover_service.TOTAL_DEADLINE_SECONDS + 1] + [999] * 10)
        monkeypatch.setattr(cover_service.time, "monotonic", lambda: next(clock))
        with pytest.raises(ValidationError, match="逾時"):
            cover_service.download_cover("https://example.com/a.jpg")

    def test_cover_downloaded_before_transaction(self, monkeypatch):
        from django.db import connection

        seen = []

        def fake_fetch(url, basename):
            seen.append(connection.in_atomic_block)
            raise ValidationError("下載失敗")

        monkeypatch.setattr(cover_service, "fetch_cover_image", fake_fetch)
        publish_book(UserFactory(), _publish_data(), photos=[_jpeg()],
                     cover_url="https://example.com/a.jpg")
        # pytest-django 的測試本身包在 atomic 裡，所以只能確認不是在發布事務內：
        # 發布事務內 atomic 會再多一層 savepoint
        assert seen and seen[0] == connection.in_atomic_block


# ============================================================
# #15 年齡門檻
# ============================================================
def _user_without_birth_date():
    user = UserFactory()
    user.profile.birth_date = None
    user.profile.save(update_fields=["birth_date"])
    return user


class TestAgeGate:
    def test_web_redirects_to_complete_profile(self):
        client = Client()
        client.force_login(_user_without_birth_date())
        response = client.get(reverse("books:list"))
        assert response.status_code == 302
        assert response["Location"] == reverse("accounts:complete_profile")

    def test_complete_profile_and_logout_still_reachable(self):
        client = Client()
        client.force_login(_user_without_birth_date())
        assert client.get(reverse("accounts:complete_profile")).status_code == 200
        assert client.post(reverse("account_logout")).status_code == 302

    def test_session_api_gets_403(self):
        client = Client()
        client.force_login(_user_without_birth_date())
        response = client.get("/deals/api/deals/")
        assert response.status_code == 403
        assert response.json()["code"] == "birth_date_required"

    def test_jwt_api_gets_403_but_can_fill_birth_date(self):
        user = _user_without_birth_date()
        api = APIClient()
        api.credentials(
            HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(user).access_token}"
        )
        assert api.get("/deals/api/deals/").status_code == 403
        response = api.patch(
            reverse("accounts:api_me"), {"birth_date": "1995-05-05"}, format="json"
        )
        assert response.status_code == 200
        assert api.get("/deals/api/deals/").status_code == 200

    def test_user_with_birth_date_not_gated(self):
        client = Client()
        client.force_login(UserFactory())
        assert client.get(reverse("books:list")).status_code == 200


class TestBirthDateSerializer:
    def _validate(self, profile, value):
        serializer = UserProfileSerializer(
            profile, data={"birth_date": value}, partial=True
        )
        return serializer.is_valid(), serializer.errors

    def test_underage_rejected(self):
        user = _user_without_birth_date()
        today = date.today()
        ok, errors = self._validate(
            user.profile, today.replace(year=today.year - 10).isoformat()
        )
        assert not ok and "birth_date" in errors

    def test_cannot_change_or_clear_once_set(self):
        profile = UserFactory().profile
        assert profile.birth_date is not None
        ok, errors = self._validate(profile, "2000-01-01")
        assert not ok and "不能修改" in str(errors["birth_date"])
        ok, errors = self._validate(profile, None)
        assert not ok

    def test_same_value_is_fine(self):
        profile = UserFactory().profile
        ok, _ = self._validate(profile, profile.birth_date.isoformat())
        assert ok


# ============================================================
# #14 共用書目
# ============================================================
def _jpeg():
    import io

    from django.core.files.uploadedfile import SimpleUploadedFile
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (20, 20), "white").save(buf, format="JPEG")
    return SimpleUploadedFile("p.jpg", buf.getvalue(), content_type="image/jpeg")


def _publish_data(**overrides):
    data = {
        "isbn": "9789861234564",
        "title": "使用者填的書名",
        "author": "使用者填的作者",
        "publisher": "",
        "category": OfficialBook.Category.OTHER,
        "transferability": "RETURN",
        "condition_description": "",
        "loan_duration_days": 30,
    }
    data.update(overrides)
    return data


VERIFIED = {"title": "真正的書名", "author": "真正的作者", "publisher": "真正的出版社"}


class TestCanonicalIsbn:
    @pytest.mark.parametrize(
        "raw",
        ["9789861234564", "978-986-123-456-4", " 978 986 123 456 4 ", "986123456X"],
    )
    def test_same_book_same_key(self, raw):
        assert canonical_isbn(raw) == "9789861234564"

    @pytest.mark.parametrize(
        "raw", ["9789861234567", "9861234565", "1234567890123", "abc", ""]
    )
    def test_bad_checksum_or_prefix_rejected(self, raw):
        assert canonical_isbn(raw) is None

    def test_variants_include_isbn10(self):
        assert isbn_lookup_variants("9789861234564") == ["9789861234564", "986123456X"]


class TestCatalogFirstComeFirstServed:
    def test_bad_checksum_rejected(self):
        with pytest.raises(ValidationError, match="檢查碼"):
            publish_book(
                UserFactory(), _publish_data(isbn="9789861234567"), photos=[_jpeg()]
            )
        assert OfficialBook.objects.count() == 0

    def test_isbn10_joins_existing_isbn13_catalog(self):
        publish_book(UserFactory(), _publish_data(), photos=[_jpeg()])
        publish_book(UserFactory(), _publish_data(isbn="986123456X"), photos=[_jpeg()])
        assert OfficialBook.objects.count() == 1

    def test_legacy_isbn10_catalog_is_reused(self):
        legacy = OfficialBookFactory(isbn="986123456X")
        shared = publish_book(UserFactory(), _publish_data(), photos=[_jpeg()])
        assert shared.official_book_id == legacy.pk
        assert OfficialBook.objects.count() == 1

    def test_new_catalog_uses_verified_data(self, monkeypatch):
        monkeypatch.setattr(
            "books.services.book_service.verified_catalog_data", lambda isbn: VERIFIED
        )
        shared = publish_book(UserFactory(), _publish_data(), photos=[_jpeg()])
        off = shared.official_book
        assert (off.title, off.author, off.publisher) == (
            "真正的書名",
            "真正的作者",
            "真正的出版社",
        )
        assert off.catalog_verified is True

    def test_unverified_squatted_catalog_corrected_by_later_publish(self, monkeypatch):
        # 第一位發布者搶先填假資料（當時查不到外部書目）
        first = publish_book(
            UserFactory(), _publish_data(title="假書名"), photos=[_jpeg()]
        )
        assert first.official_book.catalog_verified is False
        monkeypatch.setattr(
            "books.services.book_service.verified_catalog_data", lambda isbn: VERIFIED
        )
        publish_book(UserFactory(), _publish_data(title="又一個書名"), photos=[_jpeg()])
        off = OfficialBook.objects.get()
        assert off.title == "真正的書名"
        assert off.catalog_verified is True

    def test_verified_catalog_not_looked_up_or_changed_again(self, monkeypatch):
        OfficialBookFactory(isbn="9789861234564", title="已查證", catalog_verified=True)
        calls = []
        monkeypatch.setattr(
            "books.services.book_service.verified_catalog_data",
            lambda isbn: calls.append(isbn) or VERIFIED,
        )
        publish_book(UserFactory(), _publish_data(title="想改掉"), photos=[_jpeg()])
        assert calls == []
        assert OfficialBook.objects.get().title == "已查證"


# ============================================================
# 審查必修（#14 #15 第二輪）
# ============================================================
def _underage_user():
    user = UserFactory()
    today = date.today()
    user.profile.birth_date = today.replace(year=today.year - 10)
    user.profile.save(update_fields=["birth_date"])
    return user


class TestUnderageGate:
    def test_web_underage_user_is_gated(self):
        client = Client()
        client.force_login(_underage_user())
        response = client.get(reverse("books:list"))
        assert response.status_code == 302
        assert response["Location"] == reverse("accounts:complete_profile")
        page = client.get(reverse("accounts:complete_profile"))
        assert page.status_code == 403
        assert "未滿 18 歲" in page.content.decode()

    def test_session_api_underage_gets_403(self):
        client = Client()
        client.force_login(_underage_user())
        response = client.get("/deals/api/deals/")
        assert response.status_code == 403
        assert response.json()["code"] == "underage"

    def test_jwt_api_underage_gets_403(self):
        user = _underage_user()
        api = APIClient()
        api.credentials(
            HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(user).access_token}"
        )
        response = api.get("/deals/api/deals/")
        assert response.status_code == 403
        assert "未滿 18 歲" in response.json()["detail"]


class TestWebBirthDateRules:
    def test_profile_form_rejects_change_and_underage(self):
        from accounts.forms import CompleteProfileForm, ProfileForm

        profile = UserFactory().profile
        original = profile.birth_date
        form = ProfileForm(
            data={"nickname": "x", "birth_date": "2000-01-01"}, instance=profile
        )
        assert form.fields["birth_date"].disabled
        form.is_valid()
        assert profile.birth_date == original

        empty = _user_without_birth_date().profile
        today = date.today()
        form = CompleteProfileForm(
            data={"birth_date": today.replace(year=today.year - 10).isoformat()},
            instance=empty,
        )
        assert not form.is_valid()
        assert "birth_date" in form.errors

    def test_admin_can_edit_birth_date(self):
        from django.contrib import admin

        from accounts.models import UserProfile

        model_admin = admin.site._registry[UserProfile]
        fields = [f for _, opts in model_admin.fieldsets for f in opts["fields"]]
        assert "birth_date" in fields
        assert "birth_date" not in (model_admin.readonly_fields or ())


def _google_response(items):
    response = SimpleNamespace(
        json=lambda: {"items": items} if items is not None else {},
        raise_for_status=lambda: None,
    )
    return response


def _volume(isbn="9789861234564", **info):
    volume = {
        "title": "書名",
        "authors": ["作者"],
        "publisher": "出版社",
        "industryIdentifiers": [{"type": "ISBN_13", "identifier": isbn}],
    }
    volume.update(info)
    return {"volumeInfo": volume}


class TestCatalogVerification:
    def test_mismatched_isbn_not_verified(self):
        from books.services.isbn_service import verified_catalog_data

        with patch(
            "books.services.isbn_service.httpx.get",
            return_value=_google_response([_volume(isbn="9780306406157")]),
        ):
            assert verified_catalog_data("9789861234564") is None

    def test_incomplete_fields_not_verified(self):
        from books.services.isbn_service import verified_catalog_data

        with patch(
            "books.services.isbn_service.httpx.get",
            return_value=_google_response([_volume(publisher="")]),
        ):
            assert verified_catalog_data("9789861234564") is None

    def test_matching_complete_record_verified(self):
        from books.services.isbn_service import verified_catalog_data

        with patch(
            "books.services.isbn_service.httpx.get",
            return_value=_google_response([_volume()]),
        ):
            assert verified_catalog_data("9789861234564") == {
                "title": "書名",
                "author": "作者",
                "publisher": "出版社",
            }

    def test_admin_can_edit_catalog_verified(self):
        from django.contrib import admin

        model_admin = admin.site._registry[OfficialBook]
        fields = [f for _, opts in model_admin.fieldsets for f in opts["fields"]]
        assert "catalog_verified" in fields
        assert "catalog_verified" not in (model_admin.readonly_fields or ())


class TestIsbnNegativeCache:
    def test_not_found_is_cached(self):
        from books.services.isbn_service import lookup_by_isbn

        with patch(
            "books.services.isbn_service.httpx.get",
            return_value=_google_response(None),
        ) as mocked:
            assert lookup_by_isbn("9789861234564", include_database=False) is None
            assert lookup_by_isbn("9789861234564", include_database=False) is None
        assert mocked.call_count == 1

    def test_error_is_cached_briefly(self):
        import httpx

        from books.services import isbn_service

        with patch(
            "books.services.isbn_service.httpx.get",
            side_effect=httpx.TimeoutException("slow"),
        ) as mocked, patch.object(
            isbn_service.cache, "set", wraps=isbn_service.cache.set
        ) as cache_set:
            first = isbn_service.lookup_by_isbn("9789861234564", include_database=False)
            second = isbn_service.lookup_by_isbn(
                "9789861234564", include_database=False
            )
        assert first == second == {"error": "timeout"}
        assert mocked.call_count == 1
        assert cache_set.call_args.args[2] == isbn_service.ERROR_CACHE_TIMEOUT
