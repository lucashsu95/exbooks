"""
交易相關 URL 路由。

包含：
- DRF API 路由 (under /api/)
- 傳統 View 路由 (HTMX 前端頁面)
"""

from django.urls import path, include
from rest_framework.routers import DefaultRouter
from . import views
from .api_views import (
    DealViewSet,
    LoanExtensionViewSet,
    DealMessageViewSet,
    NotificationViewSet,
)

router = DefaultRouter()
router.register(r"deals", DealViewSet, basename="deal")
router.register(r"extensions", LoanExtensionViewSet, basename="extension")
router.register(r"messages", DealMessageViewSet, basename="message")
router.register(r"notifications", NotificationViewSet, basename="notification")

app_name = "deals"

urlpatterns = [
    # ---- DRF API routes ----
    path("api/", include(router.urls)),
    # ---- Web views (HTMX frontend) ----
    path("", views.deal_list, name="list"),
    path("create/<uuid:book_id>/<str:deal_type>/", views.deal_create, name="create"),
    path("<uuid:pk>/", views.deal_detail, name="detail"),
    path("<uuid:pk>/accept/", views.deal_accept, name="accept"),
    path("<uuid:pk>/reject/", views.deal_reject, name="reject"),
    path("<uuid:pk>/cancel/", views.deal_cancel, name="cancel"),
    path(
        "<uuid:pk>/cancel-before-meeting/",
        views.deal_cancel_before_meeting,
        name="cancel_before_meeting",
    ),
    path("<uuid:pk>/complete/", views.deal_complete_meeting, name="complete"),
    path("<uuid:pk>/message/", views.deal_message_send, name="message_send"),
    path("<uuid:pk>/rate/", views.rating_create, name="rating_create"),
    # Web Push
    path(
        "push/vapid-public-key/",
        views.push_vapid_public_key,
        name="push_vapid_public_key",
    ),
    path("push/subscribe/", views.push_subscribe, name="push_subscribe"),
    path("push/unsubscribe/", views.push_unsubscribe, name="push_unsubscribe"),
    # 延長借閱
    path(
        "<uuid:deal_pk>/extension/request/",
        views.extension_request,
        name="extension_request",
    ),
    path(
        "extension/<uuid:extension_pk>/approve/",
        views.extension_approve,
        name="extension_approve",
    ),
    path(
        "extension/<uuid:extension_pk>/reject/",
        views.extension_reject,
        name="extension_reject",
    ),
    path(
        "extension/<uuid:extension_pk>/cancel/",
        views.extension_cancel,
        name="extension_cancel",
    ),
    # 通知
    path("notifications/", views.notification_list, name="notification_list"),
    path("notifications/count/", views.notification_count, name="notification_count"),
    path(
        "notifications/<uuid:pk>/read/",
        views.notification_mark_read,
        name="notification_mark_read",
    ),
    path(
        "notifications/read-all/",
        views.notification_mark_all_read,
        name="notification_mark_all_read",
    ),
    # 書籍歸還確認
    path("<uuid:pk>/confirm-return/", views.deal_confirm_return, name="confirm_return"),
    # 例外處理
    path(
        "exception/create/<uuid:book_id>/",
        views.exception_create,
        name="exception_create",
    ),
    path(
        "exception/<uuid:pk>/resolve/",
        views.exception_resolve,
        name="exception_resolve",
    ),
    # 書況照片上傳
    path("<uuid:pk>/photos/upload/", views.deal_upload_photos, name="upload_photos"),
]
