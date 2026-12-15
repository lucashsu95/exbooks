"""
審查剩下四件問題的回歸測試。

1. 逾期查詢：到期日當天不算逾期；舊交易不會拿去處理下一位借閱者的書
2. celery entrypoint：容器收到指令時執行該指令，不再一律跑 Gunicorn
3. 自交易刷信任分：不能跟自己交易、不能評自己、舊的自我交易不計分
4. 私訊洩漏：書後來到別人手上，那個人看不到舊交易的留言

交易流程測試全部從真實流程走：上架 → 申請 → 接受 → 面交 → 到期排程。
"""

import shutil
import stat
import subprocess
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.services.trust_service import get_user_metrics
from books.models import SharedBook
from books.services.book_service import list_book
from deals.models import Deal, DealMessage
from deals.services.deal_service import (
    accept_deal,
    complete_meeting,
    create_deal,
    create_exception,
    send_deal_message,
)
from deals.services.overdue_service import batch_process_due_books
from deals.services.rating_service import create_rating
from tests.factories import DealFactory, SharedBookFactory, UserFactory


REPO_ROOT = Path(__file__).resolve().parents[2]


@contextmanager
def days_later(days):
    future = timezone.now() + timedelta(days=days)
    with patch("django.utils.timezone.now", return_value=future):
        yield


def _book(pk):
    return SharedBook.objects.get(pk=pk)


def _deal(pk):
    return Deal.objects.get(pk=pk)


def _listed_book(transferability=SharedBook.Transferability.RETURN, days=7):
    owner = UserFactory()
    book = SharedBookFactory(
        owner=owner, transferability=transferability, loan_duration_days=days
    )
    list_book(book)
    return _book(book.pk), owner


def _borrow(book, reader, deal_type):
    deal = create_deal(reader, book, deal_type)
    accept_deal(deal)
    complete_meeting(_deal(deal.pk))
    return _deal(deal.pk)


# ============================================================
# 1. 逾期查詢
# ============================================================


@pytest.mark.django_db(transaction=True)
class TestOverdueQuery:
    def test_due_day_is_not_overdue(self):
        """到期日當天跑排程：還在借期內，書不動、不記逾期。"""
        book, owner = _listed_book(days=7)
        reader = UserFactory()
        deal = _borrow(book, reader, Deal.DealType.LOAN)

        with days_later(7):
            summary = batch_process_due_books()

        assert summary["processed"] == 0
        assert _book(book.pk).status == SharedBook.Status.OCCUPIED
        reader.profile.refresh_from_db()
        assert reader.profile.overdue_count == 0
        assert _deal(deal.pk).status == Deal.Status.MEETED

    def test_day_after_due_is_overdue_once(self):
        """過了到期日才轉應返還、記一次逾期；隔天再跑不會重複記。"""
        book, owner = _listed_book(days=7)
        reader = UserFactory()
        _borrow(book, reader, Deal.DealType.LOAN)

        with days_later(8):
            assert batch_process_due_books()["processed"] == 1
        with days_later(9):
            assert batch_process_due_books()["processed"] == 0

        assert _book(book.pk).status == SharedBook.Status.RESTORABLE
        reader.profile.refresh_from_db()
        assert reader.profile.overdue_count == 1

    def test_old_transfer_deal_does_not_touch_next_readers_book(self):
        """
        開放傳遞：A 借到期 → 書轉可移轉（還在 A 手上，舊交易停在已面交）
        → B 跟 A 申請傳遞、面交，書到 B 手上。
        之後每天的排程不能再拿 A 那筆舊交易，把 B 正在借的書轉回可移轉。
        """
        book, owner = _listed_book(SharedBook.Transferability.TRANSFER, days=7)
        reader_a, reader_b = UserFactory(), UserFactory()
        deal_a = _borrow(book, reader_a, Deal.DealType.TRANSFER)

        with days_later(8):
            batch_process_due_books()
            assert _book(book.pk).status == SharedBook.Status.TRANSFERABLE
            deal_b = _borrow(_book(book.pk), reader_b, Deal.DealType.TRANSFER)

        assert _deal(deal_a.pk).status == Deal.Status.MEETED
        assert _book(book.pk).keeper == reader_b

        with days_later(9):
            summary = batch_process_due_books()

        assert summary["processed"] == 0
        book = _book(book.pk)
        assert book.status == SharedBook.Status.OCCUPIED
        assert book.keeper == reader_b
        assert _deal(deal_b.pk).status == Deal.Status.MEETED


# ============================================================
# 2. celery entrypoint
# ============================================================


def _run_entrypoint(tmp_path, *args):
    """用假的 python / gunicorn / celery 跑 docker-entrypoint.sh，回傳執行紀錄。"""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "calls.log"
    for name in ("python", "gunicorn", "celery"):
        stub = bin_dir / name
        stub.write_text(f'#!/bin/sh\ncat > /dev/null\necho "{name} $*" >> "{log}"\n')
        stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    script = tmp_path / "docker-entrypoint.sh"
    shutil.copy(REPO_ROOT / "docker-entrypoint.sh", script)
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(tmp_path)}
    subprocess.run(
        ["bash", str(script), *args],
        env=env,
        check=True,
        capture_output=True,
        stdin=subprocess.DEVNULL,
        timeout=30,
    )
    return log.read_text().splitlines()


