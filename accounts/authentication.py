"""
API 的 JWT 驗證，加上年齡門檻（BR-11）和停權檢查（#16）。

JWT 在 DRF 這層才驗證，core.middleware 裡的兩個門檻看不到這類請求的使用者，
所以在驗證成功後補兩道：
- 沒填出生日期的帳號，除了 /api/me/（用來補填）以外，其他 API 一律 403
- 停權中的帳號，只能用通知、歸還相關的交易 API，其他一律 403

每個請求都會重新檢查，所以停權後不用等 token 過期，下一個請求就會被擋。
"""

from rest_framework import exceptions
from rest_framework_simplejwt.authentication import JWTAuthentication

from accounts.services.suspension_check import SUSPENDED_MESSAGE, is_suspended
from core.middleware.age_gate import (
    AGE_GATE_MESSAGE,
    is_exempt_path,
    user_needs_birth_date,
)
from core.middleware.suspension_gate import is_allowed_while_suspended


class AgeGatedJWTAuthentication(JWTAuthentication):
    def authenticate(self, request):
        result = super().authenticate(request)
        if result is None:
            return None
        user, token = result
        if user_needs_birth_date(user) and not is_exempt_path(request.path_info):
            raise exceptions.PermissionDenied(
                detail=AGE_GATE_MESSAGE, code="birth_date_required"
            )
        if is_suspended(user) and not is_allowed_while_suspended(request.path_info):
            raise exceptions.PermissionDenied(
                detail=SUSPENDED_MESSAGE, code="account_suspended"
            )
        return user, token
