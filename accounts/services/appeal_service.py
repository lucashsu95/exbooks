"""申訴服務層

處理申訴的建立、審核、取消等業務邏輯。
使用 django-fsm 管理狀態轉換。
"""

import logging

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django_fsm import can_proceed

from accounts.models import Appeal, Violation
from accounts.services.violation_service import SUSPENSION_ACTIONS, sync_suspension
from deals.models import Notification
from deals.services.notification_service import notify


logger = logging.getLogger(__name__)

MIN_DESCRIPTION_LENGTH = 50


@transaction.atomic
def create_appeal(user, appeal_type, title, description, evidence=None):
    """建立申訴

    Args:
        user: 申訴用戶
        appeal_type: 申訴類型
        title: 申訴標題
        description: 申訴描述（至少 50 字元）
        evidence: 證據文件（選填）

    Returns:
        Appeal: 建立的申訴物件

    Raises:
        ValidationError: 描述過短
    """
    if len(description) < MIN_DESCRIPTION_LENGTH:
        raise ValidationError("申訴描述需至少 50 字元")

    appeal = Appeal.objects.create(
        user=user,
        appeal_type=appeal_type,
        title=title,
        description=description,
        evidence=evidence,
    )

    if appeal_type == Appeal.AppealType.ACCOUNT_SUSPENSION:
        _link_active_suspensions(user, appeal)

    # 發送通知給用戶確認
    notify(
        recipient=user,
        notification_type=Notification.NotificationType.APPEAL_SUBMITTED,
        title="申訴已送出",
        message=f"您的申訴「{title}」已送出，我們將儘快處理。",
    )

    logger.info(
        "appeal created",
        extra={
            "appeal_id": appeal.id,
            "user_id": user.id,
            "appeal_type": appeal_type,
        },
    )
    return appeal


@transaction.atomic
def submit_for_review(appeal_id):
    """提交審核（管理員開始處理）

    使用 FSM 狀態轉換：SUBMITTED → UNDER_REVIEW

    Args:
        appeal_id: 申訴 ID

    Returns:
        Appeal: 更新後的申訴物件

    Raises:
        ValidationError: 申訴狀態無法執行此操作
    """
    appeal = Appeal.objects.select_for_update().get(id=appeal_id)

    if not can_proceed(appeal.start_review):
        raise ValidationError("申訴狀態無法執行此操作")

    appeal.start_review()
    appeal.save()

    logger.info(
        "appeal submitted for review",
        extra={"appeal_id": appeal_id},
    )
    return appeal


@transaction.atomic
def review_appeal(appeal_id, reviewer, decision, notes=""):
    """審核申訴

    使用 FSM 狀態轉換：
    - UNDER_REVIEW → APPROVED（核准）
    - UNDER_REVIEW → REJECTED（駁回）

    Args:
        appeal_id: 申訴 ID
        reviewer: 審核者
        decision: 審核決定 ("approve" 或 "reject")
        notes: 審核備註

    Returns:
        Appeal: 更新後的申訴物件

    Raises:
        ValidationError: 申訴狀態無法執行此操作
    """
    appeal = Appeal.objects.select_for_update().get(id=appeal_id)

    if reviewer is not None and appeal.user_id == reviewer.pk:
        raise ValidationError("不能審核自己的申訴")

    # 選擇對應的 FSM 轉換方法
    if decision == "approve":
        if not can_proceed(appeal.approve):
            raise ValidationError("申訴狀態無法執行此操作")
        appeal.approve()
    else:
        if not can_proceed(appeal.reject):
            raise ValidationError("申訴狀態無法執行此操作")
        appeal.reject()

    # 更新審核相關欄位
    appeal.resolution_notes = notes
    appeal.resolved_by = reviewer
    appeal.resolved_at = timezone.now()
    appeal.save()

    # 帳號停權申訴核准：解除這筆申訴所針對的停權處分，再重算停權狀態（#16）。
    # 駁回不動處分；其他類型的申訴只改狀態。
    if (
        decision == "approve"
        and appeal.appeal_type == Appeal.AppealType.ACCOUNT_SUSPENSION
    ):
        _lift_appealed_suspensions(appeal, reviewer)

    # 發送審核結果通知
    notify(
        recipient=appeal.user,
        notification_type=Notification.NotificationType.APPEAL_RESOLVED,
        title=f"申訴審核結果：{appeal.get_status_display()}",
        message=f"您的申訴「{appeal.title}」審核結果為{appeal.get_status_display()}。",
    )

    logger.info(
        "appeal reviewed",
        extra={
            "appeal_id": appeal_id,
            "reviewer_id": reviewer.id,
            "decision": decision,
        },
    )
    return appeal


