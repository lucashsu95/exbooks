# pyright: reportAttributeAccessIssue=false, reportCallIssue=false

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone

from books.models import SharedBook
from deals.models import Deal, DealMessage, Notification
from deals.services.deal_service import (
    _create_deal,
    accept_deal,
    cancel_deal,
    complete_meeting,
    confirm_return,
    create_deal,
    decline_deal,
    process_book_due,
)
from deals.services import rating_service
from deals.services.rating_service import create_rating
from tests.factories import (
    BookSetFactory,
    DealFactory,
    SharedBookFactory,
    UserFactory,
)
from tests.helpers import meet


pytestmark = pytest.mark.django_db(transaction=True)


# ============================================================
# create_deal — BR-3, BR-4, BR-5, BR-6, BR-7, BR-10
# ============================================================
class TestCreateDeal:
    # --- Happy paths ---

    def test_loan_success(self):
        """LN: RETURN 流通性 + T 狀態 → 成功建立"""
        owner = UserFactory()
        applicant = UserFactory()
        book = SharedBookFactory(
            owner=owner,
            status="T",
            transferability="RETURN",
            loan_duration_days=30,
        )
        deal = create_deal(applicant, book, Deal.DealType.LOAN)
        assert deal.deal_type == Deal.DealType.LOAN
        assert deal.status == Deal.Status.REQUESTED
        assert deal.applicant == applicant
        assert deal.responder == owner  # LN → Owner
        assert deal.previous_book_status == "T"
        assert deal.due_date == timezone.now().date() + timedelta(days=30)

    def test_loan_with_note_success(self):
        """建立交易時填寫備註 → 成功建立並存為 DealMessage"""
        owner = UserFactory()
        applicant = UserFactory()
        book = SharedBookFactory(
            owner=owner,
            status="T",
            transferability="RETURN",
        )
        note_content = "我想在捷運站面交"
        deal = create_deal(applicant, book, Deal.DealType.LOAN, note=note_content)

        assert deal.messages.count() == 1
        message = deal.messages.first()
        assert message.sender == applicant
        assert message.content == note_content

    def test_transfer_success(self):
        """TF: TRANSFER 流通性 + T 狀態 → responder 為 Keeper"""
        owner = UserFactory()
        applicant = UserFactory()
        book = SharedBookFactory(
            owner=owner,
            status="T",
            transferability="TRANSFER",
        )
        deal = create_deal(applicant, book, Deal.DealType.TRANSFER)
        assert deal.deal_type == Deal.DealType.TRANSFER
        assert deal.responder == book.keeper

    def test_restore_success(self):
        """RS: RETURN 流通性 + R 狀態 → applicant 必須是 Keeper（F-7），responder 為 Owner"""
        owner = UserFactory()
        keeper = UserFactory()
        book = SharedBookFactory(
            owner=owner,
            keeper=keeper,
            status="R",
            transferability="RETURN",
        )
        deal = create_deal(keeper, book, Deal.DealType.RESTORE)
        assert deal.deal_type == Deal.DealType.RESTORE
        assert deal.applicant == keeper
        assert deal.responder == owner
        assert deal.due_date is None  # RS 不設到期日

    def test_regress_success(self):
        """RG: Owner 發起, responder=Keeper"""
        keeper = UserFactory()
        owner = UserFactory()
        book = SharedBookFactory(
            owner=owner,
            keeper=keeper,
            status="T",
            transferability="TRANSFER",
        )
        deal = create_deal(owner, book, Deal.DealType.REGRESS)
        assert deal.responder == keeper

    @pytest.mark.parametrize("status", ["T", "O", "R"])
    def test_except_valid_statuses(self, status):
        """EX: T/O/R 皆可（申請者為持有者；持有者不是 owner 本人）"""
        book = SharedBookFactory(status=status, keeper=UserFactory())
        deal = _create_deal(book.keeper, book, Deal.DealType.EXCEPT)
        assert deal.deal_type == Deal.DealType.EXCEPT

    # --- BR-3: LN/RS 僅適用 RETURN ---

    def test_br3_loan_requires_return(self):
        applicant = UserFactory()
        book = SharedBookFactory(status="T", transferability="TRANSFER")
        with pytest.raises(ValidationError, match="閱畢即還"):
            create_deal(applicant, book, Deal.DealType.LOAN)

    def test_br3_restore_requires_return(self):
        book = SharedBookFactory(
            status="R", transferability="TRANSFER", keeper=UserFactory()
        )
        with pytest.raises(ValidationError, match="閱畢即還"):
            create_deal(book.keeper, book, Deal.DealType.RESTORE)

    # --- BR-4: TF/RG 僅適用 TRANSFER ---

    def test_br4_transfer_requires_transfer(self):
        applicant = UserFactory()
        book = SharedBookFactory(status="T", transferability="RETURN")
        with pytest.raises(ValidationError, match="開放傳遞"):
            create_deal(applicant, book, Deal.DealType.TRANSFER)

    def test_br4_regress_requires_transfer(self):
        owner = UserFactory()
        book = SharedBookFactory(
            owner=owner, keeper=UserFactory(), status="T", transferability="RETURN"
        )
        with pytest.raises(ValidationError, match="開放傳遞"):
            create_deal(owner, book, Deal.DealType.REGRESS)

    # --- BR-5: LN/TF 需書籍狀態 T ---

    def test_br5_loan_requires_transferable(self):
        applicant = UserFactory()
        book = SharedBookFactory(status="S", transferability="RETURN")
        with pytest.raises(ValidationError, match="可移轉"):
            create_deal(applicant, book, Deal.DealType.LOAN)

    def test_br5_transfer_requires_transferable(self):
        applicant = UserFactory()
        book = SharedBookFactory(status="S", transferability="TRANSFER")
        with pytest.raises(ValidationError, match="可移轉"):
            create_deal(applicant, book, Deal.DealType.TRANSFER)

    # --- BR-6: RS 需書籍狀態 R ---

    def test_br6_restore_requires_restorable(self):
        book = SharedBookFactory(
            status="T", transferability="RETURN", keeper=UserFactory()
        )
        with pytest.raises(ValidationError, match="應返還"):
            create_deal(book.keeper, book, Deal.DealType.RESTORE)

    # --- BR-7: 套書完整性 ---

    def test_br7_book_set_incomplete_raises(self):
        applicant = UserFactory()
        owner = UserFactory()
        book_set = BookSetFactory(owner=owner)
        book1 = SharedBookFactory(
            owner=owner,
            status="T",
            transferability="RETURN",
            book_set=book_set,
        )
        SharedBookFactory(
            owner=owner,
            status="S",
            transferability="RETURN",
            book_set=book_set,
        )
        with pytest.raises(ValidationError, match="無法借出"):
            create_deal(applicant, book1, Deal.DealType.LOAN)

    # --- BR-10: 不能借閱自己的書 ---

    def test_br10_owner_cannot_borrow_own(self):
        owner = UserFactory()
        book = SharedBookFactory(owner=owner, status="T", transferability="RETURN")
        with pytest.raises(ValidationError, match="自己"):
            create_deal(owner, book, Deal.DealType.LOAN)

    def test_br10_keeper_cannot_borrow_kept(self):
        keeper = UserFactory()
        book = SharedBookFactory(keeper=keeper, status="T", transferability="RETURN")
        with pytest.raises(ValidationError, match="自己"):
            create_deal(keeper, book, Deal.DealType.LOAN)

    def test_br10_regress_exempt(self):
        """RG 不受 BR-10 限制（Owner 可對自己的書發起）"""
        owner = UserFactory()
        keeper = UserFactory()
        book = SharedBookFactory(
            owner=owner,
            keeper=keeper,
            status="T",
            transferability="TRANSFER",
        )
        deal = create_deal(owner, book, Deal.DealType.REGRESS)
        assert deal.applicant == owner

    # --- F-7: 每類型 applicant 身分（RG→Owner、RS→Keeper、EX→Keeper、LG/TF→第三人）---

    def test_f7_regress_requires_owner(self):
        """RG: 只有 Owner 可發起；Keeper 與第三方皆拒絕。"""
        owner = UserFactory()
        keeper = UserFactory()
        book = SharedBookFactory(
            owner=owner,
            keeper=keeper,
            status="T",
            transferability="TRANSFER",
        )
        with pytest.raises(PermissionDenied, match="擁有者"):
            create_deal(keeper, book, Deal.DealType.REGRESS)
        with pytest.raises(PermissionDenied, match="擁有者"):
            create_deal(UserFactory(), book, Deal.DealType.REGRESS)

    def test_f7_restore_requires_keeper(self):
        """RS: 只有 Keeper 可發起；Owner 與第三方皆拒絕。"""
        owner = UserFactory()
        keeper = UserFactory()
        book = SharedBookFactory(
            owner=owner,
            keeper=keeper,
            status="R",
            transferability="RETURN",
        )
        with pytest.raises(PermissionDenied, match="持有者"):
            create_deal(owner, book, Deal.DealType.RESTORE)
        with pytest.raises(PermissionDenied, match="持有者"):
            create_deal(UserFactory(), book, Deal.DealType.RESTORE)

    def test_f7_loan_transfer_third_party_only(self):
        """LG/TF: Owner 與 Keeper 不可發起（BR-10），第三人可以。"""
        owner = UserFactory()
        keeper = UserFactory()
        book = SharedBookFactory(
            owner=owner,
            keeper=keeper,
            status="T",
            transferability="RETURN",
        )
        with pytest.raises(ValidationError, match="自己"):
            create_deal(owner, book, Deal.DealType.LOAN)
        with pytest.raises(ValidationError, match="自己"):
            create_deal(keeper, book, Deal.DealType.LOAN)
        deal = create_deal(UserFactory(), book, Deal.DealType.LOAN)
        assert deal.deal_type == Deal.DealType.LOAN

    def test_min_trust_level_rejects_low_trust_applicant(self):
        """申請者信用等級低於書籍門檻時，應拒絕建立交易。"""
        owner = UserFactory()
        applicant = UserFactory()
        # 預設 trust_level 為 0
        book = SharedBookFactory(
            owner=owner,
            status="T",
            transferability="RETURN",
            min_trust_level=2,
        )

        with pytest.raises(ValidationError, match="信用等級不足"):
            create_deal(applicant, book, Deal.DealType.LOAN)

    def test_min_trust_level_allows_when_requirement_met(self):
        """申請者信用等級達標時，允許建立交易。"""
        from django.contrib.auth.models import Group

        owner = UserFactory()
        applicant = UserFactory()
        # 建立交易邏輯檢查的是 Group
        lv2_group, _ = Group.objects.get_or_create(name="trust_lv2")
        applicant.groups.add(lv2_group)

        book = SharedBookFactory(
            owner=owner,
            status="T",
            transferability="RETURN",
            min_trust_level=2,
        )

        deal = create_deal(applicant, book, Deal.DealType.LOAN)
        assert deal.status == Deal.Status.REQUESTED

    # --- 借閱天數邊界（port from 已刪除的 test_deal_creation_service.py）---

    def test_loan_duration_exceeds_trust_max_days_rejected(self):
        """借閱天數超過申請者信用等級上限時，應拒絕建立交易。

        Ported from test_validate_invalid_loan_duration（天數太長 case）。
        注意：現行 deal_service 沒有固定 MIN/MAX 常數，上限改由
        get_borrowing_limits(trust_level) 決定（trust_lv0 → 30 天）。
        """
        owner = UserFactory()
        applicant = UserFactory()  # 無 trust_lv* group → trust level 0
        book = SharedBookFactory(
            owner=owner,
            status="T",
            transferability="RETURN",
        )
        with pytest.raises(ValidationError, match="最長只能借閱"):
            create_deal(
                applicant, book, Deal.DealType.LOAN, loan_duration_days=100
            )

    def test_loan_duration_uses_book_default_when_not_specified(self):
        """未指定借閱天數時，回退到書籍預設天數計算到期日。

        Ported from test_validate_invalid_loan_duration（None case），
        但斷言改為現行行為：live deal_service 對 None 不拋錯，
        而是回退 shared_book.loan_duration_days。
        """
        owner = UserFactory()
        applicant = UserFactory()
        book = SharedBookFactory(
            owner=owner,
            status="T",
            transferability="RETURN",
            loan_duration_days=21,
        )
        deal = create_deal(applicant, book, Deal.DealType.LOAN, loan_duration_days=None)
        assert deal.due_date == timezone.now().date() + timedelta(days=21)

    @pytest.mark.xfail(
        strict=True,
        reason=(
            "Dead DealCreationService enforced BORROWING_DAYS_MIN=7; "
            "live deal_service has NO minimum, only a trust-level-based maximum. "
            "If a minimum is re-introduced, un-xfail and assert the live rule."
        ),
    )
    def test_loan_duration_below_dead_module_min_rejected(self):
        """Ported from test_validate_invalid_loan_duration（天數太短 case）。

        已知分歧：已刪除的 DealCreationService 要求 7 <= 天數 <= 30；
        現行 deal_service 不檢查下限（僅檢查信用等級天數上限），
        loan_duration_days=5 可以成功建立。此測試記錄該分歧。
        """
        owner = UserFactory()
        applicant = UserFactory()
        book = SharedBookFactory(
            owner=owner,
            status="T",
            transferability="RETURN",
        )
        with pytest.raises(ValidationError):
            create_deal(applicant, book, Deal.DealType.LOAN, loan_duration_days=5)

    def test_book_set_argument_validated(self):
        """Ported from test_validate_book_set_compatibility。

        caller 傳入的 book_set 必須等於 shared_book.book_set，否則拒絕
        （防止 mass-assignment 把交易掛到別人的套書）。
        """
        owner = UserFactory()
        applicant = UserFactory()
        book_set = BookSetFactory(owner=owner)
        # Case 1: 書籍不屬於套書，但提供了套書參數 → 拒絕
        non_set_book = SharedBookFactory(
            owner=owner,
            status="T",
            transferability="RETURN",
            book_set=None,
        )
        with pytest.raises(ValidationError):
            create_deal(
                applicant,
                non_set_book,
                Deal.DealType.LOAN,
                loan_duration_days=30,
                book_set=book_set,
            )
        # Case 2: EX 交易（keeper 發起）帶不符的套書參數 → 拒絕
        with pytest.raises(ValidationError):
            _create_deal(
                non_set_book.keeper,
                non_set_book,
                Deal.DealType.EXCEPT,
                book_set=book_set,
            )

    # --- EX 狀態限制 ---

    @pytest.mark.parametrize("status", ["S", "V", "E", "L", "D"])
    def test_except_invalid_statuses_raise(self, status):
        book = SharedBookFactory(status=status)
        with pytest.raises(ValidationError):
            _create_deal(book.keeper, book, Deal.DealType.EXCEPT)

    def test_except_requires_keeper_applicant(self):
        """EX: 只有持有者可申請；Owner（非持有者）與第三方皆拒絕。"""
        owner = UserFactory()
        keeper = UserFactory()
        book = SharedBookFactory(owner=owner, keeper=keeper, status="O")
        with pytest.raises(PermissionDenied, match="只有持有者"):
            _create_deal(owner, book, Deal.DealType.EXCEPT)
        with pytest.raises(PermissionDenied, match="只有持有者"):
            _create_deal(UserFactory(), book, Deal.DealType.EXCEPT)

    # --- 通知 ---

    def test_notification_sent_to_responder(self):
        applicant = UserFactory()
        book = SharedBookFactory(status="T", transferability="RETURN")
        create_deal(applicant, book, Deal.DealType.LOAN)
        assert Notification.objects.filter(
            recipient=book.owner,
            notification_type="DEAL_REQUESTED",
        ).exists()

    # --- 原子性（F-2）---

    def test_rollback_leaves_no_partial_state(self):
        """create_deal 中途失敗整體回滾：無半成品 deal/備註、通知不外發。"""
        applicant = UserFactory()
        book = SharedBookFactory(status="T", transferability="RETURN")
        with (
            patch(
                "deals.services.deal_service.record_exchange_event",
                side_effect=RuntimeError("event boom"),
            ),
            patch("deals.tasks.send_push_notification_task") as mock_push,
            patch("deals.tasks.send_email_notification_task") as mock_email,
        ):
            with pytest.raises(RuntimeError):
                create_deal(applicant, book, Deal.DealType.LOAN, note="備註")
        assert not Deal.objects.exists()
        assert not DealMessage.objects.exists()
        assert not Notification.objects.exists()
        mock_push.delay.assert_not_called()
        mock_email.delay.assert_not_called()

    def test_notification_deferred_until_commit(self):
        """通知經 on_commit 派發：atomic block commit 前任務未派發，commit 後才派發。"""
        applicant = UserFactory()
        book = SharedBookFactory(status="T", transferability="RETURN")
        with (
            patch("deals.tasks.send_push_notification_task") as mock_push,
            patch("deals.tasks.send_email_notification_task") as mock_email,
        ):
            with transaction.atomic():
                create_deal(applicant, book, Deal.DealType.LOAN)
                assert mock_push.delay.call_count == 0
                assert mock_email.delay.call_count == 0
            assert mock_push.delay.call_count == 1
            assert mock_email.delay.call_count == 1


