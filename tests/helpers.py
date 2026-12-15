"""測試共用的流程輔助函式（走真實 service，不手動改狀態）。"""

from deals.models import Deal
from deals.services.deal_service import complete_meeting


def meet(deal):
    """
    面交：申請者與回應者各確認一次（雙方都確認才算面交完成），
    回傳重讀後的交易。
    """
    complete_meeting(Deal.objects.get(pk=deal.pk), deal.applicant)
    return complete_meeting(Deal.objects.get(pk=deal.pk), deal.responder)
