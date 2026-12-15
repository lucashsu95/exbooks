"""
例外交易還原與交易鎖回歸測試。

1. EX 申請被拒絕、被自動取消時，書籍從「例外狀況」還原（跟取消一樣）
2. 到期排程上鎖：重疊執行、或跟確認歸還撞在一起，不會重複扣分或改錯書
3. 拒絕、確認面交上鎖，所有交易 service 統一鎖序（先交易後書籍）

全部從真實流程走（上架 → 申請 → 接受 → 面交 → 到期排程 …），
不手動把書籍改成中間狀態。

測試資料庫是 SQLite，select_for_update 不會真的鎖列；同時操作用
「兩邊各自拿著讀進來的舊物件先後送出」模擬（兩個分頁、兩次重疊的排程）。
修正前舊物件會照自己記得的狀態再轉換一次；修正後 service 一律在鎖住後
重讀再檢查，所以第二次會被擋下。真正的列鎖要在 MariaDB 上才看得到。
"""

from contextlib import contextmanager
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core.exceptions import ValidationError
from django.db.models.query import QuerySet
from django.utils import timezone

from accounts.models import UserProfile
from books.models import SharedBook
from books.services.book_service import list_book
from deals.models import Deal, ExchangeEvent, Notification
from deals.services import deal_service
from deals.services.deal_service import (
    accept_deal,
    cancel_deal,
    complete_meeting,
    confirm_return,
    create_deal,
    create_exception,
    decline_deal,
    process_book_due,
    resolve_exception_deal,
)
from deals.services.overdue_service import batch_process_due_books
from deals.services.rating_service import create_rating
from tests.factories import SharedBookFactory, UserFactory
from tests.helpers import meet


def _legacy_ex_deal(applicant, book):
    """
    模擬修正前從一般申請入口直接建立的 EX 交易（書沒轉例外狀況）。
    現在 create_deal 已不收 EX（#24），只能用內部實作建出這種舊資料。
    """
    return deal_service._create_deal(applicant, book, Deal.DealType.EXCEPT)


pytestmark = pytest.mark.django_db(transaction=True)


# ============================================================
# 輔助函式
# ============================================================


@contextmanager
def days_later(days):
    future = timezone.now() + timedelta(days=days)
    with patch("django.utils.timezone.now", return_value=future):
        yield


def _book(pk):
    return SharedBook.objects.get(pk=pk)


def _deal(pk):
    return Deal.objects.get(pk=pk)


def _listed_book(days=7):
    owner = UserFactory()
    book = SharedBookFactory(
        owner=owner,
        transferability=SharedBook.Transferability.RETURN,
        loan_duration_days=days,
    )
    list_book(book)
    return _book(book.pk), owner


def _borrowed(days=7):
    """上架 → reader 申請借用 → 接受 → 面交，書在 reader 手上（借閱中）。"""
    book, owner = _listed_book(days)
    reader = UserFactory()
    deal = create_deal(reader, book, Deal.DealType.LOAN)
    accept_deal(deal)
    meet(_deal(deal.pk))
    return _deal(deal.pk), _book(book.pk), owner, reader


# ============================================================
# 1. EX 拒絕／自動取消還原書籍
# ============================================================


class TestExceptionDeclineRestoresBook:
    def test_decline_restores_occupied_book(self):
        """借閱中 → 借閱者申請例外 → 書主拒絕：書回到借閱中，還在借閱者手上。"""
        _, book, owner, reader = _borrowed()
        ex = create_exception(book, reader, "封面破了")
        assert _book(book.pk).status == SharedBook.Status.EXCEPTION

        decline_deal(_deal(ex.pk))

        book = _book(book.pk)
        assert _deal(ex.pk).status == Deal.Status.CANCELLED
        assert book.status == SharedBook.Status.OCCUPIED
        assert book.keeper == reader

    def test_decline_restores_restorable_book(self):
        """逾期轉應返還 → 申請例外 → 拒絕：書回到應返還，還能走返還流程。"""
        loan, book, owner, reader = _borrowed(days=7)
        with days_later(8):
            process_book_due(_deal(loan.pk))
        assert _book(book.pk).status == SharedBook.Status.RESTORABLE

        ex = create_exception(_book(book.pk), reader)
        decline_deal(_deal(ex.pk))

        assert _book(book.pk).status == SharedBook.Status.RESTORABLE
        restore = create_deal(reader, _book(book.pk), Deal.DealType.RESTORE)
        accept_deal(restore)
        assert _deal(restore.pk).status == Deal.Status.RESPONDED

    def test_book_is_usable_again_after_decline(self):
        """拒絕後書不會卡在例外狀況：借閱者可以再申請一次例外並被處置。"""
        _, book, owner, reader = _borrowed()
        decline_deal(_deal(create_exception(book, reader).pk))

        ex2 = create_exception(_book(book.pk), reader)
        accept_deal(_deal(ex2.pk))
        meet(_deal(ex2.pk))
        resolve_exception_deal(_deal(ex2.pk), "lost")

        assert _book(book.pk).status == SharedBook.Status.LOST

    def test_decline_keeps_exception_while_another_ex_deal_is_active(self):
        """
        同一本書有兩筆 EX：A 直接建立（書沒改），B 經 create_exception（書改例外）。
        拒絕 B 時 A 還在進行中，書維持例外；再拒絕 A，書才回到借閱中。
        """
        _, book, owner, reader = _borrowed()
        ex_a = _legacy_ex_deal(reader, book)
        ex_b = create_exception(_book(book.pk), reader)

        decline_deal(_deal(ex_b.pk))
        assert _book(book.pk).status == SharedBook.Status.EXCEPTION

        decline_deal(_deal(ex_a.pk))
        assert _book(book.pk).status == SharedBook.Status.OCCUPIED

    def test_decline_of_non_exception_deal_does_not_touch_book(self):
        """一般借用申請被拒絕：書維持可移轉，不會被寫回舊狀態。"""
        book, owner = _listed_book()
        deal = create_deal(UserFactory(), book, Deal.DealType.LOAN)

        decline_deal(_deal(deal.pk))

        assert _book(book.pk).status == SharedBook.Status.TRANSFERABLE