# ============================================================
# accept_deal — BR-15
# ============================================================
class TestAcceptDeal:
    def test_status_transition(self):
        """Q → P, 書籍 → V"""
        book = SharedBookFactory(status="T", transferability="RETURN")
        deal = DealFactory(shared_book=book, status="Q")
        accept_deal(deal)
        deal.refresh_from_db()
        book.refresh_from_db()
        assert deal.status == Deal.Status.RESPONDED
        assert book.status == SharedBook.Status.RESERVED

    def test_non_requested_raises(self):
        deal = DealFactory(status="P")
        with pytest.raises(ValidationError, match="已請求"):
            accept_deal(deal)

    def test_br15_auto_cancel_others(self):
        """接受後同書其餘 Q 申請自動取消"""
        book = SharedBookFactory(status="T", transferability="RETURN")
        deal1 = DealFactory(shared_book=book, status="Q")
        deal2 = DealFactory(shared_book=book, status="Q")
        deal3 = DealFactory(shared_book=book, status="Q")
        accept_deal(deal1)
        deal2.refresh_from_db()
        deal3.refresh_from_db()
        assert deal2.status == Deal.Status.CANCELLED
        assert deal3.status == Deal.Status.CANCELLED

    def test_br15_cancelled_deals_notified(self):
        """被自動取消的申請者收到通知"""
        book = SharedBookFactory(status="T", transferability="RETURN")
        deal1 = DealFactory(shared_book=book, status="Q")
        deal2 = DealFactory(shared_book=book, status="Q")
        accept_deal(deal1)
        assert Notification.objects.filter(
            recipient=deal2.applicant,
            notification_type="DEAL_CANCELLED",
        ).exists()

    def test_notification_sent_to_applicant(self):
        book = SharedBookFactory(status="T", transferability="RETURN")
        deal = DealFactory(shared_book=book, status="Q")
        accept_deal(deal)
        assert Notification.objects.filter(
            recipient=deal.applicant,
            notification_type="DEAL_RESPONDED",
        ).exists()


