import logging
import re
import time
import uuid

from django.utils.deprecation import MiddlewareMixin
from core.observability.trace_context import new_trace, set_request_id, get_trace_id, get_span_id

logger = logging.getLogger(__name__)

# 路徑本身就是憑證的 URL：拿到就能重設密碼或驗證信箱，不能原樣寫進 log。
# allauth：/accounts/password/reset/key/<uidb36>-<key>/、/accounts/confirm-email/<key>/
_SENSITIVE_PATH_PATTERNS = (
    re.compile(r"(/password/reset/key/)[^/?#]+"),
    re.compile(r"(/confirm-email/)[^/?#]+"),
)
REDACTED = "[REDACTED]"


def mask_sensitive_path(path: str) -> str:
    """把路徑中的密碼重設 key、信箱驗證 key 換成 [REDACTED]。"""
    for pattern in _SENSITIVE_PATH_PATTERNS:
        path = pattern.sub(rf"\1{REDACTED}", path)
    return path


class RequestLoggingMiddleware(MiddlewareMixin):
    """Logs request/response information including timing and user identity.

    Adds a unique request_id to each request for tracing log entries.
    Sensitive headers (Authorization, Cookie) are excluded from logs.
    Token segments in the path (password reset / email confirmation keys)
    are masked before logging.
    """

    SENSITIVE_HEADERS = {"cookie", "authorization", "proxy-authorization"}

    def process_request(self, request):
        request.request_id = str(uuid.uuid4())[:8]
        new_trace()
        set_request_id(request.request_id)
        request._request_start_time = time.perf_counter()

    def process_response(self, request, response):
        duration = None
        start_time = getattr(request, "_request_start_time", None)
        if start_time:
            duration = time.perf_counter() - start_time

        user_info = "anonymous"
        if hasattr(request, "user") and request.user.is_authenticated:
            user_info = f"user:{request.user.pk}"

        safe_path = mask_sensitive_path(request.path)

        log_extra = {
            "request_id": getattr(request, "request_id", "-"),
            "method": request.method,
            "path": safe_path,
            "status": response.status_code,
            "user": user_info,
            "trace_id": get_trace_id(),
            "span_id": get_span_id(),
        }
        if duration is not None:
            log_extra["duration_ms"] = round(duration * 1000, 2)

        if response.status_code >= 500:
            logger.error(
                "%s %s → %s (%s)",
                request.method,
                safe_path,
                response.status_code,
                user_info,
                extra=log_extra,
            )
        elif response.status_code >= 400:
            logger.warning(
                "%s %s → %s (%s)",
                request.method,
                safe_path,
                response.status_code,
                user_info,
                extra=log_extra,
            )
        else:
            logger.info(
                "%s %s → %s (%s)",
                request.method,
                safe_path,
                response.status_code,
                user_info,
                extra=log_extra,
            )

        return response
