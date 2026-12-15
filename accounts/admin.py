from django import forms
from django.contrib import admin, messages
from django.contrib.auth.models import Group
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html

from .services import appeal_service
from .models import Appeal, TrustLevelConfig, TrustScoreLedger, UserProfile, Violation


@admin.register(TrustLevelConfig)
class TrustLevelConfigAdmin(admin.ModelAdmin):
    list_display = ("level", "display_name", "min_score", "max_books", "max_days")
    ordering = ("level",)


@admin.register(TrustScoreLedger)
class TrustScoreLedgerAdmin(admin.ModelAdmin):
    list_display = (
        "created_at",
        "user",
        "trust_score",
        "trust_level",
        "source",
        "formula_version",
    )
    list_filter = ("source", "formula_version")
    search_fields = ("user__username", "user__email")
    list_select_related = ("user",)
    ordering = ("-created_at",)
    readonly_fields = (
        "id",
        "created_at",
        "user",
        "trust_score",
        "trust_level",
        "formula_version",
        "source",
        "payload",
    )

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


# 自定義 GroupAdmin 以控制用戶關聯的唯讀性
admin.site.unregister(Group)


@admin.register(Group)
class CustomGroupAdmin(admin.ModelAdmin):
    filter_horizontal = ("permissions",)
    list_display = ("name",)
    search_fields = ("name",)

    def get_readonly_fields(self, request, obj=None):
        if obj and obj.name.startswith("trust_lv"):
            return ("name", "permissions")
        return super().get_readonly_fields(request, obj)

    def has_change_permission(self, request, obj=None):
        # 需求：正向 Group (trust_lv*) 為唯讀
        if obj and obj.name.startswith("trust_lv"):
            return False
        # 負向 Group：restricted（限制借閱）可手動操作；banned 已不再使用，停權改用違規處分（#16）
        return super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        if obj and obj.name.startswith("trust_lv"):
            return False
        return super().has_delete_permission(request, obj)


class TrustLevelFilter(admin.SimpleListFilter):
    title = "信用等級"
    parameter_name = "trust_level_computed"

    def lookups(self, request, model_admin):
        return (
            ("0", "Lv.0 新手（積分 0-3）"),
            ("1", "Lv.1 一般（積分 4-8）"),
            ("2", "Lv.2 可信（積分 9-15）"),
            ("3", "Lv.3 優良（積分 16+）"),
        )

    def queryset(self, request, queryset):
        v = self.value()
        if v == "0":
            return queryset.filter(trust_score__lt=4)
        if v == "1":
            return queryset.filter(trust_score__gte=4, trust_score__lt=9)
        if v == "2":
            return queryset.filter(trust_score__gte=9, trust_score__lt=16)
        if v == "3":
            return queryset.filter(trust_score__gte=16)
        return queryset


