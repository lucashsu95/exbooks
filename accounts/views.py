import json
import logging
from urllib.parse import quote

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.db.models import Q
from django.http import (
    FileResponse,
    Http404,
    HttpResponse,
    HttpResponseForbidden,
    JsonResponse,
)
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from accounts.models import Appeal
from accounts.services import appeal_service, export_service
from books.models import SharedBook
from deals.models import Deal, Rating
from core.middleware.age_gate import UNDERAGE_MESSAGE
from .forms import AppealForm, CompleteProfileForm, ProfileForm
from .models import UserProfile
from .services import user_stats_service

logger = logging.getLogger(__name__)


@login_required
def suspended(request):
    """停權說明頁（#16）。停權中的帳號開其他頁面都會被導到這裡。"""
    from accounts.services.suspension_check import is_suspended

    if not is_suspended(request.user):
        return redirect("books:list")
    profile = request.user.profile
    pending_appeal = (
        Appeal.objects.filter(
            user=request.user,
            appeal_type=Appeal.AppealType.ACCOUNT_SUSPENSION,
            status__in=[Appeal.Status.SUBMITTED, Appeal.Status.UNDER_REVIEW],
        )
        .order_by("-created_at")
        .first()
    )
    return render(
        request,
        "accounts/suspended.html",
        {
            "suspension_reason": profile.suspension_reason,
            "suspension_end_date": profile.suspension_end_date,
            "pending_appeal": pending_appeal,
        },
    )


@login_required
def profile(request):
    """查看個人資料。"""
    logger.info("profile", extra={"user_id": request.user.pk})
    profile_obj = request.user.profile

    # 統計資料
    activity_stats = user_stats_service.get_user_activity_stats(request.user)
    completed_deals = user_stats_service.get_completed_deals_count(request.user)
    rating_stats = user_stats_service.get_rating_stats(request.user)
    overdue_count = user_stats_service.get_overdue_count(request.user)
    violation_count = user_stats_service.get_violation_count(request.user)

    # 信用等級借閱限制
    from accounts.services.trust_service import (
        get_borrowing_limits,
        get_upgrade_progress,
    )

    borrowing_limits = get_borrowing_limits(
        profile_obj.trust_level if profile_obj else 0
    )

    # 升級進度
    upgrade_progress = get_upgrade_progress(request.user)

    context = {
        "activity_stats": activity_stats,
        "completed_deals": completed_deals,
        "rating_stats": rating_stats,
        "overdue_count": overdue_count,
        "violation_count": violation_count,
        "borrowing_limits": borrowing_limits,
        "upgrade_progress": upgrade_progress,
    }
    return render(request, "accounts/profile.html", context)


@login_required
def profile_edit(request):
    """編輯個人資料。"""
    profile, created = UserProfile.objects.get_or_create(user=request.user)
    logger.info("profile_edit", extra={"user_id": request.user.pk, "profile_created": created})

    if request.method == "POST":
        form = ProfileForm(request.POST, request.FILES, instance=profile)
        if form.is_valid():
            form.save()
            messages.success(request, "個人資料已更新。")
            logger.info("profile_edit saved", extra={"user_id": request.user.pk})
            return redirect("accounts:profile")
    else:
        form = ProfileForm(instance=profile)

    return render(request, "accounts/profile_edit.html", {"form": form})


@login_required
def public_profile(request, user_id):
    """查看他人公開資料。"""
    user = get_object_or_404(User, pk=user_id)
    logger.info("public_profile", extra={"request_user_id": request.user.pk, "viewed_user_id": user_id})
    tab = request.GET.get("tab", "books")

    # 嘗試取得 profile，若無則使用預設值
    try:
        profile = user.profile
    except UserProfile.DoesNotExist:
        profile = None

    # 上架書籍
    books_contributed = (
        SharedBook.objects.filter(owner=user)
        .select_related("official_book", "keeper__profile")
        .order_by("-updated_at")[:20]
    )

    # 借閱紀錄
    deals_history = (
        Deal.objects.filter(
            Q(applicant=user) | Q(responder=user),
            status__in=[Deal.Status.DONE, Deal.Status.CANCELLED],
        )
        .select_related("shared_book__official_book", "applicant", "responder")
        .order_by("-updated_at")[:20]
    )

    # 評價歷史
    ratings_received = (
        Rating.objects.filter(ratee=user)
        .select_related("rater__profile", "deal__shared_book__official_book")
        .order_by("-created_at")[:10]
    )

    # 統計資料
    activity_stats = user_stats_service.get_user_activity_stats(user)
    rating_summary = user_stats_service.get_user_rating_summary(user)
    overdue_count = user_stats_service.get_overdue_count(user)
    violation_count = user_stats_service.get_violation_count(user)

    context = {
        "viewed_user": user,
        "profile": profile,
        "current_tab": tab,
        "books_contributed": books_contributed,
        "deals_history": deals_history,
        "ratings_received": ratings_received,
        "activity_stats": activity_stats,
        "rating_summary": rating_summary,
        "overdue_count": overdue_count,
        "violation_count": violation_count,
    }

    if request.headers.get("HX-Request") and not request.headers.get("HX-Boosted"):
        return render(request, "accounts/partials/public_profile_tabs.html", context)

    return render(request, "accounts/public_profile.html", context)


