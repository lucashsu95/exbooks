import logging

from celery import shared_task

logger = logging.getLogger(__name__)


@shared_task(name="accounts.recalculate_trust_scores")
def recalculate_trust_scores():
    from accounts.services.trust_service import recalculate_all_trust_scores

    logger.info("Task started", extra={"task": "accounts.recalculate_trust_scores"})
    try:
        recalculate_all_trust_scores()
        logger.info("Task completed", extra={"task": "accounts.recalculate_trust_scores"})
    except Exception:
        logger.exception("Task failed", extra={"task": "accounts.recalculate_trust_scores"})
        raise


@shared_task(name="accounts.lift_expired_suspensions")
def lift_expired_suspensions():
    """每天把期滿的暫時停權標成失效，並更新使用者的停權狀態（#16）。

    就算這個任務沒跑，期滿的人也不會被擋（判斷時會看結束時間），
    這裡只是讓處分紀錄和停權欄位跟實際狀態一致。
    """
    from accounts.services.violation_service import ViolationService

    logger.info("Task started", extra={"task": "accounts.lift_expired_suspensions"})
    try:
        count = ViolationService.check_and_lift_expired_suspensions()
        logger.info(
            "Task completed",
            extra={"task": "accounts.lift_expired_suspensions", "count": count},
        )
        return count
    except Exception:
        logger.exception("Task failed", extra={"task": "accounts.lift_expired_suspensions"})
        raise
