"""
交易確認矩陣回歸測試（核對報告 #4、#5）。

#4 面交要雙方都確認才算完成，不接受單方確認。
   一方一直不確認時，已回應的交易雙方任一方都可以取消，書回到交易前的狀態。
#5 傳遞交易（TF）的交出方不能用確認歸還把書從現任持有者手上抽回；
   TF 結案永遠不動書，且要等借期到了、書轉回可移轉後才能結案。

交易流程全部從真實流程走：上架 → 申請 → 接受 → 面交 → 到期排程 → 互評 → 結案。
"""

from contextlib import contextmanager
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import QuerySet
from django.urls import reverse
from django.utils import timezone
from django_fsm import can_proceed
from rest_framework.test import APIClient

from books.models import SharedBook
from books.services.book_service import list_book
from deals.models import Deal, ExchangeEvent, Notification
from deals.services.deal_service import (
    accept_deal,
    can_confirm_return,
    cancel_before_meeting,
    complete_meeting,
    confirm_return,
    create_deal,
    create_exception,
    process_book_due,
)
from deals.services.rating_service import create_rating
from tests.factories import SharedBookFactory, UserFactory
from tests.helpers import meet


pytestmark = pytest.mark.django_db(transaction=True)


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


def _rate_both(deal):
    create_rating(_deal(deal.pk), deal.applicant, 4, 4, 4)
    create_rating(_deal(deal.pk), deal.responder, 4, 4, 4)


def _accepted_loan():
    book, owner = _listed_book()
    reader = UserFactory()
    deal = create_deal(reader, book, Deal.DealType.LOAN)
    accept_deal(deal)
    return _deal(deal.pk), owner, reader


def _transferred(days=7):
    """開放傳遞書：owner 上架 → reader 申請傳遞 → owner 接受 → 雙方確認面交。"""
    book, owner = _listed_book(SharedBook.Transferability.TRANSFER, days)
    reader = UserFactory()
    deal = create_deal(reader, book, Deal.DealType.TRANSFER)
    accept_deal(deal)
    meet(deal)
    return _deal(deal.pk), owner, reader


# ============================================================
# #4 面交雙方確認
# ============================================================


class TestMeetingNeedsBothSides:
    def test_one_side_confirm_does_not_move_book(self):
        deal, owner, reader = _accepted_loan()

        deal = complete_meeting(deal, reader)

        assert deal.status == Deal.Status.RESPONDED
        assert deal.applicant_meeting_confirmed_at is not None
        assert deal.responder_meeting_confirmed_at is None
        book = _book(deal.shared_book_id)
        assert book.keeper == owner
        assert book.status == SharedBook.Status.RESERVED
        assert ExchangeEvent.objects.filter(
            deal=deal,
            event_type=ExchangeEvent.EventType.DEAL_MEETING_CONFIRMED,
            actor=reader,
        ).exists()
        assert Notification.objects.filter(
            recipient=owner, deal=deal, title="對方已確認面交，請您也確認"
        ).exists()

    @pytest.mark.parametrize("first", ["applicant", "responder"])
    def test_both_sides_confirm_completes_meeting(self, first):
        deal, owner, reader = _accepted_loan()
        order = [reader, owner] if first == "applicant" else [owner, reader]

        complete_meeting(_deal(deal.pk), order[0])
        deal = complete_meeting(_deal(deal.pk), order[1])

        assert deal.status == Deal.Status.MEETED
        book = _book(deal.shared_book_id)
        assert book.keeper == reader
        assert book.status == SharedBook.Status.OCCUPIED
        event = ExchangeEvent.objects.get(
            deal=deal, event_type=ExchangeEvent.EventType.DEAL_MEETING_COMPLETED
        )
        assert event.actor == order[1]

    def test_same_side_cannot_confirm_twice(self):
        deal, owner, reader = _accepted_loan()
        complete_meeting(deal, reader)

        with pytest.raises(ValidationError, match="等對方確認"):
            complete_meeting(_deal(deal.pk), reader)
        assert _deal(deal.pk).status == Deal.Status.RESPONDED

    def test_outsider_cannot_confirm(self):
        deal, owner, reader = _accepted_loan()
        with pytest.raises(PermissionDenied):
            complete_meeting(deal, UserFactory())
        assert _deal(deal.pk).applicant_meeting_confirmed_at is None

    def test_model_transition_refuses_one_sided_meeting(self):
        """就算繞過 service 直接呼叫狀態轉換，只有一方確認也轉不過去。"""
        deal, owner, reader = _accepted_loan()
        complete_meeting(deal, reader)
        assert not can_proceed(_deal(deal.pk).complete_meeting)

    def test_restore_meeting_needs_both_sides(self):
        """返還交易：持有者單方確認不會把書算成已還給 owner。"""
        book, owner = _listed_book()
        reader = UserFactory()
        ln = create_deal(reader, book, Deal.DealType.LOAN)
        accept_deal(ln)
        meet(ln)
        with days_later(8):
            process_book_due(_deal(ln.pk))
        rs = create_deal(reader, _book(book.pk), Deal.DealType.RESTORE)
        accept_deal(rs)

        complete_meeting(_deal(rs.pk), reader)
        assert _deal(rs.pk).status == Deal.Status.RESPONDED
        assert _book(book.pk).keeper == reader

        complete_meeting(_deal(rs.pk), owner)
        assert _deal(rs.pk).status == Deal.Status.MEETED
        assert _book(book.pk).keeper == owner

    def test_web_one_side_then_other(self, client):
        deal, owner, reader = _accepted_loan()
        url = reverse("deals:complete", kwargs={"pk": deal.pk})
        detail = reverse("deals:detail", kwargs={"pk": deal.pk})

        client.force_login(reader)
        client.post(url)
        assert _deal(deal.pk).status == Deal.Status.RESPONDED
        page = client.get(detail).content.decode()
        assert "您已確認面交，等對方也確認後面交才算完成" in page

        client.force_login(owner)
        page = client.get(detail).content.decode()
        assert "對方已確認面交，您確認後面交即完成" in page
        client.post(url)
        assert _deal(deal.pk).status == Deal.Status.MEETED