@login_required
def user_ratings(request, user_id):
    """用戶評價詳情頁。"""
    user = get_object_or_404(User, pk=user_id)
    logger.info("user_ratings", extra={"request_user_id": request.user.pk, "viewed_user_id": user_id})

    # 評價摘要
    rating_summary = user_stats_service.get_user_rating_summary(user)

    # 評價歷史（分頁）
    page_number = request.GET.get("page", 1)
    ratings_page = user_stats_service.get_user_rating_history(user, page=page_number)

    # 嘗試取得 profile
    try:
        profile = user.profile
    except UserProfile.DoesNotExist:
        profile = None

    context = {
        "viewed_user": user,
        "profile": profile,
        "rating_summary": rating_summary,
        "page_obj": ratings_page,
    }
    return render(request, "accounts/user_ratings.html", context)


@login_required
def complete_profile(request):
    """
    補填個人資料頁面。

    用於：
    1. 現有用戶補填 birth_date（BR-11 年齡驗證）
    2. OAuth 登入後收集額外資訊
    """
    logger.info("complete_profile", extra={"user_id": request.user.pk})

    # 檢查是否已有完整的 profile
    try:
        profile = request.user.profile
        if profile.birth_date:
            if not profile.is_adult:
                # 舊資料裡未滿 18 歲的生日：年齡門檻會把他導到這裡，
                # 不能再導回書籍列表（會無限導向），也不能讓他改生日（BR-11）
                return render(
                    request,
                    "accounts/underage.html",
                    {"message": UNDERAGE_MESSAGE},
                    status=403,
                )
            messages.info(request, "您的個人資料已完整。")
            return redirect("books:list")
    except UserProfile.DoesNotExist:
        profile = UserProfile.objects.create(user=request.user)

    if request.method == "POST":
        form = CompleteProfileForm(request.POST, instance=profile)
        if form.is_valid():
            form.save()
            messages.success(request, "個人資料已更新，歡迎使用 Exbooks！")
            logger.info("complete_profile saved", extra={"user_id": request.user.pk})
            return redirect("books:list")
    else:
        form = CompleteProfileForm(instance=profile)

    return render(request, "accounts/complete_profile.html", {"form": form})


# ==================== 申訴相關 Views ====================


@login_required
def appeal_list(request):
    """申訴列表"""
    status_filter = request.GET.get("status")
    logger.info("appeal_list", extra={"user_id": request.user.pk, "status_filter": status_filter})
    appeals = appeal_service.get_user_appeals(request.user, status=status_filter)
    return render(request, "accounts/appeal_list.html", {"appeals": appeals})


@login_required
def appeal_create(request):
    """建立申訴"""
    if request.method == "POST":
        form = AppealForm(request.POST, request.FILES)
        if form.is_valid():
            try:
                appeal = appeal_service.create_appeal(
                    user=request.user,
                    appeal_type=form.cleaned_data["appeal_type"],
                    title=form.cleaned_data["title"],
                    description=form.cleaned_data["description"],
                    evidence=form.cleaned_data.get("evidence"),
                )
                messages.success(request, "申訴已送出")
                logger.info("appeal_create", extra={"user_id": request.user.pk, "appeal_id": str(appeal.id), "appeal_type": form.cleaned_data["appeal_type"]})
                return redirect("accounts:appeal_detail", appeal_id=appeal.id)
            except Exception as e:
                logger.exception("appeal_create failed", extra={"user_id": request.user.pk})
                messages.error(request, str(e))
    else:
        initial = {}
        if request.GET.get("type") in Appeal.AppealType.values:
            initial["appeal_type"] = request.GET["type"]
        form = AppealForm(initial=initial)
    return render(request, "accounts/appeal_form.html", {"form": form})


@login_required
def appeal_detail(request, appeal_id):
    """申訴詳情"""
    appeal = get_object_or_404(Appeal, id=appeal_id)
    logger.info("appeal_detail", extra={"user_id": request.user.pk, "appeal_id": str(appeal_id)})
    if appeal.user != request.user:
        logger.warning("appeal_detail forbidden", extra={"user_id": request.user.pk, "appeal_id": str(appeal_id), "owner_id": appeal.user.pk})
        return HttpResponseForbidden("您無權查看此申訴")
    return render(request, "accounts/appeal_detail.html", {"appeal": appeal})


