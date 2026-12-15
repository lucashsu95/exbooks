"""
年齡門檻（BR-11）的強制點。

OAuth 自動建帳不會收集生日，登入後只「導向」補填頁；使用者直接輸入其他網址
就能繞過。這個 middleware 讓已登入、但還沒填出生日期或未滿 18 歲的帳號，
除了補填頁和少數必要頁面以外，什麼都不能用：網頁導向補填頁（未滿 18 歲的
帳號在那裡看到說明），API 回 403。

API 用 JWT 登入的請求在 middleware 這層還看不到使用者，
另由 accounts.authentication.AgeGatedJWTAuthentication 把關。
"""

from django.http import JsonResponse
from django.shortcuts import redirect
from django.urls import Resolver404, resolve, reverse

AGE_GATE_MESSAGE = "請先填寫出生日期，確認年滿 18 歲後才能使用 Exbooks。"
UNDERAGE_MESSAGE = "未滿 18 歲無法使用 Exbooks。如果出生日期填錯，請聯絡管理員更正。"

# 沒填生日也要能用的頁面（以 url name 判斷）
EXEMPT_URL_NAMES = {
    "complete_profile",
    "api_me",
    "landing",
    "offline",
    "health_check",
    "set_language",
    "token_refresh",
}
EXEMPT_PATH_PREFIXES = ("/static/", "/media/", "/admin/", "/captcha/", "/robots.txt")


def age_gate_reason(user):
    """
    已登入帳號被年齡門檻擋下的原因；沒被擋回傳 None。

    - "birth_date_required"：profile 沒有出生日期（沒有 profile 也算）
    - "underage"：有出生日期但未滿 18 歲（例如舊版 API 寫入的生日）

    只看「有沒有填」不夠：舊資料裡未滿 18 歲的生日會被永久放行。
    """
    if not getattr(user, "is_authenticated", False):
        return None
    profile = getattr(user, "profile", None)
    if profile is None or not profile.birth_date:
        return "birth_date_required"
    if not profile.is_adult:
        return "underage"
    return None


def age_gate_message(reason) -> str:
    return UNDERAGE_MESSAGE if reason == "underage" else AGE_GATE_MESSAGE


def is_exempt_path(path: str) -> bool:
    if path.startswith(EXEMPT_PATH_PREFIXES):
        return True
    try:
        match = resolve(path)
    except Resolver404:
        return True  # 交給 404 處理
    if match.url_name in EXEMPT_URL_NAMES:
        return True
    # allauth 的登入、登出、信箱驗證、密碼重設等頁面
    module = getattr(match.func, "__module__", "") or ""
    view_class = getattr(match.func, "view_class", None)
    if view_class is not None:
        module = view_class.__module__
    return module.startswith("allauth.")


def is_api_path(path: str) -> bool:
    """API 路由分散在各 app 底下（/api/、/deals/api/、/books/api/ …）。"""
    return path.startswith("/api/") or "/api/" in path


class AgeGateMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        reason = age_gate_reason(request.user)
        if reason and not is_exempt_path(request.path_info):
            if is_api_path(request.path_info):
                return JsonResponse(
                    {"detail": age_gate_message(reason), "code": reason},
                    status=403,
                )
            return redirect(reverse("accounts:complete_profile"))
        return self.get_response(request)