# ============================================================
# decline_deal
# ============================================================
class TestDeclineDeal:
    def test_status_transition(self):
        deal = DealFactory(status="Q")
        decline_deal(deal)
        deal.refresh_from_db()
        assert deal.status == Deal.Status.CANCELLED

    def test_non_requested_raises(self):
        deal = DealFactory(status="P")
        with pytest.raises(ValidationError, match="已請求"):
            decline_deal(deal)

    def test_notification_sent_to_applicant(self):
        deal = DealFactory(status="Q")
        decline_deal(deal)
        assert Notification.objects.filter(
            recipient=deal.applicant,
            notification_type="DEAL_CANCELLED",
        ).exists()


# ============================================================
# cancel_deal — BR-13, BR-14
# ============================================================
class TestCancelDeal:
    def test_br13_cancel_from_requested(self):
        deal = DealFactory(status="Q")
        cancel_deal(deal)
        deal.refresh_from_db()
        assert deal.status == Deal.Status.CANCELLED

    def test_non_requested_raises(self):
        deal = DealFactory(status="P")
        with pytest.raises(ValidationError, match="已請求"):
            cancel_deal(deal)

    def test_br14_cancel_loan_keeps_book_status(self):
        """取消借用申請不動書籍狀態（建立申請時本來就沒改書）"""
        book = SharedBookFactory(status="T", transferability="RETURN")
        deal = create_deal(UserFactory(), book, Deal.DealType.LOAN)
        cancel_deal(deal)
        book.refresh_from_db()
        assert book.status == "T"

    def test_br14_cancel_exception_restores_book_status(self):
        """取消例外申請：書從例外狀況回到申請前狀態"""
        from deals.services.deal_service import create_exception

        book = SharedBookFactory(
            status="T", transferability="TRANSFER", keeper=UserFactory()
        )
        deal = create_exception(book, book.keeper, "找不到書")
        book.refresh_from_db()
        assert book.status == "E"
        cancel_deal(deal)
        book.refresh_from_db()
        assert book.status == "T"

    def test_notification_sent_to_responder(self):
        deal = DealFactory(status="Q")
        cancel_deal(deal)
        assert Notification.objects.filter(
            recipient=deal.responder,
            notification_type="DEAL_CANCELLED",
        ).exists()


