"""
全專案共用的 pytest 設定。

年齡門檻（BR-11）上線後，沒填出生日期的帳號只能用補填頁。真實使用者在註冊或
補填後才會使用其他功能，所以測試建立的帳號預設當成「已補填、成年」：
User 建立時，把自動產生的 profile 補上一個成年的出生日期。

要測「還沒填生日」的情境，請在測試裡把 profile.birth_date 設回 None。
"""

from datetime import date

import pytest
from django.contrib.auth import get_user_model
from django.db.models.signals import post_save

TEST_ADULT_BIRTH_DATE = date(1990, 1, 1)


def _give_test_user_adult_birth_date(sender, instance, created, **kwargs):
    if not created or kwargs.get("raw"):
        return
    profile = getattr(instance, "profile", None)
    if profile is not None and profile.birth_date is None:
        profile.birth_date = TEST_ADULT_BIRTH_DATE
        profile.save(update_fields=["birth_date"])


@pytest.fixture(autouse=True)
def _adult_test_users():
    user_model = get_user_model()
    uid = "tests-adult-birth-date"
    post_save.connect(
        _give_test_user_adult_birth_date, sender=user_model, dispatch_uid=uid
    )
    yield
    post_save.disconnect(sender=user_model, dispatch_uid=uid)


@pytest.fixture(autouse=True)
def _no_external_catalog_lookup(monkeypatch):
    """
    發布新書時會去外部書目（Google Books）查證，測試不連外網：
    預設當作「查不到」。要測查證流程的測試請自行 patch
    books.services.book_service.verified_catalog_data。
    """
    monkeypatch.setattr(
        "books.services.book_service.verified_catalog_data", lambda isbn: None
    )
