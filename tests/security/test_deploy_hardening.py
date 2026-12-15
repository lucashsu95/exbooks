"""
設定類修正（#18 Redis 密碼、#29 備份加密）。

compose 只做靜態檢查；備份腳本在有 bash/gpg/tar 的機器上實際執行一次。
"""

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = REPO_ROOT / "scripts"


@pytest.fixture(scope="module")
def services():
    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text())
    return compose["services"]


class TestRedisCompose:
    def test_redis_not_published_to_host(self, services):
        assert "ports" not in services["redis"]

    def test_redis_requires_password(self, services):
        redis = services["redis"]
        command = " ".join(redis["command"])
        assert '--requirepass "$$REDIS_PASSWORD"' in command
        assert redis["environment"]["REDIS_PASSWORD"].startswith("${REDIS_PASSWORD:?")
        # healthcheck 帶密碼，否則 NOAUTH 也不會被當成健康
        assert redis["environment"]["REDISCLI_AUTH"].startswith("${REDIS_PASSWORD:?")
        assert "PONG" in " ".join(redis["healthcheck"]["test"])

    def test_app_services_connect_with_password(self, services):
        for name in ("web", "celery_worker", "celery_beat"):
            url = services[name]["environment"]["REDIS_URL"]
            assert "redis://:${REDIS_PASSWORD:?" in url, name

    def test_backup_services_use_common_script(self, services):
        for name in ("backup", "redis_backup"):
            svc = services[name]
            assert svc["entrypoint"][0] == "/bin/bash"
            assert any("backup_common.sh" in v for v in svc["volumes"]), name
        # redis 資料唯讀掛載，備份不會動到它
        assert "redis_data:/data:ro" in services["redis_backup"]["volumes"]


needs_tools = pytest.mark.skipif(
    not all(shutil.which(t) for t in ("bash", "gpg", "tar", "gzip")),
    reason="需要 bash、gpg、tar、gzip",
)


def _run_redis_backup(tmp_path, **env):
    data = tmp_path / "redis_data"
    data.mkdir(exist_ok=True)
    (data / "dump.rdb").write_bytes(b"REDIS0011-secret-session-data")
    backup_dir = tmp_path / "backup"
    full_env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "BACKUP_DIR": str(backup_dir),
        "BACKUP_COMMON": str(SCRIPTS / "backup_common.sh"),
        "REDIS_DATA_DIR": str(data),
        **env,
    }
    result = subprocess.run(
        ["bash", str(SCRIPTS / "backup_redis.sh")],
        env=full_env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    return result, backup_dir


@needs_tools
class TestBackupScripts:
    def test_refuses_without_passphrase(self, tmp_path):
        result, backup_dir = _run_redis_backup(tmp_path)
        assert result.returncode != 0
        assert "BACKUP_PASSPHRASE" in result.stderr
        assert not backup_dir.exists() or not any(backup_dir.iterdir())

    def test_writes_encrypted_owner_only_file(self, tmp_path):
        result, backup_dir = _run_redis_backup(tmp_path, BACKUP_PASSPHRASE="pw-123")
        assert result.returncode == 0, result.stderr
        files = list(backup_dir.iterdir())
        assert len(files) == 1
        out = files[0]
        assert out.name.startswith("exbook_redis_") and out.name.endswith(".tar.gz.gpg")
        assert stat.S_IMODE(out.stat().st_mode) == 0o600
        assert stat.S_IMODE(backup_dir.stat().st_mode) == 0o700
        assert b"secret-session-data" not in out.read_bytes()

        # 用同一組密語解得開
        passfile = tmp_path / "pass"
        passfile.write_text("pw-123")
        gnupg = tmp_path / "gnupg"
        gnupg.mkdir(mode=0o700)
        decrypted = subprocess.run(
            [
                "gpg",
                "--batch",
                "--quiet",
                "--homedir",
                str(gnupg),
                "--pinentry-mode",
                "loopback",
                "--passphrase-file",
                str(passfile),
                "--decrypt",
                str(out),
            ],
            capture_output=True,
            timeout=60,
            check=True,
        ).stdout
        listing = subprocess.run(
            ["tar", "-tz"], input=decrypted, capture_output=True, timeout=60, check=True
        ).stdout
        assert b"dump.rdb" in listing

    def test_failed_backup_leaves_no_file(self, tmp_path):
        result, backup_dir = _run_redis_backup(
            tmp_path,
            BACKUP_PASSPHRASE="pw-123",
            REDIS_DATA_DIR=str(tmp_path / "does-not-exist"),
        )
        assert result.returncode != 0
        assert list(backup_dir.iterdir()) == []

    def test_prunes_old_backups(self, tmp_path):
        backup_dir = tmp_path / "backup"
        backup_dir.mkdir()
        old = backup_dir / "exbook_redis_20200101_000000_aaaa.tar.gz.gpg"
        other = backup_dir / "keep-me.txt"
        for f in (old, other):
            f.write_bytes(b"x")
            os.utime(f, (0, 0))
        result, _ = _run_redis_backup(tmp_path, BACKUP_PASSPHRASE="pw-123")
        assert result.returncode == 0, result.stderr
        assert not old.exists()
        assert other.exists()