@login_required
def appeal_evidence(request, appeal_id):
    """
    申訴證據檔下載（需權限）。
    - 只有申訴人本人，或有申訴檢視權限的管理者（accounts.view_appeal）可以看。
    - 證據檔不走公開的 /media/（nginx 已擋 appeals/），權限通過後用
      X-Accel-Redirect 交給 nginx 的 /internal-media/ 內部轉發；DEBUG 時直接由 Django 回傳。
    """
    appeal = get_object_or_404(Appeal, id=appeal_id)
    if appeal.user_id != request.user.pk and not request.user.has_perm(
        "accounts.view_appeal"
    ):
        logger.warning(
            "appeal_evidence forbidden",
            extra={"user_id": request.user.pk, "appeal_id": str(appeal_id)},
        )
        return HttpResponseForbidden("您無權查看此申訴")
    if not appeal.evidence:
        raise Http404

    if settings.DEBUG:
        try:
            return FileResponse(appeal.evidence.open("rb"))
        except Exception:
            logger.exception(
                "appeal_evidence file not found", extra={"appeal_id": str(appeal_id)}
            )
            raise Http404

    response = HttpResponse()
    # 舊資料可能是中文原始檔名，header 只能放 ASCII，先做 URL 編碼（nginx 會解回來）
    response["X-Accel-Redirect"] = f"/internal-media/{quote(appeal.evidence.name)}"
    return response


@login_required
def appeal_cancel(request, appeal_id):
    """取消申訴"""
    if request.method == "POST":
        try:
            appeal_service.cancel_appeal(appeal_id, request.user)
            logger.info("appeal_cancel", extra={"user_id": request.user.pk, "appeal_id": str(appeal_id)})
            messages.success(request, "申訴已取消")
        except Exception as e:
            logger.exception("appeal_cancel failed", extra={"user_id": request.user.pk, "appeal_id": str(appeal_id)})
            messages.error(request, str(e))
        return redirect("accounts:appeal_list")


# ==================== 資料匯出 View ====================


@login_required
def export_user_data(request):
    """匯出用戶個人資料 JSON"""
    if request.method != "POST":
        messages.error(request, "請使用 POST 請求")
        return redirect("accounts:profile")

    try:
        data = export_service.export_user_data(request.user)
        filename = f"exbook_data_{request.user.id}_{data['exported_at'][:10]}.json"
        logger.info("export_user_data", extra={"user_id": request.user.pk, "format": "json"})
        response = HttpResponse(
            json.dumps(data, ensure_ascii=False, indent=2),
            content_type="application/json",
        )
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        messages.success(request, "資料匯出成功")
        return response

    except export_service.ExportLimitExceededError as e:
        logger.warning("export_user_data limit exceeded", extra={"user_id": request.user.pk})
        messages.error(request, str(e))
        return redirect("accounts:profile")


@login_required
def download_user_data(request, format="json"):
    """匯出用戶個人資料（支援 JSON 和 CSV 格式）

    Args:
        format: 匯出格式，'json' 或 'csv'
    """
    if format not in ("json", "csv"):
        messages.error(request, "無效的匯出格式")
        return redirect("accounts:profile")

    if request.method != "POST":
        messages.error(request, "請使用 POST 請求")
        return redirect("accounts:profile")

    try:
        data = export_service.export_user_data(request.user, format=format)
        logger.info("download_user_data", extra={"user_id": request.user.pk, "format": format})

        if format == "json":
            filename = f"exbook_data_{request.user.id}_{data['exported_at'][:10]}.json"
            response = HttpResponse(
                json.dumps(data, ensure_ascii=False, indent=2),
                content_type="application/json",
            )
        else:
            filename = f"exbook_data_{request.user.id}_{timezone.now().strftime('%Y-%m-%d')}.csv"
            response = HttpResponse(data, content_type="text/csv; charset=utf-8-sig")

        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        messages.success(request, f"{format.upper()} 資料匯出成功")
        return response

    except export_service.ExportLimitExceededError as e:
        logger.warning("download_user_data limit exceeded", extra={"user_id": request.user.pk, "format": format})
        messages.error(request, str(e))
        return redirect("accounts:profile")
    except ValueError as e:
        logger.warning("download_user_data value error", extra={"user_id": request.user.pk, "format": format})
        messages.error(request, str(e))
        return redirect("accounts:profile")


@login_required
def get_export_status(request):
    """取得今日剩餘匯出次數"""
    remaining = export_service.get_remaining_exports(request.user)
    logger.debug("get_export_status", extra={"user_id": request.user.pk, "remaining": remaining})
    return JsonResponse(
        {"remaining": remaining, "limit": export_service.EXPORT_LIMIT_PER_DAY}
    )
