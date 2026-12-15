"""PR A 快修包：#17 log 遮罩、#8 申訴證據不走公開媒體路徑。

#10 匿名 SharedBook API 的測試在 tests/api/test_shared_books.py。
"""

import logging
import re
from pathlib import Path

import pytest
from django.contrib.auth.models import Permission
from django.core.files.base import ContentFile
from django.test import override_settings
from django.urls import reverse

from accounts.models import Appeal, appeal_evidence_upload_path
from core.middleware.request_logging import mask_sensitive_path
from tests.factories import UserFactory

REPO_ROOT = Path(__file__).resolve().parents[2]


# ── #17 log 遮罩 ─────────────────────────────────────────────


@pytest.mark.parametrize(
    "path, expected",
    [
        (
            "/accounts/password/reset/key/3-c9x-1a2b3c4d5e6f/",
            "/accounts/password/reset/key/[REDACTED]/",
        ),
        (
            "/accounts/password/reset/key/3-set-password/",
            "/accounts/password/reset/key/[REDACTED]/",
        ),
        (
            "/accounts/confirm-email/MQ:1tVx2y:AbCdEf123/",
            "/accounts/confirm-email/[REDACTED]/",
        ),
        ("/books/", "/books/"),
        ("/accounts/password/reset/", "/accounts/password/reset/"),
    ],
)
def test_mask_sensitive_path(path, expected):
    assert mask_sensitive_path(path) == expected


@pytest.mark.django_db
def test_request_log_does_not_contain_reset_key(client, caplog):
    secret = "3-c9x-1a2b3c4d5e6f7a8b9c0d"
    with caplog.at_level(logging.INFO, logger="core.middleware.request_logging"):
        client.get(f"/accounts/password/reset/key/{secret}/")

    records = [r for r in caplog.records if r.name == "core.middleware.request_logging"]
    assert records, "middleware 應該要記錄這個請求"
    for record in records:
        assert secret not in record.getMessage()
        assert secret not in getattr(record, "path", "")
        assert "[REDACTED]" in record.path


@pytest.mark.django_db
def test_request_log_does_not_contain_email_confirm_key(client, caplog):
    secret = "MQ:1tVx2y:AbCdEf1234567890"
    with caplog.at_level(logging.INFO, logger="core.middleware.request_logging"):
        client.get(f"/accounts/confirm-email/{secret}/")

    records = [r for r in caplog.records if r.name == "core.middleware.request_logging"]
    assert records
    for record in records:
        assert secret not in record.getMessage()
        assert secret not in getattr(record, "path", "")


def test_gunicorn_access_log_is_off():
    entrypoint = (REPO_ROOT / "docker-entrypoint.sh").read_text(encoding="utf-8")
    gunicorn_cmd = entrypoint[entrypoint.index("exec gunicorn") :]
    assert "--access-logfile" not in gunicorn_cmd


def test_nginx_access_log_uses_masked_format():
    conf = (REPO_ROOT / "nginx" / "default.conf").read_text(encoding="utf-8")
    assert re.search(r"access_log\s+\S+\s+exbook_masked;", conf)
    assert "$exbook_log_request" in conf
    assert "$exbook_log_referer" in conf


# ── #8 申訴證據不走公開 /media/ ─────────────────────────────


def _nginx_media_deny_pattern():
    """取出 nginx 擋 /media/ 非公開前綴的 regex（Python re 與 PCRE 在這個寫法上相容）。"""
    conf = (REPO_ROOT / "nginx" / "default.conf").read_text(encoding="utf-8")
    match = re.search(r"location ~ (\^/media/\S+) \{\s*return 404;", conf)
    assert match, "nginx 應有擋 /media/ 非公開前綴的 location"
    return re.compile(match.group(1))


@pytest.mark.parametrize(
    "uri",
    [
        "/media/appeals/2026/12/a.png",
        "/media/backups/20261215_010101/avatars/x.png",
        "/media/",
        "/media/avatarsX/a.png",
    ],
)
def test_nginx_blocks_private_media_prefixes(uri):
    assert _nginx_media_deny_pattern().search(uri)


@pytest.mark.parametrize(
    "uri",
    [
        "/media/avatars/2026/12/a.png",
        "/media/book_covers/2026/12/a.jpg",
        "/media/shared_book_covers/2026/12/a.jpg",
        "/media/book_photos/1/abc.jpg",
    ],
)
def test_nginx_allows_public_media_prefixes(uri):
    assert not _nginx_media_deny_pattern().search(uri)


PUBLIC_MEDIA_PREFIXES = {"avatars", "book_covers", "shared_book_covers", "book_photos"}
PRIVATE_MEDIA_PREFIXES = {"appeals"}


