"""
交易流程死路回歸測試（審查報告第 1–3 條）。

全部從真實流程走：書先由 owner 上架，再經建立申請、接受、面交、
到期排程、互評、確認歸還，不手動把書籍改成中間狀態。

1. 取消申請不再無條件還原書籍狀態（只有 EX 會還原，且只在書仍是例外狀況時）
2. RS / EX 交易可以被接受（不再對非「可移轉」的書呼叫 reserve）
3. 逾期後、RS、RG、TF 到期後的確認歸還可以完成
"""

from contextlib import contextmanager
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core.exceptions import ValidationError
from django.utils import timezone

from books.models import SharedBook
from books.services.book_service import list_book, suspend_book
from deals.models import Deal
from deals.services.deal_service import (
    accept_deal,
    cancel_deal,
    complete_meeting,
    confirm_return,
    create_deal,
    create_exception,
    process_book_due,
    resolve_exception_deal,
)
from deals.services.rating_service import create_rating
from tests.factories import SharedBookFactory, UserFactory


pytestmark = pytest.mark.django_db(transaction=True)


# ============================================================
# 輔助函式
# ============================================================


@contextmanager
def days_later(days):
    """把「現在」往後推 days 天（排程與強制歸還都看今天日期）。"""
    future = timezone.now() + timedelta(days=days)
    with patch("django.utils.timezone.now", return_value=future):
        yield


def _book(pk):
    return SharedBook.objects.get(pk=pk)


def _deal(pk):
    return Deal.objects.get(pk=pk)


def _listed_book(transferability=SharedBook.Transferability.RETURN, days=7):
    """owner 新增一本書並上架（S → T），回傳 (book, owner)。"""
    owner = UserFactory()
    book = SharedBookFactory(
        owner=owner,
        transferability=transferability,
        loan_duration_days=days,
    )
    list_book(book)
    return _book(book.pk), owner


def _rate_both(deal):
    create_rating(_deal(deal.pk), deal.applicant, 4, 4, 4)
    create_rating(_deal(deal.pk), deal.responder, 4, 4, 4)


def _borrowed(transferability=SharedBook.Transferability.RETURN, days=7):
    """
    走完整借出流程：上架 → reader 申請 → 接受 → 面交。
    LN（閱畢即還）或 TF（開放傳遞）依 transferability 決定。
    """
    book, owner = _listed_book(transferability, days)
    reader = UserFactory()
    deal_type = (
        Deal.DealType.LOAN
        if transferability == SharedBook.Transferability.RETURN
        else Deal.DealType.TRANSFER
    )
    deal = create_deal(reader, book, deal_type)
    accept_deal(deal)
    complete_meeting(_deal(deal.pk))
    return _deal(deal.pk), owner, reader


def _overdue(deal, days):
    """到期日隔天跑到期排程（書 O → R 或 O → T）；到期日當天還在借期內。"""
    with days_later(days + 1):
        process_book_due(_deal(deal.pk))


# ============================================================
# 第 1 條：取消申請不亂還原書籍狀態
# ============================================================


class TestCancelDoesNotRestoreBook:
    def test_cancel_after_owner_suspends_keeps_book_suspended(self):
        """申請借書 → owner 下架 → 申請者取消：書維持下架，不會變回可借。"""
        book, owner = _listed_book()
        reader = UserFactory()
        deal = create_deal(reader, book, Deal.DealType.LOAN)

        suspend_book(_book(book.pk))
        cancel_deal(deal)

        assert _deal(deal.pk).status == Deal.Status.CANCELLED
        assert _book(book.pk).status == SharedBook.Status.SUSPENDED

    def test_stale_cancel_after_sibling_accepted_is_rejected(self):
        """
        兩人申請同一本書，owner 接受 B（A 被自動取消）。
        A 手上還是舊的交易物件，再按取消：應被擋下，書維持已被預約。
        """
        book, owner = _listed_book()
        a, b = UserFactory(), UserFactory()
        deal_a = create_deal(a, book, Deal.DealType.LOAN)
        deal_b = create_deal(b, _book(book.pk), Deal.DealType.LOAN)
        stale_a = _deal(deal_a.pk)  # 還停在「已請求」的舊物件

        accept_deal(deal_b)

        with pytest.raises(ValidationError, match="已請求"):
            cancel_deal(stale_a)

        assert _deal(deal_a.pk).status == Deal.Status.CANCELLED
        assert _deal(deal_b.pk).status == Deal.Status.RESPONDED
        assert _book(book.pk).status == SharedBook.Status.RESERVED

    def test_cancel_exception_restores_previous_status(self):
        """持有者申請例外（書 → E）後取消：書回到申請前的狀態。"""
        deal, owner, reader = _borrowed()
        assert _book(deal.shared_book_id).status == SharedBook.Status.OCCUPIED

        ex = create_exception(_book(deal.shared_book_id), reader, "封面破損")
        assert _book(deal.shared_book_id).status == SharedBook.Status.EXCEPTION

        cancel_deal(ex)

        assert _deal(ex.pk).status == Deal.Status.CANCELLED
        assert _book(deal.shared_book_id).status == SharedBook.Status.OCCUPIED

    def test_cancel_exception_on_listed_book(self):
        """
        開放傳遞書到期後回到可移轉（還在借閱者手上），借閱者申請例外後取消：
        回到可移轉。（owner 自己手上的書不能申請例外，那是跟自己交易）
        """
        deal, owner, reader = _borrowed(
            transferability=SharedBook.Transferability.TRANSFER, days=7
        )
        _overdue(deal, 7)
        book = _book(deal.shared_book_id)
        assert book.status == SharedBook.Status.TRANSFERABLE

        ex = create_exception(book, reader, "找不到書")
        assert _book(book.pk).status == SharedBook.Status.EXCEPTION

        cancel_deal(ex)

        assert _book(book.pk).status == SharedBook.Status.TRANSFERABLE