@admin.register(UserProfile)
class UserProfileAdmin(admin.ModelAdmin):
    list_display = (
        "nickname",
        "user",
        "avatar_preview",
        "get_trust_level_display",
        "suspension_status",
        "default_transferability",
        "created_at",
    )
    list_select_related = ("user",)
    search_fields = ("nickname", "user__username", "user__email")
    list_filter = ("default_transferability", "is_suspended", TrustLevelFilter)
    autocomplete_fields = ("user",)
    readonly_fields = (
        "avatar_preview",
        "created_at",
        "updated_at",
        "trust_level",
        "suspension_status_display",
    )
    list_per_page = 20

    fieldsets = (
        # 出生日期使用者填過就不能改（BR-11），填錯由管理員在這裡更正
        ("關聯帳號", {"fields": ("user", "nickname", "birth_date")}),
        (
            "偏好設定",
            {
                "fields": (
                    "default_transferability",
                    "default_location",
                    "available_schedule",
                )
            },
        ),
        ("頭像", {"fields": ("avatar", "avatar_preview")}),
        (
            "信用與統計",
            {
                "fields": (
                    "trust_score",
                    "trust_level",
                    "successful_returns",
                    "overdue_count",
                )
            },
        ),
        (
            "停權狀態",
            {
                "fields": (
                    "is_suspended",
                    "suspension_end_date",
                    "suspension_reason",
                    "suspension_status_display",
                )
            },
        ),
        ("系統資訊", {"fields": ("created_at", "updated_at"), "classes": ["collapse"]}),
    )

    @admin.display(description="頭像預覽")
    def avatar_preview(self, obj):
        if obj.avatar:
            return format_html(
                '<img src="{}" style="max-height: 50px;"/>', obj.avatar.url
            )
        return "-"

    @admin.display(description="停權狀態")
    def suspension_status(self, obj):
        if obj.is_currently_suspended:
            if obj.suspension_end_date:
                days_left = (obj.suspension_end_date - timezone.now()).days
                return format_html(
                    '<span style="color: orange; font-weight: bold;">暫停中（剩餘 {} 天）</span>',
                    days_left,
                )
            return format_html(
                '<span style="color: red; font-weight: bold;">永久停權</span>'
            )
        return format_html('<span style="color: green;">正常</span>')

    @admin.display(description="停權狀態詳情")
    def suspension_status_display(self, obj):
        return self.suspension_status(obj)

    @admin.display(description="信用等級", ordering="trust_score")
    def get_trust_level_display(self, obj):
        return f"Lv.{obj.trust_level}"

    # 停權只能透過違規處分開立或解除（#16）。profile 上的停權欄位是由處分算出來的，
    # 直接改會和處分紀錄對不起來，所以設成唯讀。
    actions = ["suspend_temporary", "suspend_permanent", "lift_suspension"]

    def get_readonly_fields(self, request, obj=None):
        return tuple(super().get_readonly_fields(request, obj)) + (
            "is_suspended",
            "suspension_end_date",
            "suspension_reason",
        )

    def _issue_suspension(self, request, queryset, action_type, days, description):
        from accounts.services.violation_service import ViolationService

        count = 0
        for profile in queryset.select_related("user"):
            ViolationService.create_violation(
                user=profile.user,
                action_type=action_type,
                severity=Violation.Severity.SEVERE
                if action_type == Violation.ActionType.PERMANENT_SUSPENSION
                else Violation.Severity.MODERATE,
                violation_type=Violation.ViolationType.OTHER,
                description=description,
                created_by=request.user,
                suspension_days=days,
            )
            count += 1
        return count

    @admin.action(description="暫時停權（7天）")
    def suspend_temporary(self, request, queryset):
        count = self._issue_suspension(
            request,
            queryset,
            Violation.ActionType.TEMPORARY_SUSPENSION,
            7,
            "管理員執行暫時停權（7天）",
        )
        self.message_user(request, f"已對 {count} 位用戶執行暫時停權", messages.SUCCESS)

    @admin.action(description="永久停權")
    def suspend_permanent(self, request, queryset):
        count = self._issue_suspension(
            request,
            queryset,
            Violation.ActionType.PERMANENT_SUSPENSION,
            None,
            "管理員執行永久停權",
        )
        self.message_user(request, f"已對 {count} 位用戶執行永久停權", messages.WARNING)

    @admin.action(description="解除停權（解除所有生效中的停權處分）")
    def lift_suspension(self, request, queryset):
        from accounts.services.violation_service import ViolationService

        count = 0
        for profile in queryset.select_related("user"):
            if ViolationService.lift_all_suspensions(profile.user, request.user):
                count += 1
        self.message_user(request, f"已解除 {count} 位用戶的停權狀態", messages.SUCCESS)


class ViolationAdminForm(forms.ModelForm):
    # 由 ViolationAdmin.get_form 帶入目前登入的管理員
    current_user = None

    class Meta:
        model = Violation
        fields = "__all__"

    def clean(self):
        cleaned = super().clean()
        if self.instance._state.adding:
            target = cleaned.get("user")
            if (
                self.current_user is not None
                and target is not None
                and target.pk == self.current_user.pk
            ):
                self.add_error("user", "不能對自己開立處分")
            from accounts.services.violation_service import (
                TEMPORARY_SUSPENSION_DAYS_RANGE,
            )

            low, high = TEMPORARY_SUSPENSION_DAYS_RANGE
            days = cleaned.get("suspension_days")
            if cleaned.get("action_type") == Violation.ActionType.TEMPORARY_SUSPENSION:
                if days is None or not low <= days <= high:
                    self.add_error(
                        "suspension_days", f"暫時停權天數需為 {low}～{high} 天"
                    )
        return cleaned


