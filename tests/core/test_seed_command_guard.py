"""L-8／#28：seed 會建立固定帳密的管理員帳號，DEBUG=False 時須拒絕執行（除非 --force）。"""

from io import StringIO
from unittest.mock import patch

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings

from core.management.commands.seed import DEMO_ACCOUNTS, Command


@pytest.mark.django_db
@override_settings(DEBUG=False)
def test_seed_refuses_when_debug_false():
    with (
        patch.object(Command, "_clear_data") as mock_clear,
        patch.object(Command, "_generate_data") as mock_generate,
        pytest.raises(CommandError, match="--force"),
    ):
        call_command("seed", stdout=StringIO(), stderr=StringIO())
    mock_clear.assert_not_called()
    mock_generate.assert_not_called()


@pytest.mark.django_db
@override_settings(DEBUG=False)
def test_seed_runs_with_force_when_debug_false():
    with (
        patch.object(Command, "_clear_data") as mock_clear,
        patch.object(Command, "_generate_data") as mock_generate,
    ):
        call_command(
            "seed", "--force", "--noinput", stdout=StringIO(), stderr=StringIO()
        )
    mock_clear.assert_called_once()
    mock_generate.assert_called_once_with("small")


@pytest.mark.django_db
@override_settings(DEBUG=True)
def test_seed_runs_when_debug_true():
    with (
        patch.object(Command, "_clear_data"),
        patch.object(Command, "_generate_data") as mock_generate,
    ):
        call_command("seed", stdout=StringIO(), stderr=StringIO())
    mock_generate.assert_called_once()


# ---------------------------------------------------------------------------
# #28：非本地開發不用固定密碼、既有帳號不覆寫、--force 要再確認
# ---------------------------------------------------------------------------


def _run_accounts_only(*args):
    """只跑示範帳號那段（清資料與假資料都略過）。"""
    out = StringIO()
    with (
        patch.object(Command, "_clear_data"),
        patch.object(
            Command, "_generate_data", lambda self, amount: self._ensure_demo_accounts()
        ),
    ):
        call_command("seed", *args, stdout=out, stderr=StringIO())
    return out.getvalue()


@pytest.mark.django_db
@override_settings(DEBUG=False)
def test_force_uses_random_passwords_not_fixed():
    output = _run_accounts_only("--force", "--noinput")
    for acct in DEMO_ACCOUNTS:
        user = User.objects.get(username=acct["username"])
        assert not user.check_password(acct["password"])
        assert acct["password"] not in output
    admin = User.objects.get(username="admin")
    assert admin.is_superuser
    assert EmailAddress.objects.get(user=admin).verified


@pytest.mark.django_db
@override_settings(DEBUG=True)
def test_debug_keeps_fixed_demo_passwords():
    _run_accounts_only()
    for acct in DEMO_ACCOUNTS:
        assert User.objects.get(username=acct["username"]).check_password(
            acct["password"]
        )


@pytest.mark.django_db
@override_settings(DEBUG=True)
def test_existing_admin_with_other_password_is_not_overwritten():
    admin = User.objects.create_superuser("admin", "admin@example.com", "my-own-pass")
    with (
        patch.object(Command, "_clear_data") as mock_clear,
        patch.object(Command, "_generate_data") as mock_generate,
        pytest.raises(CommandError, match="不會覆寫"),
    ):
        call_command("seed", stdout=StringIO(), stderr=StringIO())
    mock_clear.assert_not_called()
    mock_generate.assert_not_called()
    admin.refresh_from_db()
    assert admin.check_password("my-own-pass")


@pytest.mark.django_db
@override_settings(DEBUG=False)
def test_existing_account_with_other_email_aborts_before_clearing():
    User.objects.create_superuser("admin", "boss@real.example", "x")
    with (
        patch.object(Command, "_clear_data") as mock_clear,
        pytest.raises(CommandError, match="email"),
    ):
        call_command(
            "seed", "--force", "--noinput", stdout=StringIO(), stderr=StringIO()
        )
    mock_clear.assert_not_called()


@pytest.mark.django_db
@override_settings(DEBUG=False)
def test_force_keeps_password_of_matching_existing_admin():
    admin = User.objects.create_superuser("admin", "admin@example.com", "kept-pass")
    _run_accounts_only("--force", "--noinput")
    admin.refresh_from_db()
    assert admin.check_password("kept-pass")


@pytest.mark.django_db
@override_settings(DEBUG=False)
def test_force_asks_for_confirmation():
    with (
        patch.object(Command, "_clear_data") as mock_clear,
        patch.object(Command, "_generate_data"),
        patch("builtins.input", return_value="no"),
        pytest.raises(CommandError, match="已取消"),
    ):
        call_command("seed", "--force", stdout=StringIO(), stderr=StringIO())
    mock_clear.assert_not_called()

    with (
        patch.object(Command, "_clear_data") as mock_clear,
        patch.object(Command, "_generate_data"),
        patch("builtins.input", return_value="yes"),
    ):
        call_command("seed", "--force", stdout=StringIO(), stderr=StringIO())
    mock_clear.assert_called_once()
