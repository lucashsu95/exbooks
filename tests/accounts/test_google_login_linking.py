"""#3：Google 登入不可併進別人用你 email 預先註冊、但未驗證的帳號（pre-hijacking）。

同 email 的既有帳號，只有在 Google 端與本地端 email 都已驗證時，
才由 allauth 的 email authentication 登入並連結。
"""

import pytest
from allauth.account.models import EmailAddress
from allauth.core import context
from allauth.socialaccount.adapter import get_adapter
from allauth.socialaccount.helpers import complete_social_login
from allauth.socialaccount.models import SocialAccount
from django.contrib.auth import SESSION_KEY, get_user_model
from django.contrib.auth.models import AnonymousUser
from django.contrib.messages.middleware import MessageMiddleware
from django.contrib.sessions.middleware import SessionMiddleware
from django.core import mail
from django.test import RequestFactory

User = get_user_model()

EMAIL = "victim@example.com"
ATTACKER_PASSWORD = "attacker-pass-123"


def _google_login(email=EMAIL, *, email_verified=True, uid="google-uid-1"):
    """模擬 Google OAuth callback 完成後的 allauth 登入流程。"""
    request = RequestFactory().get("/accounts/google/login/callback/")
    SessionMiddleware(lambda r: None).process_request(request)
    request.session.save()
    MessageMiddleware(lambda r: None).process_request(request)
    request.user = AnonymousUser()
    with context.request_context(request):
        provider = get_adapter().get_provider(request, "google")
        sociallogin = provider.sociallogin_from_response(
            request,
            {
                "sub": uid,
                "email": email,
                "email_verified": email_verified,
                "given_name": "受害者",
            },
        )
        response = complete_social_login(request, sociallogin)
    return request, response


def _local_account(*, verified):
    user = User.objects.create_user(
        username="local_user", email=EMAIL, password=ATTACKER_PASSWORD
    )
    EmailAddress.objects.create(user=user, email=EMAIL, verified=verified, primary=True)
    return user


@pytest.mark.django_db
class TestGoogleLoginLinking:
    def test_unverified_local_account_is_not_merged(self):
        """攻擊者先用受害者 email 註冊（未驗證），受害者用 Google 登入不會被併進去。"""
        attacker_account = _local_account(verified=False)

        request, response = _google_login()

        assert not SocialAccount.objects.filter(user=attacker_account).exists()
        assert SESSION_KEY not in request.session
        attacker_account.refresh_from_db()
        assert not EmailAddress.objects.get(user=attacker_account).verified
        assert User.objects.count() == 1

    def test_unverified_local_account_gets_recovery_mail_not_dead_end(self):
        """受害者不會卡住：收到「帳號已存在」信，信裡有重設密碼連結可以取回帳號。"""
        _local_account(verified=False)

        _request, response = _google_login()

        assert response.status_code == 302
        assert response["Location"] == "/accounts/confirm-email/"
        assert len(mail.outbox) == 1
        assert mail.outbox[0].to == [EMAIL]
        assert "/accounts/password/reset/" in mail.outbox[0].body

    def test_verified_local_account_is_linked_and_logged_in(self):
        user = _local_account(verified=True)

        request, _response = _google_login()

        assert SocialAccount.objects.filter(user=user, provider="google").exists()
        assert request.session[SESSION_KEY] == str(user.pk)
        assert User.objects.count() == 1
        user.refresh_from_db()
        assert user.check_password(ATTACKER_PASSWORD)  # 已驗證帳號不動密碼

    def test_unverified_google_email_is_not_linked(self):
        user = _local_account(verified=True)

        request, _response = _google_login(email_verified=False)

        assert not SocialAccount.objects.filter(user=user).exists()
        assert SESSION_KEY not in request.session

    def test_already_linked_google_account_still_logs_in(self):
        user = _local_account(verified=True)
        SocialAccount.objects.create(user=user, provider="google", uid="google-uid-1")

        request, _response = _google_login()

        assert request.session[SESSION_KEY] == str(user.pk)
        assert SocialAccount.objects.count() == 1

    def test_new_email_signs_up_new_user(self):
        request, _response = _google_login(email="newcomer@example.com")

        user = User.objects.get(email="newcomer@example.com")
        assert SocialAccount.objects.filter(user=user, provider="google").exists()
        assert request.session[SESSION_KEY] == str(user.pk)