class TestExceptionAutoCancel:
    def test_auto_cancelled_ex_does_not_undo_accepted_ex(self):
        """
        兩筆 EX，接受 A 時 B 被自動取消：書的例外狀況屬於 A，不能被 B 還原。
        之後 A 面交、處置都能完成。
        """
        _, book, owner, reader = _borrowed()
        ex_a = _legacy_ex_deal(reader, book)
        ex_b = create_exception(_book(book.pk), reader)

        accept_deal(_deal(ex_a.pk))

        assert _deal(ex_b.pk).status == Deal.Status.CANCELLED
        assert _book(book.pk).status == SharedBook.Status.EXCEPTION
        meet(_deal(ex_a.pk))
        resolve_exception_deal(_deal(ex_a.pk), "found")
        assert _deal(ex_a.pk).status == Deal.Status.DONE

    def test_auto_cancel_restores_when_no_ex_deal_is_left(self):
        """
        被自動取消的 EX 是最後一筆 EX 時，書要從例外狀況還原。
        正常流程走不到這裡（接受非 EX 時書必須是 T/R），所以直接呼叫轉換，
        確認 auto_cancel 跟拒絕、取消用的是同一套還原規則。
        """
        _, book, owner, reader = _borrowed()
        ex = create_exception(book, reader)
        ex = _deal(ex.pk)

        ex.auto_cancel()
        ex.save()

        assert _book(book.pk).status == SharedBook.Status.OCCUPIED


# ============================================================
# 2. 到期排程上鎖
# ============================================================


class TestProcessBookDueLocked:
    def test_overlapping_runs_count_overdue_once(self):
        """兩次排程重疊，都拿到同一筆交易：只記一次逾期、只寄一次通知。"""
        loan, book, owner, reader = _borrowed(days=7)
        stale_a = _deal(loan.pk)
        stale_b = _deal(loan.pk)
        stale_b.shared_book  # 先把書讀進來（狀態是借閱中）

        with days_later(8):
            process_book_due(stale_a)
            process_book_due(stale_b)

        reader.profile.refresh_from_db()
        assert reader.profile.overdue_count == 1
        assert (
            ExchangeEvent.objects.filter(
                deal=loan,
                event_type=ExchangeEvent.EventType.BOOK_OVERDUE_PROCESSED,
            ).count()
            == 1
        )
        assert (
            Notification.objects.filter(
                deal=loan,
                recipient=reader,
                notification_type=Notification.NotificationType.BOOK_OVERDUE,
            ).count()
            == 1
        )

    def test_return_confirmed_mid_run_is_not_marked_overdue(self):
        """排程讀進交易後，對方剛好確認歸還：排程不能把已歸還的書改成應返還。"""
        loan, book, owner, reader = _borrowed(days=7)
        create_rating(_deal(loan.pk), reader, 4, 4, 4)
        create_rating(_deal(loan.pk), owner, 4, 4, 4)
        stale = _deal(loan.pk)
        stale.shared_book

        confirm_return(_deal(loan.pk), owner)
        with days_later(8):
            process_book_due(stale)

        book = _book(book.pk)
        assert book.status == SharedBook.Status.TRANSFERABLE
        assert book.keeper == owner
        reader.profile.refresh_from_db()
        assert reader.profile.overdue_count == 0

    def test_batch_still_processes_due_deals(self):
        loan, book, owner, reader = _borrowed(days=7)
        with days_later(8):
            assert batch_process_due_books()["processed"] == 1
        assert _book(book.pk).status == SharedBook.Status.RESTORABLE


