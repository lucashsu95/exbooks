"""
停權的強制點（#16）。

停權欄位原本全站沒有地方檢查。這個 middleware 讓停權中的帳號只能用：
停權說明頁、申訴、通知、匯出自己的資料，以及完成手上書籍歸還所需的交易頁面。
其他網頁導向停權說明頁，API 回 403。

能不能發起或接受某種交易，最後由 deals.services.deal_service 再擋一次
（借閱、轉讓不行；返還、回歸、例外處理可以），這裡只管路由。
JWT 登入的 API 請求在這層看不到使用者，另由
accounts.authentication.AgeGatedJWTAuthentication 把關。
"""

from django.http import JsonResponse
from django.shortcuts import redirect
from django.urls import Resolver404, resolve, reverse

from accounts.services.suspension_check import SUSPENDED_MESSAGE, is_suspended
from core.middleware.age_gate import is_api_path

# 停權中仍可直接放行的路徑前綴。不能沿用年齡門檻的清單：那份含 /admin/，
# 停權中的管理員會進得了後台，自己解除停權
SUSPENSION_EXEMPT_PATH_PREFIXES = ("/static/", "/media/", "/captcha/", "/robots.txt")

# 停權中仍可使用的網頁與 API（以 namespace:url_name 判斷）
SUSPENSION_ALLOWED_VIEW_NAMES = {
    # 停權說明、申訴
    "accounts:suspended",
    "accounts:appeal_list",
    "accounts:appeal_create",
    "accounts:appeal_detail",
    "accounts:appeal_evidence",
    "accounts:appeal_cancel",
    # 匯出自己的資料
    "accounts:export_user_data",
    "accounts:download_user_data",
    "accounts:export_status",
    # 基本帳號頁面
    "accounts:api_me",
    "accounts:complete_profile",
    # 通知
    "deals:notification_list",
    "deals:notification_count",
    "deals:notification_mark_read",
    "deals:notification_mark_all_read",
    # 完成歸還所需的交易頁面
    "deals:list",
    "deals:detail",
    "deals:create",
    "deals:accept",
    "deals:reject",
    "deals:cancel",
    "deals:cancel_before_meeting",
    "deals:complete",
    "deals:confirm_return",
    "deals:message_send",
    "deals:upload_photos",
    "deals:exception_create",
    # 交易 API（同上）
    "deals:deal-list",
    "deals:deal-detail",
    "deals:deal-accept",
    "deals:deal-decline",
    "deals:deal-cancel",
    "deals:deal-cancel-before-meeting",
    "deals:deal-complete-meeting",
    "deals:message-list",
    "deals:message-detail",
    "deals:notification-list",
    "deals:notification-detail",
    "deals:notification-mark-as-read",
}
# 不分登入狀態都要能開的頁面
SUSPENSION_ALLOWED_URL_NAMES = {
    "landing",
    "offline",
    "health_check",
    "set_language",
    "token_refresh",
}


def is_allowed_while_suspended(path: str) -> bool:
    if path.startswith(SUSPENSION_EXEMPT_PATH_PREFIXES):
        return True
    try:
        match = resolve(path)
    except Resolver404:
        return True  # 交給 404 處理
    if match.view_name in SUSPENSION_ALLOWED_VIEW_NAMES:
        return True
    if match.url_name in SUSPENSION_ALLOWED_URL_NAMES:
        return True
    # allauth 的登入、登出等頁面
    module = getattr(match.func, "__module__", "") or ""
    view_class = getattr(match.func, "view_class", None)
    if view_class is not None:
        module = view_class.__module__
    return module.startswith("allauth.")


class SuspensionGateMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if is_suspended(request.user) and not is_allowed_while_suspended(
            request.path_info
        ):
            if is_api_path(request.path_info):
                return JsonResponse(
                    {"detail": SUSPENDED_MESSAGE, "code": "account_suspended"},
                    status=403,
                )
            return redirect(reverse("accounts:suspended"))
        return self.get_response(request)
