from django.urls import path
from . import views
from .api_views import UserProfileDetailView
from .views import download_user_data, get_export_status

app_name = "accounts"

urlpatterns = [
    # DRF API routes
    path("api/me/", UserProfileDetailView.as_view(), name="api_me"),
    # Web views (HTMX frontend)
    path("profile/", views.profile, name="profile"),
    path("profile/edit/", views.profile_edit, name="profile_edit"),
    path("profile/<int:user_id>/", views.public_profile, name="public_profile"),
    path("profile/<int:user_id>/ratings/", views.user_ratings, name="user_ratings"),
    # 補填 birth_date 流程
    path("complete-profile/", views.complete_profile, name="complete_profile"),
    path("suspended/", views.suspended, name="suspended"),
    # 申訴相關路由
    path("appeals/", views.appeal_list, name="appeal_list"),
    path("appeals/new/", views.appeal_create, name="appeal_create"),
    path("appeals/<uuid:appeal_id>/", views.appeal_detail, name="appeal_detail"),
    path(
        "appeals/<uuid:appeal_id>/evidence/",
        views.appeal_evidence,
        name="appeal_evidence",
    ),
    path(
        "appeals/<uuid:appeal_id>/cancel/",
        views.appeal_cancel,
        name="appeal_cancel",
    ),
    # 資料匯出路由
    path("export/", views.export_user_data, name="export_user_data"),
    path(
        "export/download/<str:format>/",
        download_user_data,
        name="download_user_data",
    ),
    path("export/status/", get_export_status, name="export_status"),
]