# ============================================================
# 3. 拒絕、確認面交上鎖；統一鎖序
# ============================================================


class TestDeclineAndMeetingLocked:
    def test_stale_decline_after_accept_is_rejected(self):
        """書主開兩個分頁：一邊接受、另一邊（舊畫面）拒絕。拒絕要被擋下。"""
        book, owner = _listed_book()
        deal = create_deal(UserFactory(), book, Deal.DealType.LOAN)
        stale = _deal(deal.pk)

        accept_deal(_deal(deal.pk))
        with pytest.raises(ValidationError):
            decline_deal(stale)

        assert _deal(deal.pk).status == Deal.Status.RESPONDED
        assert _book(book.pk).status == SharedBook.Status.RESERVED

    def test_double_complete_meeting_runs_once(self):
        """
        雙方同時按確認面交（各拿舊物件）：後拿到鎖的一方看到對方的確認，
        只轉換一次；同一方再按一次會被擋下，持有人與事件不重複。
        """
        book, owner = _listed_book()
        reader = UserFactory()
        deal = create_deal(reader, book, Deal.DealType.LOAN)
        accept_deal(deal)
        stale_a = _deal(deal.pk)
        stale_b = _deal(deal.pk)
        stale_b.shared_book

        stale_c = _deal(deal.pk)

        complete_meeting(stale_a, reader)
        complete_meeting(stale_b, owner)
        with pytest.raises(ValidationError):
            complete_meeting(stale_c, reader)

        assert _book(book.pk).keeper == reader
        assert (
            ExchangeEvent.objects.filter(
                deal=deal,
                event_type=ExchangeEvent.EventType.DEAL_MEETING_COMPLETED,
            ).count()
            == 1
        )

    def test_stale_confirm_return_rechecks_after_lock(self):
        """確認歸還在鎖住後才檢查狀態：已結案的交易用舊物件再按一次會被擋下。"""
        loan, book, owner, reader = _borrowed()
        create_rating(_deal(loan.pk), reader, 4, 4, 4)
        create_rating(_deal(loan.pk), owner, 4, 4, 4)
        stale = _deal(loan.pk)

        confirm_return(_deal(loan.pk), owner)
        with pytest.raises(ValidationError):
            confirm_return(stale, owner)


def _lock_order(call):
    """記錄 call 期間 select_for_update 依序鎖了哪些 model。"""
    locked = []
    original = QuerySet.select_for_update

    def spy(self, *args, **kwargs):
        locked.append(self.model)
        return original(self, *args, **kwargs)

    with patch.object(QuerySet, "select_for_update", spy):
        call()
    return locked


class TestLockOrder:
    """每個交易 service 都先鎖交易、再鎖書籍（借閱類的接受會先鎖申請者 profile）。"""

    def _assert_deal_then_book(self, locked):
        assert locked[:2] == [Deal, SharedBook]

    def test_accept_decline_cancel(self):
        book, owner = _listed_book()
        d1 = create_deal(UserFactory(), book, Deal.DealType.LOAN)
        d2 = create_deal(UserFactory(), book, Deal.DealType.LOAN)
        self._assert_deal_then_book(_lock_order(lambda: decline_deal(_deal(d1.pk))))
        # 借閱類的接受先鎖申請者 profile（#26 審查必修），之後才是交易 → 書籍
        locked = _lock_order(lambda: accept_deal(_deal(d2.pk)))
        assert locked[:3] == [UserProfile, Deal, SharedBook]

        book2, _ = _listed_book()
        d3 = create_deal(UserFactory(), book2, Deal.DealType.LOAN)
        self._assert_deal_then_book(_lock_order(lambda: cancel_deal(_deal(d3.pk))))

    def test_meeting_due_and_return(self):
        book, owner = _listed_book(days=7)
        reader = UserFactory()
        deal = create_deal(reader, book, Deal.DealType.LOAN)
        accept_deal(deal)
        self._assert_deal_then_book(
            _lock_order(lambda: meet(_deal(deal.pk)))
        )
        with days_later(8):
            self._assert_deal_then_book(
                _lock_order(lambda: process_book_due(_deal(deal.pk)))
            )
        create_rating(_deal(deal.pk), reader, 4, 4, 4)
        create_rating(_deal(deal.pk), owner, 4, 4, 4)
        self._assert_deal_then_book(
            _lock_order(lambda: confirm_return(_deal(deal.pk), owner))
        )

    def test_helper_is_the_single_lock_entry(self):
        """鎖序集中在 _lock_deal_and_book，避免之後有人各寫各的。"""
        book, owner = _listed_book()
        deal = create_deal(UserFactory(), book, Deal.DealType.LOAN)
        with patch.object(
            deal_service,
            "_lock_deal_and_book",
            wraps=deal_service._lock_deal_and_book,
        ) as spy:
            decline_deal(_deal(deal.pk))
        spy.assert_called_once()