# ============================================================
# #4 面交卡住時的出口：已回應的交易雙方都能取消
# ============================================================


class TestCancelBeforeMeeting:
    @pytest.mark.parametrize("who", ["applicant", "responder"])
    def test_either_side_cancels_loan_and_book_is_relisted(self, who):
        deal, owner, reader = _accepted_loan()
        complete_meeting(deal, owner)  # owner 說面交了，reader 一直不按
        actor = reader if who == "applicant" else owner

        deal = cancel_before_meeting(_deal(deal.pk), actor)

        assert deal.status == Deal.Status.CANCELLED
        book = _book(deal.shared_book_id)
        assert book.status == SharedBook.Status.TRANSFERABLE
        assert book.keeper == owner
        assert ExchangeEvent.objects.filter(
            deal=deal,
            event_type=ExchangeEvent.EventType.DEAL_CANCELLED_BEFORE_MEETING,
            actor=actor,
        ).exists()
        other = owner if actor == reader else reader
        assert Notification.objects.filter(
            recipient=other, deal=deal, notification_type="DEAL_CANCELLED"
        ).exists()

        # 書可以再被借（沒有變成新死路）
        again = create_deal(UserFactory(), book, Deal.DealType.LOAN)
        accept_deal(again)
        assert _book(book.pk).status == SharedBook.Status.RESERVED

    def test_transfer_cancel_keeps_book_with_giver(self):
        tf1, owner, reader1 = _transferred(days=7)
        with days_later(8):
            process_book_due(_deal(tf1.pk))
        reader2 = UserFactory()
        tf2 = create_deal(reader2, _book(tf1.shared_book_id), Deal.DealType.TRANSFER)
        accept_deal(tf2)

        cancel_before_meeting(_deal(tf2.pk), reader2)

        book = _book(tf1.shared_book_id)
        assert book.status == SharedBook.Status.TRANSFERABLE
        assert book.keeper == reader1

    def test_restore_cancel_keeps_book_restorable(self):
        book, owner = _listed_book()
        reader = UserFactory()
        ln = create_deal(reader, book, Deal.DealType.LOAN)
        accept_deal(ln)
        meet(ln)
        with days_later(8):
            process_book_due(_deal(ln.pk))
        rs = create_deal(reader, _book(book.pk), Deal.DealType.RESTORE)
        accept_deal(rs)

        cancel_before_meeting(_deal(rs.pk), owner)

        b = _book(book.pk)
        assert b.status == SharedBook.Status.RESTORABLE
        assert b.keeper == reader
        # 持有者可以重新發起返還
        rs2 = create_deal(reader, b, Deal.DealType.RESTORE)
        accept_deal(rs2)
        meet(rs2)
        assert _book(book.pk).keeper == owner

    def test_exception_cancel_restores_book(self):
        book, owner = _listed_book()
        reader = UserFactory()
        ln = create_deal(reader, book, Deal.DealType.LOAN)
        accept_deal(ln)
        meet(ln)
        ex = create_exception(_book(book.pk), reader, "書弄丟了")
        accept_deal(ex)
        assert _book(book.pk).status == SharedBook.Status.EXCEPTION

        cancel_before_meeting(_deal(ex.pk), reader)

        b = _book(book.pk)
        assert b.status == SharedBook.Status.OCCUPIED
        assert b.keeper == reader

    def test_cannot_cancel_after_meeting(self):
        deal, owner, reader = _accepted_loan()
        meet(deal)
        with pytest.raises(ValidationError, match="還沒完成面交"):
            cancel_before_meeting(_deal(deal.pk), reader)
        assert _book(deal.shared_book_id).keeper == reader

    def test_requested_deal_uses_normal_cancel(self):
        book, owner = _listed_book()
        deal = create_deal(UserFactory(), book, Deal.DealType.LOAN)
        with pytest.raises(ValidationError, match="已回應"):
            cancel_before_meeting(deal, owner)
        assert _deal(deal.pk).status == Deal.Status.REQUESTED

    def test_outsider_cannot_cancel(self):
        deal, owner, reader = _accepted_loan()
        with pytest.raises(PermissionDenied):
            cancel_before_meeting(deal, UserFactory())
        assert _deal(deal.pk).status == Deal.Status.RESPONDED

    def test_locks_deal_then_book(self):
        deal, owner, reader = _accepted_loan()
        locked = []
        original = QuerySet.select_for_update

        def spy(self, *args, **kwargs):
            locked.append(self.model)
            return original(self, *args, **kwargs)

        with patch.object(QuerySet, "select_for_update", spy):
            cancel_before_meeting(_deal(deal.pk), reader)
        assert locked[:2] == [Deal, SharedBook]

    def test_web_cancel(self, client):
        deal, owner, reader = _accepted_loan()
        client.force_login(reader)
        page = client.get(reverse("deals:detail", kwargs={"pk": deal.pk})).content.decode()
        assert "面交沒有完成，取消交易" in page

        client.post(reverse("deals:cancel_before_meeting", kwargs={"pk": deal.pk}))

        assert _deal(deal.pk).status == Deal.Status.CANCELLED
        assert _book(deal.shared_book_id).status == SharedBook.Status.TRANSFERABLE

    def test_web_outsider_gets_404(self, client):
        deal, owner, reader = _accepted_loan()
        client.force_login(UserFactory())
        res = client.post(reverse("deals:cancel_before_meeting", kwargs={"pk": deal.pk}))
        assert res.status_code == 404
        assert _deal(deal.pk).status == Deal.Status.RESPONDED

    def test_api_cancel(self):
        deal, owner, reader = _accepted_loan()
        api = APIClient()
        api.force_authenticate(owner)
        res = api.post(
            reverse("deals:deal-cancel-before-meeting", kwargs={"pk": deal.pk})
        )
        assert res.status_code == 200
        assert _deal(deal.pk).status == Deal.Status.CANCELLED


