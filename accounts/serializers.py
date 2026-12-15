from django.contrib.auth.models import AbstractBaseUser
from rest_framework import serializers

from django.core.exceptions import ValidationError as DjangoValidationError

from accounts.models import UserProfile
from accounts.services.display_name_service import display_name_for
from accounts.validators import validate_age_18_or_older


class DisplayNameField(serializers.ReadOnlyField):
    """
    他人顯示名稱（唯讀）：source 指向 User，輸出暱稱或「會員#<pk>」，絕不輸出 email。

    用法：applicant_nickname = DisplayNameField(source="applicant")
    User 為 None 時 DRF 直接輸出 null。
    """

    def to_representation(self, value: AbstractBaseUser) -> str:
        return display_name_for(value)


class UserProfileSerializer(serializers.ModelSerializer):
    user_email = serializers.ReadOnlyField(source="user.email")
    user_username = serializers.ReadOnlyField(source="user.username")

    class Meta:
        model = UserProfile
        fields = [
            "id",
            "user_email",
            "user_username",
            "nickname",
            "birth_date",
            "default_transferability",
            "default_location",
            "available_schedule",
            "avatar",
            "trust_score",
            "successful_returns",
            "overdue_count",
            "is_suspended",
            "suspension_end_date",
            "suspension_reason",
            "push_enabled",
            "email_notifications_enabled",
        ]
        read_only_fields = [
            "trust_score",
            "successful_returns",
            "overdue_count",
            "is_suspended",
            "suspension_end_date",
            "suspension_reason",
        ]

    def validate_birth_date(self, value):
        """
        BR-11：出生日期必須年滿 18 歲，而且填過就不能再改或清空。

        之前 PATCH /api/me/ 可以把生日改成任何值或清空，年齡門檻形同虛設。
        真的填錯需要更正，由管理員在後台處理。
        """
        current = self.instance.birth_date if self.instance is not None else None
        if current is not None:
            if value != current:
                raise serializers.ValidationError(
                    "出生日期填寫後不能修改，如需更正請聯絡管理員。"
                )
            return value
        if value is None:
            raise serializers.ValidationError("請填寫出生日期。")
        try:
            validate_age_18_or_older(value)
        except DjangoValidationError as e:
            raise serializers.ValidationError(list(e.messages)) from e
        return value
