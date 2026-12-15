"""
停權、申訴、違規後台的回歸測試（安全審查 #16）。

Lucas 選定的做法：
1. 停權中只能看停權說明、申訴、通知、匯出資料、完成手上書籍歸還
2. 還沒面交的借閱／轉讓自動取消並通知對方；已面交的保留，只能完成歸還
3. 帳號停權申訴核准後自動解除對應處分；駁回不動
4. banned 群組轉成永久停權處分
5. 不做 JWT refresh 輪替，每個請求都重新檢查
"""

import importlib
from datetime import timedelta

import pytest
from django.contrib.admin.sites import AdminSite
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.test import Client, RequestFactory
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from accounts.admin import (
    AppealAdmin,
    UserProfileAdmin,
    ViolationAdmin,
    ViolationAdminForm,
)
from accounts.models import Appeal, UserProfile, Violation
from accounts.services import appeal_service
from accounts.services.violation_service import ViolationService, sync_suspension
from accounts.tasks import lift_expired_suspensions
from books.services import publish_book
from deals.models import Deal, Notification
from deals.services.deal_service import accept_deal, create_deal
from tests.factories import SharedBookFactory, UserFactory
from tests.helpers import meet

pytestmark = pytest.mark.django_db

LONG_TEXT = "我認為這次停權是誤會，當天我有準時到場並留下訊息，" * 3


def _suspend(user, admin=None, permanent=False, days=7):
    return ViolationService.create_violation(
        user=user,
        action_type=Violation.ActionType.PERMANENT_SUSPENSION
        if permanent
        else Violation.ActionType.TEMPORARY_SUSPENSION,
        severity=Violation.Severity.MODERATE,
        violation_type=Violation.ViolationType.MISSED_MEETING,
        description="多次未依約定面交",
        created_by=admin or UserFactory(is_staff=True),
        suspension_days=None if permanent else days,
    )


def _profile(user):
    return UserProfile.objects.get(user=user)


def _jwt_client(user):
    client = APIClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(user).access_token}"
    )
    return client


# ---------------------------------------------------------------------------
# Violation 是唯一紀錄：開立、解除、期滿都同步 profile
# ---------------------------------------------------------------------------
class TestSuspensionSync:
    def test_temporary_suspension_sets_profile(self):
        user = UserFactory()
        violation = _suspend(user, days=10)
        profile = _profile(user)
        assert profile.is_suspended is True
        assert profile.is_currently_suspended is True
        expected = violation.created_at + timedelta(days=10)
        assert abs((profile.suspension_end_date - expected).total_seconds()) < 1

    def test_temporary_days_must_be_7_to_30(self):
        user = UserFactory()
        for days in (None, 0, 6, 31):
            with pytest.raises(ValidationError):
                _suspend(user, days=days)
        assert not Violation.objects.filter(user=user).exists()

    def test_permanent_wins_over_temporary(self):
        user = UserFactory()
        _suspend(user, days=7)
        _suspend(user, permanent=True)
        profile = _profile(user)
        assert profile.is_suspended is True
        assert profile.suspension_end_date is None

    def test_lifting_one_keeps_the_other(self):
        user = UserFactory()
        admin = UserFactory(is_staff=True)
        first = _suspend(user, admin, days=7)
        second = _suspend(user, admin, days=20)
        ViolationService.lift_violation(second, admin)
        profile = _profile(user)
        assert profile.is_suspended is True
        expected = first.created_at + timedelta(days=7)
        assert abs((profile.suspension_end_date - expected).total_seconds()) < 1
        ViolationService.lift_violation(first, admin)
        assert _profile(user).is_suspended is False

    def test_daily_task_lifts_expired(self):
        user = UserFactory()
        violation = _suspend(user, days=7)
        Violation.objects.filter(pk=violation.pk).update(
            created_at=timezone.now() - timedelta(days=8)
        )
        assert lift_expired_suspensions() == 1
        violation.refresh_from_db()
        assert violation.is_active is False
        assert _profile(user).is_suspended is False

    def test_warning_does_not_suspend(self):
        user = UserFactory()
        ViolationService.create_violation(
            user=user,
            action_type=Violation.ActionType.WARNING,
            severity=Violation.Severity.MINOR,
            violation_type=Violation.ViolationType.LATE_RETURN,
            description="逾期一天",
            created_by=UserFactory(is_staff=True),
        )
        assert _profile(user).is_suspended is False


