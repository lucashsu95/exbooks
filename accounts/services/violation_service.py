"""
違規處分服務層。
處理用戶違規處分的建立、查詢、解除等業務邏輯。
"""

import logging
from typing import Optional, TYPE_CHECKING
from django.core.exceptions import ValidationError
from django.utils import timezone
from django.db import transaction
from django.db.models import QuerySet
from django.contrib.auth import get_user_model

from accounts.models import TrustScoreLedger, UserProfile, Violation
from accounts.services.trust_service import record_trust_snapshot

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from accounts.models import Appeal

User = get_user_model()


SUSPENSION_ACTIONS = (
    Violation.ActionType.TEMPORARY_SUSPENSION,
    Violation.ActionType.PERMANENT_SUSPENSION,
)
TEMPORARY_SUSPENSION_DAYS_RANGE = (7, 30)


def suspension_end(violation: Violation):
    """暫時停權的結束時間（建立時間加停權天數）；永久停權回傳 None。"""
    if violation.action_type != Violation.ActionType.TEMPORARY_SUSPENSION:
        return None
    return violation.created_at + timezone.timedelta(
        days=violation.suspension_days or TEMPORARY_SUSPENSION_DAYS_RANGE[0]
    )


@transaction.atomic
def sync_suspension(user) -> UserProfile:
    """
    依「生效中的停權處分」重算 UserProfile 的停權欄位（#16）。

    Violation 是處分的唯一紀錄，profile 上的 is_suspended、suspension_end_date、
    suspension_reason 只是由它算出來的結果。發處分、解除處分、申訴核准、
    期滿清理最後都呼叫這裡，三條路的狀態就不會再對不起來。
    已期滿的暫時停權會順便標成失效。
    """
    now = timezone.now()
    profile = UserProfile.objects.select_for_update().get(user=user)
    active = list(
        Violation.objects.select_for_update()
        .filter(user=user, action_type__in=SUSPENSION_ACTIONS, is_active=True)
        .order_by("-created_at")
    )

    still_active = []
    for violation in active:
        end = suspension_end(violation)
        if end is not None and end <= now:
            violation.is_active = False
            violation.lifted_at = now
            violation.save(update_fields=["is_active", "lifted_at", "updated_at"])
        else:
            still_active.append(violation)

    permanent = [
        v
        for v in still_active
        if v.action_type == Violation.ActionType.PERMANENT_SUSPENSION
    ]
    if permanent:
        profile.is_suspended = True
        profile.suspension_end_date = None
        profile.suspension_reason = permanent[0].description
    elif still_active:
        profile.is_suspended = True
        profile.suspension_end_date = max(suspension_end(v) for v in still_active)
        profile.suspension_reason = still_active[0].description
    else:
        profile.is_suspended = False
        profile.suspension_end_date = None
        profile.suspension_reason = ""
    profile.save(
        update_fields=[
            "is_suspended",
            "suspension_end_date",
            "suspension_reason",
            "updated_at",
        ]
    )
    return profile