def _active_suspensions(user):
    return Violation.objects.filter(
        user=user, is_active=True, action_type__in=SUSPENSION_ACTIONS
    )


# 已經結束、但沒解除停權的申訴；處分連到這些申訴時，視同還沒有人申訴
_FINISHED_WITHOUT_LIFT = (Appeal.Status.REJECTED, Appeal.Status.CLOSED)


def _unclaimed(queryset):
    """還沒有進行中或已核准的申訴針對的處分（沒連結，或連到已駁回、已取消的申訴）。"""
    return queryset.filter(
        Q(related_appeal__isnull=True)
        | Q(related_appeal__status__in=_FINISHED_WITHOUT_LIFT)
    )


def _link_active_suspensions(user, appeal):
    """帳號停權申訴送出時，記下它針對的是哪幾筆生效中的停權處分。

    前一次申訴被駁回或自己取消後重新申訴，處分要改連到新的申訴，
    不然新申訴核准時找不到要解除的處分。
    """
    ids = list(
        _unclaimed(_active_suspensions(user)).values_list("pk", flat=True)
    )
    Violation.objects.filter(pk__in=ids).update(related_appeal=appeal)


def _lift_appealed_suspensions(appeal, reviewer):
    """解除申訴針對的停權處分。

    舊資料沒有連結時，改解除申訴送出前就存在的停權處分；
    申訴之後才開的新處分不在這次申訴範圍內，不會被一起解除。
    """
    targets = _active_suspensions(appeal.user).filter(related_appeal=appeal)
    if not targets.exists():
        targets = _unclaimed(_active_suspensions(appeal.user)).filter(
            created_at__lte=appeal.created_at
        )
    lifted_ids = []
    for violation in targets.select_for_update():
        violation.lift(reviewer)
        lifted_ids.append(violation.id)
    sync_suspension(appeal.user)
    logger.info(
        "suspensions lifted by appeal",
        extra={"appeal_id": appeal.id, "violation_ids": lifted_ids},
    )
    return lifted_ids


def get_user_appeals(user, status=None):
    """取得用戶申訴列表

    Args:
        user: 用戶
        status: 狀態篩選（選填）

    Returns:
        QuerySet: 申訴列表
    """
    queryset = Appeal.objects.filter(user=user).select_related("resolved_by")

    if status:
        queryset = queryset.filter(status=status)

    return queryset.order_by("-created_at")


def get_appeal_by_id(appeal_id):
    """取得單一申訴

    Args:
        appeal_id: 申訴 ID

    Returns:
        Appeal: 申訴物件

    Raises:
        Appeal.DoesNotExist: 申訴不存在
    """
    return Appeal.objects.select_related("user", "resolved_by").get(id=appeal_id)


@transaction.atomic
def cancel_appeal(appeal_id, user):
    """取消申訴

    使用 FSM 狀態轉換：SUBMITTED → CLOSED

    Args:
        appeal_id: 申訴 ID
        user: 取消者

    Returns:
        Appeal: 更新後的申訴物件

    Raises:
        ValidationError: 無權限修改此申訴或申訴狀態無法取消
    """
    appeal = Appeal.objects.select_for_update().get(id=appeal_id)

    if appeal.user != user:
        raise ValidationError("無權限修改此申訴")

    if not can_proceed(appeal.close):
        raise ValidationError("申訴狀態無法取消")

    appeal.close()
    appeal.save()

    logger.info(
        "appeal cancelled",
        extra={"appeal_id": appeal_id, "user_id": user.id},
    )
    return appeal
