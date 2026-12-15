"""
年齡驗證相關的 Validator。

BR-11: 年滿 18 歲以上之成年人，方能註冊使用本系統及服務。
"""

from datetime import date

from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _


def validate_age_18_or_older(value: date) -> None:
    """
    驗證年齡是否滿 18 歲。

    Args:
        value: 出生日期

    Raises:
        ValidationError: 如果年齡小於 18 歲
    """
    if value is None:
        return

    today = date.today()
    age = (
        today.year - value.year - ((today.month, today.day) < (value.month, value.day))
    )

    if age < 18:
        raise ValidationError(
            _("您的年齡未滿 18 歲，依法規限制無法註冊使用本服務"),
            code="underage",
        )


BIRTH_DATE_LOCKED_MESSAGE = "出生日期填寫後不能修改，如需更正請聯絡管理員。"


def validate_birth_date_change(current, value) -> None:
    """
    BR-11：出生日期必須年滿 18 歲，而且填過就不能再改或清空。

    網頁表單（ProfileForm、CompleteProfileForm）和 API（/api/me/）共用這條規則，
    任何一個入口沒擋，年齡門檻就能被繞過。真的填錯由管理員在後台更正。

    Args:
        current: 目前資料庫裡的出生日期（沒填為 None）
        value: 這次送來的出生日期

    Raises:
        ValidationError: 已填過卻要改或清空；第一次填寫但沒填或未滿 18 歲
    """
    if current is not None:
        if value != current:
            raise ValidationError(BIRTH_DATE_LOCKED_MESSAGE, code="birth_date_locked")
        return
    if value is None:
        raise ValidationError("請填寫出生日期。", code="required")
    validate_age_18_or_older(value)


def calculate_age(birth_date: date) -> int:
    """
    計算年齡。

    Args:
        birth_date: 出生日期

    Returns:
        int: 年齡（歲）
    """
    if birth_date is None:
        return 0

    today = date.today()
    return (
        today.year
        - birth_date.year
        - ((today.month, today.day) < (birth_date.month, birth_date.day))
    )


def is_adult(birth_date: date) -> bool:
    """
    檢查是否年滿 18 歲。

    Args:
        birth_date: 出生日期

    Returns:
        bool: True 如果年滿 18 歲，否則 False
    """
    return calculate_age(birth_date) >= 18