# ============================================================
# complete_meeting — BR-8
# ============================================================
class TestCompleteMeeting:
    def test_loan_meeting(self):
        """LN: P→M, keeper→applicant, book→O, 到期日重算"""
        owner = UserFactory()
        applicant = UserFactory()
        book = SharedBookFactory(
            owner=owner,
            keeper=owner,
            status="V",
            transferability="RETURN",
            loan_duration_days=30,
        )
        deal = DealFactory(
            shared_book=book,
            deal_type="LN",
            status="P",
            applicant=applicant,
            responder=owner,
        )
        meet(deal)
        deal.refresh_from_db()
        book.refresh_from_db()
        assert deal.status == Deal.Status.MEETED
        assert book.keeper == applicant
        assert book.status == SharedBook.Status.OCCUPIED
        assert deal.due_date == timezone.now().date() + timedelta(days=30)

    def test_transfer_meeting(self):
        """TF: keeper→applicant, book→O"""
        owner = UserFactory()
        applicant = UserFactory()
        book = SharedBookFactory(
            owner=owner,
            keeper=owner,
            status="V",
            transferability="TRANSFER",
            loan_duration_days=30,
        )
        deal = DealFactory(
            shared_book=book,
            deal_type="TF",
            status="P",
            applicant=applicant,
            responder=owner,
        )
        meet(deal)
        book.refresh_from_db()
        assert book.keeper == applicant
        assert book.status == SharedBook.Status.OCCUPIED

    def test_restore_meeting(self):
        """RS: keeper→owner, book R→S（接受返還申請時書維持應返還）"""
        owner = UserFactory()
        applicant = UserFactory()
        book = SharedBookFactory(
            owner=owner,
            keeper=applicant,
            status="R",
            transferability="RETURN",
        )
        deal = DealFactory(
            shared_book=book,
            deal_type="RS",
            status="P",
            applicant=applicant,
            responder=owner,
        )
        meet(deal)
        book.refresh_from_db()
        assert book.keeper == owner
        assert book.status == SharedBook.Status.SUSPENDED

    def test_non_responded_raises(self):
        deal = DealFactory(status="Q")
        with pytest.raises(ValidationError, match="已回應"):
            complete_meeting(deal, deal.applicant)

    def test_notification_both_parties(self):
        owner = UserFactory()
        applicant = UserFactory()
        book = SharedBookFactory(
            owner=owner,
            keeper=owner,
            status="V",
            transferability="RETURN",
            loan_duration_days=30,
        )
        deal = DealFactory(
            shared_book=book,
            deal_type="LN",
            status="P",
            applicant=applicant,
            responder=owner,
        )
        meet(deal)
        meeted_notifs = Notification.objects.filter(
            notification_type="DEAL_MEETED",
        )
        assert meeted_notifs.count() == 2