# ============================================================
# 第 2 條：RS / EX 交易可以被接受
# ============================================================


class TestAcceptRestoreAndException:
    def test_restore_full_flow_after_overdue(self):
        """
        借出 → 到期排程轉應返還 → 持有者發起返還 → owner 接受 → 面交
        → 互評 → owner 確認歸還：交易完成，書重新上架。
        """
        deal, owner, reader = _borrowed(days=7)
        _overdue(deal, 7)
        assert _book(deal.shared_book_id).status == SharedBook.Status.RESTORABLE

        rs = create_deal(reader, _book(deal.shared_book_id), Deal.DealType.RESTORE)
        accept_deal(rs)

        assert _deal(rs.pk).status == Deal.Status.RESPONDED
        assert _book(deal.shared_book_id).status == SharedBook.Status.RESTORABLE

        complete_meeting(_deal(rs.pk))
        book = _book(deal.shared_book_id)
        assert book.status == SharedBook.Status.SUSPENDED
        assert book.keeper == owner

        _rate_both(rs)
        confirm_return(_deal(rs.pk), confirmed_by=owner)

        assert _deal(rs.pk).status == Deal.Status.DONE
        book = _book(deal.shared_book_id)
        assert book.status == SharedBook.Status.TRANSFERABLE
        assert book.keeper == owner

    def test_exception_can_be_accepted_and_resolved(self):
        """借閱中申請例外 → owner 接受 → 面交 → 處置為遺失。"""
        deal, owner, reader = _borrowed()
        ex = create_exception(_book(deal.shared_book_id), reader, "書弄丟了")

        accept_deal(ex)
        assert _deal(ex.pk).status == Deal.Status.RESPONDED
        assert _book(deal.shared_book_id).status == SharedBook.Status.EXCEPTION

        complete_meeting(_deal(ex.pk))
        assert _deal(ex.pk).status == Deal.Status.MEETED
        assert _book(deal.shared_book_id).status == SharedBook.Status.EXCEPTION

        resolve_exception_deal(_deal(ex.pk), "lost")
        assert _deal(ex.pk).status == Deal.Status.DONE
        assert _book(deal.shared_book_id).status == SharedBook.Status.LOST

    def test_accept_rejected_when_book_state_moved_on(self):
        """
        返還申請送出後，owner 先用強制歸還收回書（書 → T），
        再去接受返還申請：回明確錯誤，不讓狀態機直接崩潰。
        """
        deal, owner, reader = _borrowed(days=7)
        _overdue(deal, 7)
        rs = create_deal(reader, _book(deal.shared_book_id), Deal.DealType.RESTORE)

        with days_later(8):
            confirm_return(_deal(deal.pk), confirmed_by=owner, force=True)
        assert _book(deal.shared_book_id).status == SharedBook.Status.TRANSFERABLE

        with pytest.raises(ValidationError, match="無法接受"):
            accept_deal(rs)
        assert _deal(rs.pk).status == Deal.Status.REQUESTED


# ============================================================
# 第 3 條：逾期 / RS / RG / TF 到期後的確認歸還
# ============================================================