# ============================================================
# #5 確認歸還依交易類別決定；傳遞交易不能抽書
# ============================================================


class TestTransferCannotPullBook:
    def test_giver_cannot_pull_book_back_during_loan(self):
        deal, owner, reader = _transferred()
        _rate_both(deal)

        with pytest.raises(ValidationError, match="借期到了"):
            confirm_return(_deal(deal.pk), confirmed_by=owner)

        assert _deal(deal.pk).status == Deal.Status.MEETED
        book = _book(deal.shared_book_id)
        assert book.keeper == reader
        assert book.status == SharedBook.Status.OCCUPIED

    def test_holder_cannot_close_during_loan_either(self):
        """借期內結案會讓到期排程跳過這筆，書永遠停在借閱中，所以也擋。"""
        deal, owner, reader = _transferred()
        _rate_both(deal)

        with pytest.raises(ValidationError, match="借期到了"):
            confirm_return(_deal(deal.pk), confirmed_by=reader)
        assert _deal(deal.pk).status == Deal.Status.MEETED

    @pytest.mark.parametrize("closer", ["applicant", "responder"])
    def test_close_after_due_does_not_move_book(self, closer):
        deal, owner, reader = _transferred(days=7)
        with days_later(8):
            process_book_due(_deal(deal.pk))
        _rate_both(deal)

        who = reader if closer == "applicant" else owner
        confirm_return(_deal(deal.pk), confirmed_by=who)

        assert _deal(deal.pk).status == Deal.Status.DONE
        book = _book(deal.shared_book_id)
        assert book.keeper == reader
        assert book.status == SharedBook.Status.TRANSFERABLE

    def test_chain_next_giver_cannot_pull_from_next_holder(self):
        """
        傳遞鏈：reader1 到期後傳給 reader2。reader1（第二筆的交出方）
        不能抽回；第一筆舊交易結案也不動 reader2 手上的書。
        """
        tf1, owner, reader1 = _transferred(days=7)
        with days_later(8):
            process_book_due(_deal(tf1.pk))

        reader2 = UserFactory()
        tf2 = create_deal(reader2, _book(tf1.shared_book_id), Deal.DealType.TRANSFER)
        assert tf2.responder == reader1
        accept_deal(tf2)
        meet(tf2)
        _rate_both(tf2)

        with pytest.raises(ValidationError, match="借期到了"):
            confirm_return(_deal(tf2.pk), confirmed_by=reader1)

        _rate_both(tf1)
        confirm_return(_deal(tf1.pk), confirmed_by=owner)
        assert _deal(tf1.pk).status == Deal.Status.DONE

        book = _book(tf1.shared_book_id)
        assert book.keeper == reader2
        assert book.status == SharedBook.Status.OCCUPIED

    def test_web_post_cannot_pull_book(self, client):
        deal, owner, reader = _transferred()
        _rate_both(deal)

        client.force_login(owner)
        client.post(reverse("deals:confirm_return", kwargs={"pk": deal.pk}))

        assert _deal(deal.pk).status == Deal.Status.MEETED
        assert _book(deal.shared_book_id).keeper == reader

    def test_close_button_only_after_due(self, client):
        deal, owner, reader = _transferred(days=7)
        _rate_both(deal)
        detail = reverse("deals:detail", kwargs={"pk": deal.pk})
        client.force_login(reader)

        assert ">結案<" not in client.get(detail).content.decode().replace(" ", "").replace("\n", "")

        with days_later(8):
            process_book_due(_deal(deal.pk))
        page = client.get(detail).content.decode().replace(" ", "").replace("\n", "")
        assert ">結案<" in page


class TestConfirmReturnMatrix:
    def test_loan_only_owner(self):
        deal, owner, reader = _accepted_loan()
        meet(deal)
        deal = _deal(deal.pk)
        assert can_confirm_return(deal, owner)
        assert not can_confirm_return(deal, reader)

    def test_transfer_either_party(self):
        deal, owner, reader = _transferred()
        assert can_confirm_return(deal, owner)
        assert can_confirm_return(deal, reader)
        assert not can_confirm_return(deal, UserFactory())

    def test_exception_not_via_confirm_return(self):
        book, owner = _listed_book()
        reader = UserFactory()
        ln = create_deal(reader, book, Deal.DealType.LOAN)
        accept_deal(ln)
        meet(ln)
        ex = create_exception(_book(book.pk), reader, "書弄丟了")
        accept_deal(ex)
        meet(ex)
        _rate_both(ex)

        assert not can_confirm_return(_deal(ex.pk), owner)
        assert not can_confirm_return(_deal(ex.pk), reader)
        with pytest.raises(ValidationError, match="例外處理"):
            confirm_return(_deal(ex.pk), confirmed_by=owner)
        assert _deal(ex.pk).status == Deal.Status.MEETED