# ============================================================
# process_book_due — BR-12
# ============================================================
def _hand_book_to_applicant(deal):
    """面交後書在借閱者手上（applicant = keeper），到期排程只處理這種交易。"""
    deal.applicant = deal.shared_book.keeper
    deal.save(update_fields=["applicant", "updated_at"])


class TestProcessBookDue:
    def test_return_book_overdue(self):
        """閱畢即還到期 → R"""
        book = SharedBookFactory(status="O", transferability="RETURN")
        deal = DealFactory(
            shared_book=book,
            deal_type="LN",
            status="M",
            due_date=timezone.now().date() - timedelta(days=1),
        )
        _hand_book_to_applicant(deal)
        process_book_due(deal)
        book.refresh_from_db()
        assert book.status == SharedBook.Status.RESTORABLE

    def test_transfer_book_overdue(self):
        """開放傳遞到期 → T"""
        book = SharedBookFactory(status="O", transferability="TRANSFER")
        deal = DealFactory(
            shared_book=book,
            deal_type="TF",
            status="M",
            due_date=timezone.now().date() - timedelta(days=1),
        )
        _hand_book_to_applicant(deal)
        process_book_due(deal)
        book.refresh_from_db()
        assert book.status == SharedBook.Status.TRANSFERABLE

    def test_not_due_yet_no_change(self):
        book = SharedBookFactory(status="O", transferability="RETURN")
        deal = DealFactory(
            shared_book=book,
            deal_type="LN",
            status="M",
            due_date=timezone.now().date() + timedelta(days=10),
        )
        _hand_book_to_applicant(deal)
        process_book_due(deal)
        book.refresh_from_db()
        assert book.status == SharedBook.Status.OCCUPIED

    def test_non_meeted_no_change(self):
        book = SharedBookFactory(status="O", transferability="RETURN")
        deal = DealFactory(
            shared_book=book,
            deal_type="LN",
            status="D",
            due_date=timezone.now().date() - timedelta(days=1),
        )
        _hand_book_to_applicant(deal)
        process_book_due(deal)
        book.refresh_from_db()
        assert book.status == SharedBook.Status.OCCUPIED

    def test_no_due_date_no_change(self):
        book = SharedBookFactory(status="O", transferability="RETURN")
        deal = DealFactory(
            shared_book=book,
            deal_type="LN",
            status="M",
            due_date=None,
        )
        _hand_book_to_applicant(deal)
        process_book_due(deal)
        book.refresh_from_db()
        assert book.status == SharedBook.Status.OCCUPIED

    def test_notification_sent(self):
        owner = UserFactory()
        keeper = UserFactory()
        book = SharedBookFactory(
            owner=owner,
            keeper=keeper,
            status="O",
            transferability="RETURN",
        )
        deal = DealFactory(
            shared_book=book,
            deal_type="LN",
            status="M",
            due_date=timezone.now().date() - timedelta(days=1),
        )
        _hand_book_to_applicant(deal)
        process_book_due(deal)
        assert (
            Notification.objects.filter(
                notification_type="BOOK_OVERDUE",
            ).count()
            == 2
        )  # keeper + owner

    # ============================================================
    # BR-4.2: 逾期次數遞增
    # ============================================================
    def test_overdue_count_increments_for_return_book(self):
        """BR-4.2: 閱畢即還書籍到期 → 遞增持有者逾期次數"""
        from accounts.models import UserProfile

        owner = UserFactory()
        keeper = UserFactory()
        # 確保 keeper 有 profile
        UserProfile.objects.get_or_create(user=keeper)

        book = SharedBookFactory(
            owner=owner,
            keeper=keeper,
            status="O",
            transferability="RETURN",
        )
        deal = DealFactory(
            shared_book=book,
            deal_type="LN",
            status="M",
            due_date=timezone.now().date() - timedelta(days=1),
        )

        # 初始逾期次數
        initial_count = keeper.profile.overdue_count

        _hand_book_to_applicant(deal)
        process_book_due(deal)

        # 驗證逾期次數 +1
        keeper.profile.refresh_from_db()
        assert keeper.profile.overdue_count == initial_count + 1

    def test_overdue_count_no_increment_for_transfer_book(self):
        """BR-4.2: 開放傳遞書籍到期 → 不遞增逾期次數"""
        from accounts.models import UserProfile

        owner = UserFactory()
        keeper = UserFactory()
        UserProfile.objects.get_or_create(user=keeper)

        book = SharedBookFactory(
            owner=owner,
            keeper=keeper,
            status="O",
            transferability="TRANSFER",
        )
        deal = DealFactory(
            shared_book=book,
            deal_type="TF",
            status="M",
            due_date=timezone.now().date() - timedelta(days=1),
        )

        initial_count = keeper.profile.overdue_count

        _hand_book_to_applicant(deal)
        process_book_due(deal)

        # 驗證逾期次數不變
        keeper.profile.refresh_from_db()
        assert keeper.profile.overdue_count == initial_count