class TestConfirmReturnAfterDue:
    def test_force_return_after_overdue_job(self):
        """到期排程已把書轉應返還，過了到期日 owner 強制歸還：成功。"""
        deal, owner, reader = _borrowed(days=7)
        _overdue(deal, 7)

        with days_later(8):
            confirm_return(_deal(deal.pk), confirmed_by=owner, force=True)

        assert _deal(deal.pk).status == Deal.Status.DONE
        book = _book(deal.shared_book_id)
        assert book.status == SharedBook.Status.TRANSFERABLE
        assert book.keeper == owner

    def test_normal_return_on_due_day_after_overdue_job(self):
        """到期隔天排程先跑，雙方互評後 owner 一般確認歸還：成功。"""
        deal, owner, reader = _borrowed(days=7)
        _overdue(deal, 7)
        _rate_both(deal)

        with days_later(8):
            confirm_return(_deal(deal.pk), confirmed_by=owner)

        assert _deal(deal.pk).status == Deal.Status.DONE
        assert _book(deal.shared_book_id).status == SharedBook.Status.TRANSFERABLE

    def test_transfer_confirm_return_after_due(self):
        """開放傳遞書到期排程轉回可移轉後，確認歸還可結案，書不動。"""
        deal, owner, reader = _borrowed(
            transferability=SharedBook.Transferability.TRANSFER, days=7
        )
        _overdue(deal, 7)
        book = _book(deal.shared_book_id)
        assert book.status == SharedBook.Status.TRANSFERABLE
        assert book.keeper == reader

        _rate_both(deal)
        confirm_return(_deal(deal.pk), confirmed_by=deal.responder)

        assert _deal(deal.pk).status == Deal.Status.DONE
        book = _book(deal.shared_book_id)
        assert book.status == SharedBook.Status.TRANSFERABLE
        assert book.keeper == reader

    def test_regress_full_flow(self):
        """
        開放傳遞書借出 → 到期轉回可移轉 → owner 發起回歸 → 持有者接受
        → 面交 → 互評 → 確認歸還：交易完成，書留在 owner 手上暫不開放。
        """
        deal, owner, reader = _borrowed(
            transferability=SharedBook.Transferability.TRANSFER, days=7
        )
        _overdue(deal, 7)

        rg = create_deal(owner, _book(deal.shared_book_id), Deal.DealType.REGRESS)
        assert rg.responder == reader
        accept_deal(rg)
        assert _book(deal.shared_book_id).status == SharedBook.Status.RESERVED

        complete_meeting(_deal(rg.pk))
        book = _book(deal.shared_book_id)
        assert book.status == SharedBook.Status.SUSPENDED
        assert book.keeper == owner

        _rate_both(rg)
        confirm_return(_deal(rg.pk), confirmed_by=reader)

        assert _deal(rg.pk).status == Deal.Status.DONE
        book = _book(deal.shared_book_id)
        assert book.status == SharedBook.Status.SUSPENDED
        assert book.keeper == owner

    def test_confirm_return_rejects_unrelated_book_state(self):
        """書已不在這筆交易能處理的狀態：回明確錯誤，不讓狀態機崩潰。"""
        deal, owner, reader = _borrowed(days=7)
        ex = create_exception(_book(deal.shared_book_id), reader, "")
        _rate_both(deal)

        with pytest.raises(ValidationError, match="無法確認歸還"):
            confirm_return(_deal(deal.pk), confirmed_by=owner)
        assert _deal(deal.pk).status == Deal.Status.MEETED
        assert _deal(ex.pk).status == Deal.Status.REQUESTED

    def test_old_loan_cannot_return_book_lent_again(self):
        """
        原借閱逾期後改走返還交易、書重新上架又被別人借走。
        這時對舊的借閱交易強制歸還：不能把別人正在借的書收回。
        """
        deal, owner, reader = _borrowed(days=7)
        _overdue(deal, 7)
        rs = create_deal(reader, _book(deal.shared_book_id), Deal.DealType.RESTORE)
        accept_deal(rs)
        complete_meeting(_deal(rs.pk))
        _rate_both(rs)
        confirm_return(_deal(rs.pk), confirmed_by=owner)

        reader2 = UserFactory()
        ln2 = create_deal(reader2, _book(deal.shared_book_id), Deal.DealType.LOAN)
        accept_deal(ln2)
        complete_meeting(_deal(ln2.pk))

        with days_later(8):
            with pytest.raises(ValidationError, match="不在這筆交易的借閱者手上"):
                confirm_return(_deal(deal.pk), confirmed_by=owner, force=True)

        book = _book(deal.shared_book_id)
        assert book.status == SharedBook.Status.OCCUPIED
        assert book.keeper == reader2