def test_every_upload_prefix_is_classified():
    """每個上傳欄位都要明確分類：公開的要在 nginx 放行清單，私密的必須被擋。

    新增 FileField 時這個測試會失敗，提醒決定它能不能公開。
    """
    from django.apps import apps
    from django.db.models import FileField

    pattern = _nginx_media_deny_pattern()
    dummy = type("Dummy", (), {"shared_book_id": 1, "pk": 1, "id": 1})()
    seen = set()
    for model in apps.get_models():
        for field in model._meta.get_fields():
            if not isinstance(field, FileField):
                continue
            upload_to = field.upload_to
            sample = upload_to(dummy, "x.jpg") if callable(upload_to) else upload_to
            prefix = sample.split("/")[0]
            seen.add(prefix)
            assert prefix in PUBLIC_MEDIA_PREFIXES | PRIVATE_MEDIA_PREFIXES, (
                f"{model.__name__}.{field.name} 的上傳前綴 {prefix!r} 尚未分類"
            )
            blocked = bool(pattern.search(f"/media/{prefix}/x"))
            assert blocked == (prefix in PRIVATE_MEDIA_PREFIXES), prefix
    assert "appeals" in seen


def test_appeal_evidence_filename_is_random_uuid():
    path = appeal_evidence_upload_path(None, "身分證截圖 正面.PNG")
    assert re.fullmatch(r"appeals/\d{4}/\d{2}/[0-9a-f]{32}\.png", path)
    assert "身分證" not in path
    assert path != appeal_evidence_upload_path(None, "身分證截圖 正面.PNG")


@pytest.mark.parametrize("filename", ["noext", "a.p/ng", "a.<script>", "a." + "x" * 20])
def test_appeal_evidence_odd_extension_falls_back(filename):
    path = appeal_evidence_upload_path(None, filename)
    assert re.fullmatch(r"appeals/\d{4}/\d{2}/[0-9a-f]{32}\.[a-z0-9]{1,10}", path)


@pytest.fixture
def appeal_with_evidence(db):
    owner = UserFactory()
    appeal = Appeal.objects.create(
        user=owner, appeal_type="suspension", title="t", description="d"
    )
    appeal.evidence.save("證據.png", ContentFile(b"fake-png"), save=True)
    return appeal


@pytest.mark.django_db
class TestAppealEvidenceView:
    def _url(self, appeal):
        return reverse("accounts:appeal_evidence", args=[appeal.id])

    def test_saved_name_is_uuid(self, appeal_with_evidence):
        assert re.fullmatch(
            r"appeals/\d{4}/\d{2}/[0-9a-f]{32}\.png", appeal_with_evidence.evidence.name
        )

    def test_owner_gets_internal_redirect(self, client, appeal_with_evidence):
        client.force_login(appeal_with_evidence.user)
        response = client.get(self._url(appeal_with_evidence))
        assert response.status_code == 200
        assert (
            response["X-Accel-Redirect"]
            == f"/internal-media/{appeal_with_evidence.evidence.name}"
        )

    def test_reviewer_with_view_permission_can_read(self, client, appeal_with_evidence):
        reviewer = UserFactory(is_staff=True)
        reviewer.user_permissions.add(Permission.objects.get(codename="view_appeal"))
        client.force_login(reviewer)
        response = client.get(self._url(appeal_with_evidence))
        assert response.status_code == 200
        assert response["X-Accel-Redirect"].startswith("/internal-media/appeals/")

    def test_other_user_forbidden(self, client, appeal_with_evidence):
        client.force_login(UserFactory())
        response = client.get(self._url(appeal_with_evidence))
        assert response.status_code == 403
        assert "X-Accel-Redirect" not in response

    def test_anonymous_redirected_to_login(self, client, appeal_with_evidence):
        response = client.get(self._url(appeal_with_evidence))
        assert response.status_code == 302
        assert "X-Accel-Redirect" not in response

    def test_no_evidence_404(self, client, db):
        owner = UserFactory()
        appeal = Appeal.objects.create(
            user=owner, appeal_type="suspension", title="t", description="d"
        )
        client.force_login(owner)
        assert client.get(self._url(appeal)).status_code == 404

    def test_legacy_non_ascii_name_is_url_encoded(self, client, appeal_with_evidence):
        Appeal.objects.filter(pk=appeal_with_evidence.pk).update(
            evidence="appeals/2026/11/證件 截圖.png"
        )
        appeal_with_evidence.refresh_from_db()
        client.force_login(appeal_with_evidence.user)
        response = client.get(self._url(appeal_with_evidence))
        assert response.status_code == 200
        header = response["X-Accel-Redirect"]
        assert header.isascii()
        assert header == "/internal-media/appeals/2026/11/%E8%AD%89%E4%BB%B6%20%E6%88%AA%E5%9C%96.png"

    @override_settings(DEBUG=True)
    def test_debug_serves_file_directly(self, client, appeal_with_evidence):
        client.force_login(appeal_with_evidence.user)
        response = client.get(self._url(appeal_with_evidence))
        assert response.status_code == 200
        assert b"".join(response.streaming_content) == b"fake-png"

    def test_detail_page_links_to_protected_view(self, client, appeal_with_evidence):
        client.force_login(appeal_with_evidence.user)
        response = client.get(
            reverse("accounts:appeal_detail", args=[appeal_with_evidence.id])
        )
        assert response.status_code == 200
        content = response.content.decode()
        assert self._url(appeal_with_evidence) in content
        assert "/media/appeals/" not in content