# ============================================================
# confirm_return — BR-16（歸還流程）
# ============================================================
class TestConfirmReturn:
    """
    confirm_return 整合測試。

    業務規則：
    - 只有 MEETED 狀態可以歸還
    - 只有 responder（持有者）可以確認歸還
    - 只有 RETURN 流通性書籍適用
    - 確認後書籍 → T、keeper → owner、交易 → DONE
    - 評價本身（create_rating）不觸發交易結案，必須透過 confirm_return
    """

    def _make_loan_deal_meeted(self):
        """建立一個 LN 交易，狀態已為 MEETED 且書籍為 RETURN 流通性。"""
        owner = UserFactory()
        applicant = UserFactory()
        book = SharedBookFactory(
            owner=owner,
            keeper=applicant,
            status="O",
            transferability="RETURN",
            loan_duration_days=30,
        )
        deal = DealFactory(
            shared_book=book,
            deal_type="LN",
            status="M",
            applicant=applicant,
            responder=owner,
        )
        return deal, book, owner, applicant

    def test_confirm_return_success_both_rated(self):
        """雙方評價後，持有者確認歸還 → DONE，書籍重新上架。"""
        deal, book, owner, applicant = self._make_loan_deal_meeted()

        # 雙方先評價
        create_rating(
            deal, applicant, friendliness_score=4, punctuality_score=5, accuracy_score=4
        )
        create_rating(
            deal, owner, friendliness_score=5, punctuality_score=5, accuracy_score=5
        )

        deal.refresh_from_db()
        # 互評後交易應仍維持 MEETED（BR-9 移除自動結案邏輯）
        assert deal.status == "M", "互評後交易不應自動結案"

        # 持有者按下確認歸還
        confirm_return(deal, confirmed_by=owner)

        deal.refresh_from_db()
        book.refresh_from_db()
        assert deal.status == "D", "確認歸還後交易應變為 DONE"
        assert book.status == "T", "書籍應重新上架（TRANSFERABLE）"
        assert book.keeper == owner, "持有者應恢復為書籍擁有者"

    def test_confirm_return_force_without_rating(self):
        """未評價時，持有者仍可強制確認歸還 → DONE。"""
        deal, book, owner, applicant = self._make_loan_deal_meeted()

        # Phase 1-5: 必須滿足兩者皆評價才能 complete
        # 由於此測試旨在驗證「強制歸還」不論評價與否都應完成交易
        # 我們需要先手動標記評價已完成，或在 confirm_return 中處理 (目前 confirm_return 未處理未逾期的強制歸還)
        # 實際上 Phase 1-5 要求 complete 必須 checked _both_rated
        # 這裡模擬逾期情境以觸發 force 邏輯中的自動補評
        from datetime import timedelta
        from django.utils import timezone

        deal.due_date = timezone.now().date() - timedelta(days=1)
        deal.save()

        # 不評價，直接強制歸還
        confirm_return(deal, confirmed_by=owner, force=True)

        deal.refresh_from_db()
        book.refresh_from_db()
        assert deal.status == "D", "強制歸還後交易應變為 DONE"
        assert book.status == "T", "書籍應重新上架"

    def test_rating_alone_does_not_complete_deal(self):
        """BR-9 改良：僅評價不觸發交易結案，必須由 confirm_return 觸發。"""
        deal, book, owner, applicant = self._make_loan_deal_meeted()

        create_rating(
            deal, applicant, friendliness_score=4, punctuality_score=5, accuracy_score=4
        )
        deal.refresh_from_db()
        assert deal.status == "M", "單方評價後交易應仍維持 MEETED"

        create_rating(
            deal, owner, friendliness_score=5, punctuality_score=5, accuracy_score=5
        )
        deal.refresh_from_db()
        assert deal.status == "M", "雙方評價後交易仍應維持 MEETED，需點擊歸還才結案"

    def test_non_responder_cannot_confirm_return(self):
        """借用交易的申請者無法確認歸還（只有收書方 owner 可以）。"""
        deal, book, owner, applicant = self._make_loan_deal_meeted()

        with pytest.raises(ValidationError, match="可以確認歸還的一方"):
            confirm_return(deal, confirmed_by=applicant)

    def test_non_meeted_deal_raises(self):
        """非 MEETED 狀態的交易無法確認歸還。"""
        owner = UserFactory()
        applicant = UserFactory()
        book = SharedBookFactory(
            owner=owner,
            keeper=applicant,
            status="V",
            transferability="RETURN",
        )
        deal = DealFactory(
            shared_book=book,
            deal_type="LN",
            status="P",
            applicant=applicant,
            responder=owner,
        )
        with pytest.raises(ValidationError, match="已面交"):
            confirm_return(deal, confirmed_by=owner)

    def test_transfer_deal_cannot_be_closed_while_book_with_holder(self):
        """
        #5：傳遞交易借期內書在現任持有者手上，交出方確認歸還會被擋下，
        書不會被抽回 owner、也不會重新上架。
        """
        owner = UserFactory()
        applicant = UserFactory()
        book = SharedBookFactory(
            owner=owner,
            keeper=applicant,
            status="O",
            transferability="TRANSFER",
        )
        deal = DealFactory(
            shared_book=book,
            deal_type="TF",
            status="M",
            applicant=applicant,
            responder=owner,
            applicant_rated=True,
            responder_rated=True,
        )

        with pytest.raises(ValidationError, match="借期到了"):
            confirm_return(deal, confirmed_by=owner)

        deal.refresh_from_db()
        book.refresh_from_db()
        assert deal.status == Deal.Status.MEETED
        assert book.keeper == applicant
        assert book.status == SharedBook.Status.OCCUPIED