# ---------------------------------------------------------------------------
# 停權中能用和不能用的頁面
# ---------------------------------------------------------------------------
class TestSuspensionGateWeb:
    def setup_method(self):
        self.user = UserFactory()
        _suspend(self.user)
        self.client = Client()
        self.client.force_login(self.user)

    @pytest.mark.parametrize(
        "name", ["books:list", "accounts:profile_edit", "accounts:profile"]
    )
    def test_other_pages_redirect_to_notice(self, name):
        response = self.client.get(reverse(name))
        assert response.status_code == 302
        assert response["Location"] == reverse("accounts:suspended")

    @pytest.mark.parametrize(
        "name",
        [
            "accounts:suspended",
            "accounts:appeal_list",
            "accounts:appeal_create",
            "deals:notification_list",
            "deals:list",
        ],
    )
    def test_allowed_pages_open(self, name):
        response = self.client.get(reverse(name))
        assert response.status_code == 200

    def test_notice_shows_reason(self):
        response = self.client.get(reverse("accounts:suspended"))
        assert "多次未依約定面交" in response.content.decode()

    def test_not_suspended_user_is_not_gated(self):
        other = UserFactory()
        client = Client()
        client.force_login(other)
        assert client.get(reverse("accounts:profile")).status_code == 200
        # 沒停權的人開停權說明頁會被導回首頁
        assert client.get(reverse("accounts:suspended")).status_code == 302

    def test_expired_suspension_no_longer_gates(self):
        profile = _profile(self.user)
        profile.suspension_end_date = timezone.now() - timedelta(minutes=1)
        profile.save(update_fields=["suspension_end_date"])
        assert self.client.get(reverse("accounts:profile")).status_code == 200


class TestSuspensionGateApi:
    def test_jwt_suspended_blocked_on_book_api(self):
        user = UserFactory()
        client = _jwt_client(user)
        url = reverse("books:shared-list")
        assert client.get(url).status_code == 200
        _suspend(user)
        # 不用等 token 過期，下一個請求就擋（決定 5）
        response = client.get(url)
        assert response.status_code == 403
        assert response.json()["detail"].startswith("你的帳號目前停權中")

    def test_jwt_suspended_can_read_notifications_and_deals(self):
        user = UserFactory()
        _suspend(user)
        client = _jwt_client(user)
        assert client.get(reverse("deals:notification-list")).status_code == 200
        assert client.get(reverse("deals:deal-list")).status_code == 200
        assert client.get(reverse("accounts:api_me")).status_code == 200

    def test_session_api_blocked(self):
        user = UserFactory()
        _suspend(user)
        client = Client()
        client.force_login(user)
        response = client.get(reverse("books:shared-list"))
        assert response.status_code == 403
        assert response.json()["code"] == "account_suspended"


