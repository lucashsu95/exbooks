"""
API 的 JWT 驗證，加上年齡門檻（BR-11）。

JWT 在 DRF 這層才驗證，core.middleware.age_gate 看不到這類請求的使用者，
所以在驗證成功後補一道：沒填出生日期的帳號，除了 /api/me/（用來補填）以外，
其他 API 一律 403。
"""

from rest_framework import exceptions
from rest_framework_simplejwt.authentication import JWTAuthentication

from core.middleware.age_gate import (
    AGE_GATE_MESSAGE,
    is_exempt_path,
    user_needs_birth_date,
)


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
        return user, token