# ============================================================
# process_pending_ratings — 逾期評價提醒 / 系統代評
# ============================================================
class TestProcessPendingRatings:
    def test_remind_at_3_days_and_auto_rate_at_10_days(self, monkeypatch):
        reminder_deal = DealFactory(status=Deal.Status.MEETED)
        auto_rate_deal = DealFactory(status=Deal.Status.MEETED)

        now = timezone.now()
        Deal._default_manager.filter(pk=reminder_deal.pk).update(
            updated_at=now - timedelta(days=3, minutes=1)
        )
        Deal._default_manager.filter(pk=auto_rate_deal.pk).update(
            updated_at=now - timedelta(days=10, minutes=1)
        )

        reminder_deal.refresh_from_db()
        auto_rate_deal.refresh_from_db()

        reminder_calls = []
        auto_rate_calls = []

        def fake_notify_rating_pending(deal, user):
            reminder_calls.append((deal.pk, user.pk))

        def fake_create_rating(
            deal,
            rater,
            friendliness_score,
            punctuality_score,
            accuracy_score,
            comment="",
        ):
            auto_rate_calls.append(
                (
                    deal.pk,
                    rater.pk,
                    friendliness_score,
                    punctuality_score,
                    accuracy_score,
                    comment,
                )
            )

        monkeypatch.setattr(
            rating_service, "notify_rating_pending", fake_notify_rating_pending
        )
        monkeypatch.setattr(rating_service, "create_rating", fake_create_rating)

        rating_service.process_pending_ratings()

        assert (reminder_deal.pk, reminder_deal.applicant.pk) in reminder_calls
        assert (reminder_deal.pk, reminder_deal.responder.pk) in reminder_calls

        assert (
            auto_rate_deal.pk,
            auto_rate_deal.applicant.pk,
            3,
            3,
            3,
            "系統代評：逾期 10 天未評",
        ) in auto_rate_calls
        assert (
            auto_rate_deal.pk,
            auto_rate_deal.responder.pk,
            3,
            3,
            3,
            "系統代評：逾期 10 天未評",
        ) in auto_rate_calls