# ---------------------------------------------------------------------------
# 交易：停權時取消未面交的借閱／轉讓；停權中仍可歸還
# ---------------------------------------------------------------------------
@pytest.mark.django_db(transaction=True)
class TestSuspensionDeals:
    def _loan(self):
        owner = UserFactory()
        applicant = UserFactory()
        book = SharedBookFactory(owner=owner, status="T", transferability="RETURN")
        return create_deal(applicant, book, Deal.DealType.LOAN), owner, applicant

    def test_requested_deal_cancelled_when_applicant_suspended(self):
        deal, owner, applicant = self._loan()
        _suspend(applicant)
        deal.refresh_from_db()
        assert deal.status == Deal.Status.CANCELLED
        deal.shared_book.refresh_from_db()
        assert deal.shared_book.status == "T"
        assert Notification.objects.filter(recipient=owner).exists()

    def test_requested_deal_declined_when_responder_suspended(self):
        deal, owner, applicant = self._loan()
        _suspend(owner)
        deal.refresh_from_db()
        assert deal.status == Deal.Status.CANCELLED
        assert Notification.objects.filter(recipient=applicant).exists()

    def test_responded_deal_cancelled(self):
        deal, owner, applicant = self._loan()
        accept_deal(deal)
        _suspend(applicant)
        deal.refresh_from_db()
        assert deal.status == Deal.Status.CANCELLED

    def test_meeted_deal_kept(self):
        deal, owner, applicant = self._loan()
        accept_deal(deal)
        meet(deal)
        _suspend(applicant)
        deal.refresh_from_db()
        assert deal.status == Deal.Status.MEETED

    def test_suspended_cannot_start_loan(self):
        applicant = UserFactory()
        _suspend(applicant)
        book = SharedBookFactory(status="T", transferability="RETURN")
        with pytest.raises(ValidationError, match="停權"):
            create_deal(applicant, book, Deal.DealType.LOAN)

    def test_suspended_cannot_accept_loan(self):
        deal, owner, applicant = self._loan()
        Violation.objects.create(
            user=owner,
            action_type=Violation.ActionType.PERMANENT_SUSPENSION,
            severity=Violation.Severity.SEVERE,
            violation_type=Violation.ViolationType.OTHER,
            description="直接寫入的處分，不走取消流程",
        )
        sync_suspension(owner)
        deal.refresh_from_db()
        with pytest.raises(ValidationError, match="停權"):
            accept_deal(deal)

    def test_suspended_keeper_can_still_return(self):
        owner = UserFactory()
        keeper = UserFactory()
        book = SharedBookFactory(
            owner=owner, keeper=keeper, status="R", transferability="RETURN"
        )
        _suspend(keeper)
        deal = create_deal(keeper, book, Deal.DealType.RESTORE)
        assert deal.status == Deal.Status.REQUESTED


def test_suspended_cannot_publish_book():
    user = UserFactory()
    _suspend(user)
    with pytest.raises(ValidationError, match="停權"):
        publish_book(
            user,
            {
                "isbn": "9789861234564",
                "title": "測試",
                "author": "作者",
                "publisher": "出版社",
                "category": "",
                "transferability": "RETURN",
                "condition_description": "良好",
                "loan_duration_days": 30,
            },
        )


# ---------------------------------------------------------------------------
# 申訴：核准帳號停權申訴會解除對應處分
# ---------------------------------------------------------------------------
class TestAppealLifting:
    def _appeal(self, user, appeal_type=Appeal.AppealType.ACCOUNT_SUSPENSION):
        return appeal_service.create_appeal(user, appeal_type, "停權申訴", LONG_TEXT)

    def test_approve_lifts_linked_suspension(self):
        user = UserFactory()
        admin = UserFactory(is_staff=True)
        violation = _suspend(user, admin)
        appeal = self._appeal(user)
        violation.refresh_from_db()
        assert violation.related_appeal_id == appeal.id
        appeal_service.submit_for_review(appeal.id)
        appeal_service.review_appeal(appeal.id, admin, "approve")
        violation.refresh_from_db()
        assert violation.is_active is False
        assert violation.lifted_by == admin
        assert _profile(user).is_suspended is False

    def test_reject_keeps_suspension(self):
        user = UserFactory()
        admin = UserFactory(is_staff=True)
        violation = _suspend(user, admin)
        appeal = self._appeal(user)
        appeal_service.submit_for_review(appeal.id)
        appeal_service.review_appeal(appeal.id, admin, "reject")
        violation.refresh_from_db()
        assert violation.is_active is True
        assert _profile(user).is_suspended is True

    def test_suspension_issued_after_appeal_is_not_lifted(self):
        user = UserFactory()
        admin = UserFactory(is_staff=True)
        _suspend(user, admin, days=7)
        appeal = self._appeal(user)
        later = _suspend(user, admin, permanent=True)
        appeal_service.submit_for_review(appeal.id)
        appeal_service.review_appeal(appeal.id, admin, "approve")
        later.refresh_from_db()
        assert later.is_active is True
        assert _profile(user).is_suspended is True

    def test_other_appeal_type_only_changes_status(self):
        user = UserFactory()
        admin = UserFactory(is_staff=True)
        violation = _suspend(user, admin)
        appeal = self._appeal(user, Appeal.AppealType.RATING_DISPUTE)
        appeal_service.submit_for_review(appeal.id)
        appeal_service.review_appeal(appeal.id, admin, "approve")
        violation.refresh_from_db()
        assert violation.is_active is True


