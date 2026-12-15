import logging
from datetime import timedelta

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from accounts.models import TrustScoreLedger
from deals.models import Deal, Rating, ExchangeEvent
from deals.services.exchange_event_service import record_exchange_event
from deals.services.notification_service import notify_rating_pending

logger = logging.getLogger(__name__)


def create_rating(
    deal, rater, friendliness_score, punctuality_score, accuracy_score, comment=""
):
    """
    建立交易評價。

    Rules:
    - 僅面交完成後（M 狀態）可評價
    - 每人每筆交易只能評一次（UniqueConstraint 保障）
    - 評價者必須是該筆交易的申請者或回應者
    - BR-9: 雙方均完成評價後，Deal.status 自動變為 D

    Returns:
        Rating: 建立的評價
    """
    with transaction.atomic():
        # 鎖住交易再看旗標（#27）：雙方同時送出時第二個請求會等第一個寫完，
        # 讀到的是最新旗標，不會把對方剛寫的 True 蓋回 False
        locked = Deal._default_manager.select_for_update().get(pk=deal.pk)

        if locked.status not in (Deal.Status.MEETED, Deal.Status.DONE):
            raise ValidationError("只有「已面交」或「已完成」狀態的交易可以評價")

        # 確認評價者身份
        if rater.pk == locked.applicant_id:
            flag = "applicant_rated"
            ratee = locked.responder
        elif rater.pk == locked.responder_id:
            flag = "responder_rated"
            ratee = locked.applicant
        else:
            raise ValidationError("只有交易雙方可以評價")

        if getattr(locked, flag):
            raise ValidationError("您已經評價過此交易")

        # 不能評自己（舊資料裡可能有 applicant == responder 的自我交易）
        if ratee == rater:
            raise ValidationError("不能評價自己")

        try:
            with transaction.atomic():
                rating = Rating._default_manager.create(
                    deal=locked,
                    rater=rater,
                    ratee=ratee,
                    friendliness_score=friendliness_score,
                    punctuality_score=punctuality_score,
                    accuracy_score=accuracy_score,
                    comment=comment,
                )
        except IntegrityError:
            # 旗標與評價紀錄不一致的舊資料：unique 約束在此兜底
            raise ValidationError("您已經評價過此交易")

        # 更新被評價者的信用積分
        from accounts.services.trust_service import update_trust_score

        update_trust_score(ratee, ledger_source=TrustScoreLedger.Source.RATING)

        # 只寫自己這一方的旗標
        setattr(locked, flag, True)
        locked.save(update_fields=[flag, "updated_at"])

        # 呼叫端手上的物件同步成最新狀態
        deal.applicant_rated = locked.applicant_rated
        deal.responder_rated = locked.responder_rated
        deal.updated_at = locked.updated_at

        record_exchange_event(
            shared_book=locked.shared_book,
            event_type=ExchangeEvent.EventType.RATING_SUBMITTED,
            deal=locked,
            actor=rater,
            metadata={
                "ratee_id": ratee.id,
                "friendliness_score": friendliness_score,
                "punctuality_score": punctuality_score,
                "accuracy_score": accuracy_score,
                "applicant_rated": locked.applicant_rated,
                "responder_rated": locked.responder_rated,
            },
        )

    from deals.models import Notification

    Notification._default_manager.filter(
        recipient=rater,
        deal=deal,
        notification_type=Notification.NotificationType.DEAL_MEETED,
        is_read=False,
    ).update(is_read=True)

    # 僅標記已評價，不在此自動觸發交易完成。
    # 交易完成應由「確認歸還」按鈕觸發（閱畢即還）或手動確認。
    logger.info(
        "rating created",
        extra={
            "rating_id": rating.id,
            "deal_id": deal.id,
            "rater_id": rater.id,
            "ratee_id": ratee.id,
            "average_score": rating.average_score,
        },
    )
    return rating


def process_pending_ratings():
    """
    掃描已面交交易的待評價對象，執行提醒與自動代評。

    規則：
    - 基準時間為 deal.updated_at
    - >= 3 天：提醒未評價方（每日最多一次）
    - >= 10 天：系統代評 3 星（固定註解）
    """
    now = timezone.now()
    reminder_cutoff = now - timedelta(days=3)
    auto_rate_cutoff = now - timedelta(days=10)

    deals = Deal._default_manager.filter(status=Deal.Status.MEETED).select_related(
        "shared_book",
        "applicant",
        "responder",
    )

    from deals.models import Notification

    logger.info(
        "process_pending_ratings scanning",
        extra={"deal_count": deals.count()},
    )

    for deal in deals:
        pending_users = []
        if not deal.applicant_rated:
            pending_users.append(deal.applicant)
        if not deal.responder_rated:
            pending_users.append(deal.responder)

        if not pending_users:
            continue

        if deal.updated_at <= auto_rate_cutoff:
            # 逐筆處理（#27）：某一筆失敗（例如使用者剛好同時自己評了）
            # 只記錄下來，不中斷整批
            for user in pending_users:
                try:
                    create_rating(deal, user, 3, 3, 3, "系統代評：逾期 10 天未評")
                except ValidationError as e:
                    logger.info(
                        "auto rating skipped",
                        extra={
                            "deal_id": deal.id,
                            "user_id": user.id,
                            "reason": "; ".join(e.messages),
                        },
                    )
                except Exception:
                    logger.exception(
                        "auto rating failed",
                        extra={"deal_id": deal.id, "user_id": user.id},
                    )
            continue

        if deal.updated_at <= reminder_cutoff:
            for user in pending_users:
                already_notified_today = Notification._default_manager.filter(
                    recipient=user,
                    deal=deal,
                    notification_type=Notification.NotificationType.DEAL_MEETED,
                    title="評價提醒：仍有交易待評",
                    created_at__date=now.date(),
                ).exists()

                if not already_notified_today:
                    notify_rating_pending(deal=deal, user=user)
                    logger.debug(
                        "rating reminder sent",
                        extra={"deal_id": deal.id, "user_id": user.id},
                    )