class ViolationService:
    """違規處分服務"""

    @staticmethod
    def create_violation(
        user: User,
        action_type: str,
        severity: str,
        violation_type: str,
        description: str,
        created_by: User,
        suspension_days: Optional[int] = None,
        related_appeal: Optional["Appeal"] = None,
    ) -> Violation:
        """
        建立違規處分。

        Args:
            user: 被處分的用戶
            action_type: 處分類型（warning/temporary_suspension/permanent_suspension）
            severity: 違規等級（minor/moderate/severe）
            violation_type: 違規行為類型
            description: 違規描述
            created_by: 處分者
            suspension_days: 停權天數（暫時停權時必填）
            related_appeal: 相關申訴（選填）

        Returns:
            Violation: 建立的違規處分
        """
        if created_by is not None and created_by.pk == user.pk:
            raise ValidationError("不能對自己開立處分")
        if action_type == Violation.ActionType.TEMPORARY_SUSPENSION:
            low, high = TEMPORARY_SUSPENSION_DAYS_RANGE
            if suspension_days is None or not low <= suspension_days <= high:
                raise ValidationError(f"暫時停權天數需為 {low}～{high} 天")
        elif action_type == Violation.ActionType.PERMANENT_SUSPENSION:
            suspension_days = None

        with transaction.atomic():
            violation = Violation.objects.create(
                user=user,
                action_type=action_type,
                severity=severity,
                violation_type=violation_type,
                description=description,
                created_by=created_by,
                suspension_days=suspension_days,
                related_appeal=related_appeal,
            )

            if action_type in SUSPENSION_ACTIONS:
                sync_suspension(user)
                # 停權時取消還沒面交的借閱／轉讓交易（#16）
                from deals.services.deal_service import cancel_pending_deals_for_suspension

                cancel_pending_deals_for_suspension(user)

            record_trust_snapshot(
                user,
                source=TrustScoreLedger.Source.VIOLATION,
                payload={
                    "violation_id": str(violation.id),
                    "action_type": action_type,
                    "violation_type": violation_type,
                },
            )

            logger.info(
                "violation created",
                extra={
                    "violation_id": violation.id,
                    "user_id": user.id,
                    "action_type": action_type,
                    "violation_type": violation_type,
                },
            )
            return violation

    @staticmethod
    def lift_violation(violation: Violation, lifted_by: User) -> None:
        """
        解除處分（提前解權）。

        Args:
            violation: 要解除的違規處分
            lifted_by: 解除者
        """
        if lifted_by is not None and lifted_by.pk == violation.user_id:
            raise ValidationError("不能解除自己的處分")
        with transaction.atomic():
            violation.lift(lifted_by)
            profile = sync_suspension(violation.user)
            logger.info(
                "violation lifted",
                extra={
                    "violation_id": violation.id,
                    "user_id": violation.user_id,
                    "lifted_by_id": lifted_by.id,
                    "still_suspended": profile.is_suspended,
                },
            )

    @staticmethod
    def lift_all_suspensions(user: User, lifted_by: User) -> int:
        """解除使用者所有生效中的停權處分（後台「解除停權」用）。"""
        with transaction.atomic():
            violations = list(
                Violation.objects.select_for_update().filter(
                    user=user, is_active=True, action_type__in=SUSPENSION_ACTIONS
                )
            )
            for violation in violations:
                violation.lift(lifted_by)
            sync_suspension(user)
            logger.info(
                "all suspensions lifted",
                extra={
                    "user_id": user.pk,
                    "count": len(violations),
                    "lifted_by_id": lifted_by.pk,
                },
            )
            return len(violations)

    @staticmethod
    def get_user_violations(
        user: User, is_active: Optional[bool] = None
    ) -> "QuerySet[Violation]":
        """
        取得用戶的違規處分列表。

        Args:
            user: 用戶
            is_active: 是否只查詢生效中的處分（選填）

        Returns:
            QuerySet: 違規處分列表
        """
        queryset = Violation.objects.filter(user=user).select_related(
            "created_by", "lifted_by"
        )

        if is_active is not None:
            queryset = queryset.filter(is_active=is_active)

        return queryset.order_by("-created_at")

    @staticmethod
    def get_active_suspensions() -> QuerySet[Violation]:
        """
        取得所有生效中的停權處分。

        Returns:
            QuerySet: 生效中的停權處分列表
        """
        return Violation.objects.filter(
            action_type__in=[
                Violation.ActionType.TEMPORARY_SUSPENSION,
                Violation.ActionType.PERMANENT_SUSPENSION,
            ],
            is_active=True,
        ).select_related("user", "created_by")

    @staticmethod
    def check_and_lift_expired_suspensions() -> int:
        """
        檢查並解除已期滿的暫時停權。
        系統定時任務可呼叫此方法。

        Returns:
            int: 解除的停權數量
        """
        now = timezone.now()
        user_ids = set(
            Violation.objects.filter(
                action_type=Violation.ActionType.TEMPORARY_SUSPENSION,
                is_active=True,
            ).values_list("user_id", flat=True)
        )
        count = 0
        for user in User.objects.filter(pk__in=user_ids):
            before = Violation.objects.filter(
                user=user,
                action_type=Violation.ActionType.TEMPORARY_SUSPENSION,
                is_active=True,
            ).count()
            sync_suspension(user)
            after = Violation.objects.filter(
                user=user,
                action_type=Violation.ActionType.TEMPORARY_SUSPENSION,
                is_active=True,
            ).count()
            count += before - after

        logger.info(
            "expired suspensions lifted",
            extra={"count": count, "checked_at": now.isoformat()},
        )
        return count


# 模組級匯出
violation_service = ViolationService()