@pytest.mark.skipif(shutil.which("bash") is None, reason="需要 bash")
class TestDockerEntrypoint:
    def test_celery_command_runs_celery_not_gunicorn(self, tmp_path):
        calls = _run_entrypoint(tmp_path, "celery", "-A", "exbook", "worker")
        assert calls[-1] == "celery -A exbook worker"
        assert not any(c.startswith("gunicorn") for c in calls)
        assert not any("migrate" in c for c in calls)

    def test_no_command_starts_web(self, tmp_path):
        calls = _run_entrypoint(tmp_path)
        assert "python manage.py migrate --noinput" in calls
        assert calls[-1].startswith("gunicorn exbook.wsgi:application")
        assert not any(c.startswith("celery") for c in calls)

    def test_compose_celery_services_share_web_image_and_redis(self):
        import yaml

        compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text())
        services = compose["services"]
        web_image = services["web"]["image"]
        for name in ("celery_worker", "celery_beat"):
            svc = services[name]
            assert svc["image"] == web_image
            assert svc["command"].startswith("celery -A exbook")
            assert "REDIS_URL" in svc["environment"]
        assert "REDIS_URL" in services["web"]["environment"]


# ============================================================
# 3. 自交易刷信任分
# ============================================================


@pytest.mark.django_db(transaction=True)
class TestSelfDealing:
    def test_owner_cannot_open_exception_on_book_in_own_hands(self):
        """書在 owner 自己手上：不能發起例外處理（不然自己接受、自己評自己）。"""
        book, owner = _listed_book()
        assert book.keeper == owner

        with pytest.raises(ValidationError, match="不能跟自己交易"):
            create_exception(book, owner, "找不到了")
        assert not Deal.objects.filter(shared_book=book).exists()

    def test_reader_can_still_open_exception(self):
        """借出去之後，借閱者照常可以申請例外處理。"""
        book, owner = _listed_book()
        reader = UserFactory()
        _borrow(book, reader, Deal.DealType.LOAN)

        ex = create_exception(_book(book.pk), reader, "書弄丟了")
        assert ex.applicant == reader
        assert ex.responder == owner

    def test_self_rating_and_old_self_deals_do_not_count(self):
        """舊資料裡的自我交易：不能評自己，重算信任分時也不算完成筆數。"""
        owner = UserFactory()
        book = SharedBookFactory(owner=owner, keeper=owner)
        self_deal = DealFactory(
            shared_book=book,
            deal_type=Deal.DealType.EXCEPT,
            applicant=owner,
            responder=owner,
            status=Deal.Status.DONE,
        )

        with pytest.raises(ValidationError, match="不能評價自己"):
            create_rating(self_deal, owner, 5, 5, 5)

        assert get_user_metrics(owner).completed_deals == 0


# ============================================================
# 4. 私訊洩漏
# ============================================================


@pytest.mark.django_db(transaction=True)
class TestOldDealMessagesStayPrivate:
    def _setup(self):
        """
        開放傳遞：A 跟 owner 借書時留了私訊 → 到期 → B 接手。
        回傳 (舊交易, 私訊, owner, A, B)。
        """
        book, owner = _listed_book(SharedBook.Transferability.TRANSFER, days=7)
        reader_a, reader_b = UserFactory(), UserFactory()
        deal_a = _borrow(book, reader_a, Deal.DealType.TRANSFER)
        msg = send_deal_message(deal_a, reader_a, "我的手機 0912-000-000")

        with days_later(8):
            batch_process_due_books()
            _borrow(_book(book.pk), reader_b, Deal.DealType.TRANSFER)

        assert _book(book.pk).keeper == reader_b
        return deal_a, msg, owner, reader_a, reader_b

    def test_next_keeper_cannot_open_old_deal_page(self, client):
        deal_a, msg, owner, reader_a, reader_b = self._setup()

        client.force_login(reader_b)
        res = client.get(reverse("deals:detail", kwargs={"pk": deal_a.pk}))
        assert res.status_code == 404
        assert "0912-000-000".encode() not in res.content

        client.force_login(reader_a)
        res = client.get(reverse("deals:detail", kwargs={"pk": deal_a.pk}))
        assert res.status_code == 200

    def test_next_keeper_cannot_read_old_messages_via_api(self):
        deal_a, msg, owner, reader_a, reader_b = self._setup()
        api = APIClient()
        api.force_authenticate(reader_b)

        res = api.get(reverse("deals:message-list"))
        rows = res.data["results"] if isinstance(res.data, dict) else res.data
        assert str(msg.pk) not in {str(r["id"]) for r in rows}
        detail = api.get(reverse("deals:message-detail", kwargs={"pk": msg.pk}))
        assert detail.status_code == 404

        # 也不能往舊交易塞留言
        res = api.post(
            reverse("deals:message-list"),
            {"deal": str(deal_a.pk), "content": "hi"},
            format="json",
        )
        assert res.status_code == 403
        assert not DealMessage.objects.filter(deal=deal_a, sender=reader_b).exists()

    def test_owner_still_sees_messages_on_own_book(self):
        deal_a, msg, owner, reader_a, reader_b = self._setup()
        api = APIClient()
        api.force_authenticate(owner)
        detail = api.get(reverse("deals:message-detail", kwargs={"pk": msg.pk}))
        assert detail.status_code == 200