# ---------------------------------------------------------------------------
# 後台：一律經過 service
# ---------------------------------------------------------------------------
class TestAdmin:
    def setup_method(self):
        self.site = AdminSite()
        self.admin_user = UserFactory(is_staff=True, is_superuser=True)
        self.request = RequestFactory().post("/admin/")
        self.request.user = self.admin_user
        self.request._messages = _NullMessages()

    def test_profile_admin_suspend_creates_violation(self):
        user = UserFactory()
        model_admin = UserProfileAdmin(UserProfile, self.site)
        model_admin.suspend_temporary(
            self.request, UserProfile.objects.filter(user=user)
        )
        violation = Violation.objects.get(user=user)
        assert violation.suspension_days == 7
        assert violation.created_by == self.admin_user
        assert _profile(user).is_suspended is True

        model_admin.lift_suspension(self.request, UserProfile.objects.filter(user=user))
        violation.refresh_from_db()
        assert violation.is_active is False
        assert _profile(user).is_suspended is False

    def test_profile_admin_suspension_fields_read_only(self):
        model_admin = UserProfileAdmin(UserProfile, self.site)
        fields = model_admin.get_readonly_fields(self.request)
        assert {"is_suspended", "suspension_end_date", "suspension_reason"} <= set(
            fields
        )

    def test_violation_admin_actions_exist(self):
        from django.contrib import admin

        # 原本列了兩個不存在的動作，列表頁一開就會出錯
        registered = admin.site._registry[Violation]
        assert registered.check() == []
        assert "lift_violation" in registered.get_actions(self.request)

    def test_violation_admin_add_goes_through_service(self):
        user = UserFactory()
        model_admin = ViolationAdmin(Violation, self.site)
        obj = Violation(
            user=user,
            action_type=Violation.ActionType.TEMPORARY_SUSPENSION,
            severity=Violation.Severity.MODERATE,
            violation_type=Violation.ViolationType.OTHER,
            description="後台開立",
            suspension_days=14,
        )
        model_admin.save_model(self.request, obj, form=None, change=False)
        assert Violation.objects.filter(user=user).count() == 1
        assert _profile(user).is_suspended is True

    def test_violation_admin_form_checks_days(self):
        form = ViolationAdminForm(
            data={
                "user": UserFactory().pk,
                "action_type": Violation.ActionType.TEMPORARY_SUSPENSION,
                "severity": Violation.Severity.MODERATE,
                "violation_type": Violation.ViolationType.OTHER,
                "description": "天數太少",
                "suspension_days": 3,
                "is_active": True,
                "created_by": self.admin_user.pk,
            }
        )
        assert not form.is_valid()
        assert "suspension_days" in form.errors

    def test_appeal_admin_approve_lifts(self):
        user = UserFactory()
        violation = _suspend(user, self.admin_user)
        appeal = appeal_service.create_appeal(
            user, Appeal.AppealType.ACCOUNT_SUSPENSION, "停權申訴", LONG_TEXT
        )
        model_admin = AppealAdmin(Appeal, self.site)
        model_admin.mark_under_review(self.request, Appeal.objects.filter(pk=appeal.pk))
        model_admin.mark_approved(self.request, Appeal.objects.filter(pk=appeal.pk))
        appeal.refresh_from_db()
        assert appeal.status == Appeal.Status.APPROVED
        violation.refresh_from_db()
        assert violation.is_active is False


class _NullMessages:
    def add(self, *args, **kwargs):
        pass


# ---------------------------------------------------------------------------
# 資料遷移：banned 群組轉成永久停權處分
# ---------------------------------------------------------------------------
def test_banned_group_migration():
    from django.apps import apps

    migration = importlib.import_module(
        "accounts.migrations.0018_banned_group_to_violation"
    )
    banned = Group.objects.get_or_create(name="banned")[0]
    restricted = Group.objects.get_or_create(name="restricted")[0]
    user = UserFactory()
    user.groups.add(banned)
    limited = UserFactory()
    limited.groups.add(restricted)

    migration.banned_group_to_violation(apps, None)

    violation = Violation.objects.get(user=user)
    assert violation.action_type == Violation.ActionType.PERMANENT_SUSPENSION
    assert _profile(user).is_currently_suspended is True
    assert not user.groups.filter(name="banned").exists()
    # restricted（限制借閱）不動
    assert limited.groups.filter(name="restricted").exists()
    assert not Violation.objects.filter(user=limited).exists()