@admin.register(Violation)
class ViolationAdmin(admin.ModelAdmin):
    form = ViolationAdminForm
    list_display = [
        "id",
        "user",
        "action_type_colored",
        "severity",
        "violation_type",
        "is_active",
        "created_at",
        "created_by",
    ]
    list_filter = [
        "action_type",
        "severity",
        "violation_type",
        "is_active",
        "created_at",
    ]
    search_fields = ["id", "user__email", "user__username", "description"]
    list_select_related = ["user", "created_by", "lifted_by"]
    readonly_fields = ["id", "created_at", "updated_at", "lifted_at", "lifted_by"]
    autocomplete_fields = ["user", "created_by", "related_appeal"]
    ordering = ["-created_at"]

    fieldsets = (
        (
            "基本資訊",
            {"fields": ("id", "user", "action_type", "severity", "violation_type")},
        ),
        ("處分內容", {"fields": ("description", "suspension_days", "is_active")}),
        ("相關申訴", {"fields": ("related_appeal",)}),
        (
            "處分者資訊",
            {"fields": ("created_by", "created_at")},
        ),
        (
            "解除資訊",
            {"fields": ("lifted_at", "lifted_by"), "classes": ["collapse"]},
        ),
        ("系統", {"fields": ("updated_at",), "classes": ["collapse"]}),
    )

    def get_form(self, request, obj=None, change=False, **kwargs):
        form = super().get_form(request, obj, change=change, **kwargs)
        form.current_user = request.user
        return form

    @admin.display(description="處分類型")
    def action_type_colored(self, obj):
        colors = {
            Violation.ActionType.WARNING: "green",
            Violation.ActionType.TEMPORARY_SUSPENSION: "orange",
            Violation.ActionType.PERMANENT_SUSPENSION: "red",
        }
        color = colors.get(obj.action_type, "black")
        return format_html(
            '<span style="color: {}; font-weight: bold;">{}</span>',
            color,
            obj.get_action_type_display(),
        )

    # 開立與解除都經過 ViolationService，profile 的停權狀態才會跟著更新（#16）
    actions = ["lift_violation"]

    def get_readonly_fields(self, request, obj=None):
        fields = list(super().get_readonly_fields(request, obj))
        if obj is not None:
            # 已開立的處分不能直接改內容或生效狀態；要解除請用「提前解除處分」
            fields += [
                "user",
                "action_type",
                "severity",
                "violation_type",
                "suspension_days",
                "is_active",
                "created_by",
                "related_appeal",
            ]
        else:
            fields += ["is_active", "created_by"]
        return fields

    def save_model(self, request, obj, form, change):
        if change:
            super().save_model(request, obj, form, change)
            return
        from accounts.services.violation_service import ViolationService

        created = ViolationService.create_violation(
            user=obj.user,
            action_type=obj.action_type,
            severity=obj.severity,
            violation_type=obj.violation_type,
            description=obj.description,
            created_by=request.user,
            suspension_days=obj.suspension_days,
            related_appeal=obj.related_appeal,
        )
        # 讓 admin 後續的導向與訊息指向剛建立的那筆
        obj.pk = created.pk
        obj._state.adding = False

    @admin.action(description="提前解除處分")
    def lift_violation(self, request, queryset):
        from accounts.services.violation_service import ViolationService

        count = 0
        targets = queryset.filter(is_active=True).select_related("user")
        own = targets.filter(user=request.user).count()
        for violation in targets.exclude(user=request.user):
            ViolationService.lift_violation(violation, request.user)
            count += 1
        self.message_user(request, f"已解除 {count} 筆處分", messages.SUCCESS)
        if own:
            self.message_user(
                request, f"有 {own} 筆是你自己的處分，不能自己解除", messages.WARNING
            )


@admin.register(Appeal)
class AppealAdmin(admin.ModelAdmin):
    list_display = [
        "id",
        "user",
        "appeal_type",
        "title",
        "status",
        "created_at",
        "resolved_by",
    ]
    list_filter = ["status", "appeal_type", "created_at"]
    search_fields = ["id", "user__email", "title", "description"]
    list_select_related = ["user", "resolved_by"]
    readonly_fields = ["id", "created_at", "updated_at", "resolved_at", "evidence_link"]
    ordering = ["-created_at"]

    fieldsets = (
        ("基本資訊", {"fields": ("id", "user", "appeal_type", "status")}),
        ("內容", {"fields": ("title", "description", "evidence_link")}),
        ("審核", {"fields": ("resolution_notes", "resolved_by", "resolved_at")}),
        ("系統", {"fields": ("created_at", "updated_at"), "classes": ["collapse"]}),
    )

    actions = ["mark_under_review", "mark_approved", "mark_rejected"]

    @admin.display(description="證據文件")
    def evidence_link(self, obj):
        # 證據檔不走公開 /media/，改連到有權限檢查的下載路徑
        if not obj.evidence:
            return "-"
        return format_html(
            '<a href="{}" target="_blank" rel="noopener">查看文件</a>',
            reverse("accounts:appeal_evidence", args=[obj.pk]),
        )

    # 狀態只能透過 appeal_service 轉換：核准帳號停權申訴時會一併解除處分（#16）
    def get_readonly_fields(self, request, obj=None):
        return tuple(super().get_readonly_fields(request, obj)) + (
            "status",
            "resolved_by",
        )

    @admin.action(description="標記為審核中")
    def mark_under_review(self, request, queryset):
        count = 0
        for appeal in queryset.filter(status=Appeal.Status.SUBMITTED):
            appeal_service.submit_for_review(appeal.pk)
            count += 1
        self.message_user(request, f"{count} 件申訴已標記為審核中")

    def _review(self, request, queryset, decision):
        count = 0
        pending = queryset.filter(status=Appeal.Status.UNDER_REVIEW)
        own = pending.filter(user=request.user).count()
        for appeal in pending.exclude(user=request.user):
            appeal_service.review_appeal(appeal.pk, request.user, decision)
            count += 1
        if own:
            self.message_user(
                request, f"有 {own} 件是你自己的申訴，不能自己審核", messages.WARNING
            )
        return count

    @admin.action(description="審核通過（帳號停權申訴會一併解除停權）")
    def mark_approved(self, request, queryset):
        count = self._review(request, queryset, "approve")
        self.message_user(request, f"{count} 件申訴已審核通過")

    @admin.action(description="審核駁回")
    def mark_rejected(self, request, queryset):
        count = self._review(request, queryset, "reject")
        self.message_user(request, f"{count} 件申訴已審核駁回")
