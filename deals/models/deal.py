import logging

from django.conf import settings
from django.db import models
from django.utils.translation import gettext_lazy as _
from django_fsm import FSMField, FSMModelMixin, transition

from books.models.shared_book import SharedBook
from core.models import UpdatableModel

logger = logging.getLogger(__name__)


class Deal(FSMModelMixin, UpdatableModel):
    """
    交易記錄。涵蓋 Loan、Restore、Transfer、Regress、Except 五種類別。
    每筆交易由申請者發起、回應者回應，經面交後雙方互評完成。
    """

    class DealType(models.TextChoices):
        LOAN = "LN", _("借用交易")
        RESTORE = "RS", _("返還交易")
        TRANSFER = "TF", _("傳遞交易")
        REGRESS = "RG", _("回歸交易")
        EXCEPT = "EX", _("例外處理")

    class Status(models.TextChoices):
        REQUESTED = "Q", _("已請求")
        RESPONDED = "P", _("已回應")
        MEETED = "M", _("已面交")
        DONE = "D", _("已完成")
        CANCELLED = "X", _("已取消")

    shared_book = models.ForeignKey(
        "books.SharedBook",
        on_delete=models.PROTECT,
        related_name="deals",
        verbose_name=_("交易書籍"),
    )
    book_set = models.ForeignKey(
        "books.BookSet",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="deals",
        verbose_name=_("套書"),
        help_text=_("若為套書交易，關聯至套書"),
    )
    deal_type = models.CharField(
        max_length=2,
        choices=DealType.choices,
        verbose_name=_("交易類別"),
    )
    status = FSMField(
        max_length=1,
        choices=Status.choices,
        default=Status.REQUESTED,
        verbose_name=_("交易狀態"),
        protected=True,  # 禁止直接賦值
    )
    previous_book_status = models.CharField(
        max_length=1,
        choices=SharedBook.Status.choices,
        blank=True,
        verbose_name=_("交易前書籍狀態"),
        help_text=_("用於取消交易時恢復書籍狀態（BR-14）"),
    )
    applicant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="applied_deals",
        verbose_name=_("申請者"),
    )
    responder = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="responded_deals",
        verbose_name=_("回應者"),
    )
    meeting_location = models.CharField(
        max_length=200,
        blank=True,
        verbose_name=_("面交地點"),
    )
    meeting_time = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name=_("面交時間"),
    )
    due_date = models.DateField(
        null=True,
        blank=True,
        verbose_name=_("到期日"),
        help_text=_("僅 LN/TF 類型交易需要"),
    )
    loan_duration_days = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        verbose_name=_("借閱天數"),
        help_text=_("申請時鎖定的借期（僅 LN/TF）；面交完成時依此計算到期日"),
    )
    applicant_rated = models.BooleanField(
        default=False,
        verbose_name=_("申請者已評價"),
    )
    responder_rated = models.BooleanField(
        default=False,
        verbose_name=_("回應者已評價"),
    )
    applicant_meeting_confirmed_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name=_("申請者確認面交時間"),
    )
    responder_meeting_confirmed_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name=_("回應者確認面交時間"),
    )

    class Meta:
        db_table = "exbook_deal"
        verbose_name = _("交易")
        verbose_name_plural = _("交易")
        indexes = [
            models.Index(fields=["applicant", "status"]),
            models.Index(fields=["responder", "status"]),
            models.Index(fields=["shared_book", "status"]),
            models.Index(fields=["due_date"]),
            models.Index(fields=["-created_at"], name="idx_created_at_desc"),
        ]

    def __str__(self):
        return f"{self.get_deal_type_display()} - {self.shared_book} ({self.get_status_display()})"

    # ========================================================================
    # FSM 狀態轉換方法
    # ========================================================================

    @transition(
        field=status,
        source=Status.REQUESTED,
        target=Status.RESPONDED,
    )
    def accept(self):
        """
        回應者接受交易申請。

        狀態轉換：REQUESTED → RESPONDED
        副作用：
        - BR-15: 拒絕同一本書的其他申請
        - 更新共享書狀態為 RESERVED（預約中）
        """
        logger.info("FSM transition", extra={
            "model": self.__class__.__name__,
            "pk": str(self.pk),
            "from": self.status,
            "to": Deal.Status.RESPONDED,
        })
        shared_book = self.shared_book

        # BR-15: 拒絕同一本書的其他申請。
        # 逐筆走已宣告的 auto_cancel() 轉換（各自觸發取消通知），
        # 不使用 queryset.update 批量繞過 FSM。
        # _auto_cancelled_deals 僅供 accept_deal 記錄 DEAL_SUPERSEDED 稽核事件。
        self._auto_cancelled_deals = list(
            Deal.objects.filter(
                shared_book=shared_book,
                status=Deal.Status.REQUESTED,
            ).exclude(pk=self.pk)
        )
        for sibling in self._auto_cancelled_deals:
            # 共用已鎖住的書籍實例，auto_cancel 若改書不會跟 reserve() 互相覆寫
            sibling.shared_book = shared_book
            sibling.auto_cancel()
            sibling.save(update_fields=["status", "updated_at"])

        # 書籍狀態依交易類別處理（使用 FSM 方法）：
        # - LN/TF/RG：書在「可移轉」，接受後轉「已被預約」
        # - RS：書在「應返還」，維持不動，面交時才轉「暫不開放」
        # - EX：書在建立時已轉「例外狀況」（或面交時才轉），接受不動書籍
        if self.deal_type in ACCEPT_RESERVES_BOOK:
            shared_book.reserve()
            shared_book.save()

    @transition(
        field=status,
        source=Status.REQUESTED,
        target=Status.CANCELLED,
    )
    def decline(self):
        """
        回應者拒絕交易申請。

        狀態轉換：REQUESTED → CANCELLED
        副作用：
        - EX 申請被拒絕時，書籍從「例外狀況」還原（同 cancel_request）
        - 發送拒絕通知（由 signal 處理）

        呼叫端（decline_deal）負責鎖住並重讀書籍。
        """
        logger.info("FSM transition", extra={
            "model": self.__class__.__name__,
            "pk": str(self.pk),
            "from": self.status,
            "to": Deal.Status.CANCELLED,
        })
        self._restore_book_from_exception()

    @transition(
        field=status,
        source=Status.REQUESTED,
        target=Status.CANCELLED,
    )
    def cancel_request(self):
        """
        申請者取消交易申請。

        狀態轉換：REQUESTED → CANCELLED
        副作用：
        - BR-14: 恢復書籍狀態
        """
        logger.info("FSM transition", extra={
            "model": self.__class__.__name__,
            "pk": str(self.pk),
            "from": self.status,
            "to": Deal.Status.CANCELLED,
        })
        # BR-14：只有 EX 在建立時改過書籍狀態（→ 例外狀況），取消時才需要還原。
        # 呼叫端（cancel_deal）負責鎖住並重讀書籍。
        self._restore_book_from_exception()

    def _both_confirmed_meeting(self):
        """FSM 條件：交易雙方都已確認面交（#4：不接受單方確認）。"""
        return bool(
            self.applicant_meeting_confirmed_at and self.responder_meeting_confirmed_at
        )

    @transition(
        field=status,
        source=Status.RESPONDED,
        target=Status.MEETED,
        conditions=[_both_confirmed_meeting],
    )
    def complete_meeting(self):
        """
        確認面交完成（雙方都確認後才會轉換）。

        狀態轉換：RESPONDED → MEETED
        前置條件：申請者和回應者都已確認面交（見 deal_service.complete_meeting）
        副作用：
        - BR-8: 變更 SharedBook.keeper
        - 書籍狀態依交易類別轉移
        - 重新計算到期日
        """
        logger.info("FSM transition", extra={
            "model": self.__class__.__name__,
            "pk": str(self.pk),
            "from": self.status,
            "to": Deal.Status.MEETED,
        })
        from datetime import timedelta
        from django.utils import timezone

        from deals.services.deal_service import MEET_STATUS_MAP
        from books.models.shared_book import SharedBook

        shared_book = self.shared_book

        # BR-8: 變更持有人
        if self.deal_type in (Deal.DealType.LOAN, Deal.DealType.TRANSFER):
            # 從回應者(手中有書)交給申請者
            shared_book.keeper = self.applicant
        elif self.deal_type in (Deal.DealType.RESTORE, Deal.DealType.REGRESS):
            # 書回到 Owner 手上。RS 的 Owner 是回應者，RG 的 Owner 是申請者，
            # 所以直接用 owner，不能用 responder（RG 的回應者是交出書的持有者）
            shared_book.keeper = shared_book.owner

        # 更新書籍狀態 - 使用 FSM 方法（MEET_STATUS_MAP 只產生 O/S/E）
        new_status = MEET_STATUS_MAP.get(self.deal_type)
        if new_status == SharedBook.Status.OCCUPIED:
            shared_book.mark_as_borrowed()
        elif new_status == SharedBook.Status.SUSPENDED:
            shared_book.mark_as_suspended()
        elif (
            new_status == SharedBook.Status.EXCEPTION
            and shared_book.status != SharedBook.Status.EXCEPTION
        ):
            # 經 create_exception 建立的 EX 交易，書在申請時已是例外狀況
            shared_book.declare_exception()

        shared_book.save()

        # 重新計算到期日
        if self.deal_type in (Deal.DealType.LOAN, Deal.DealType.TRANSFER):
            # 用申請時鎖定的借期（#11）；舊交易沒有這個值才退回書籍目前設定
            days = self.loan_duration_days or shared_book.loan_duration_days
            self.due_date = timezone.now().date() + timedelta(days=days)

    @transition(
        field=status,
        source=Status.RESPONDED,
        target=Status.CANCELLED,
    )
    def cancel_before_meeting(self):
        """
        已回應、面交還沒完成時，交易任一方取消（面交卡住時的出口）。

        狀態轉換：RESPONDED → CANCELLED
        副作用：
        - LN/TF/RG：書從「已被預約」還原為「可移轉」
        - RS：接受時沒動書，維持不動
        - EX：書從「例外狀況」還原（同取消申請）

        呼叫端（deal_service.cancel_before_meeting）負責鎖住並重讀書籍、發通知。
        """
        logger.info("FSM transition", extra={
            "model": self.__class__.__name__,
            "pk": str(self.pk),
            "from": self.status,
            "to": Deal.Status.CANCELLED,
        })
        shared_book = self.shared_book
        if (
            self.deal_type in ACCEPT_RESERVES_BOOK
            and shared_book.status == SharedBook.Status.RESERVED
        ):
            shared_book.release_reservation()
            shared_book.save(update_fields=["status", "updated_at"])
        self._restore_book_from_exception()

    @transition(
        field=status,
        source=Status.REQUESTED,
        target=Status.CANCELLED,
    )
    def auto_cancel(self):
        """
        被 BR-15 自動取代而取消（同書另一申請被接受）。

        狀態轉換：REQUESTED → CANCELLED
        副作用（由 signal 處理）：
        - 通知被取消的申請者

        EX 申請被自動取消時，跟拒絕、取消一樣還原書籍的「例外狀況」。
        實際上能取代 EX 的只有另一筆 EX（其他類別接受時書必須是 T/R），
        那筆 EX 還在進行中，所以 _restore_book_from_exception 不會動書；
        非 EX 的交易一律不動書——書即將被 reserve()。
        """
        logger.info("FSM transition", extra={
            "model": self.__class__.__name__,
            "pk": str(self.pk),
            "from": self.status,
            "to": Deal.Status.CANCELLED,
        })
        self._restore_book_from_exception()

    def _restore_book_from_exception(self):
        """
        EX 申請結束在「已請求」階段（取消、拒絕、被自動取消）時，
        把書從「例外狀況」還原成申請前的狀態。

        只在以下情況還原，並走 FSM 轉換：
        - 這筆是 EX，書仍是「例外狀況」，申請前狀態可以還原；
        - 同一本書沒有其他進行中的 EX 交易（否則書的例外狀況屬於那筆）。

        其他類別建立申請時不動書籍，結束時也不動，避免把已下架或
        已被預約的書寫回舊狀態。呼叫端須已鎖住並重讀書籍。
        """
        shared_book = self.shared_book
        if (
            self.deal_type != Deal.DealType.EXCEPT
            or shared_book.status != SharedBook.Status.EXCEPTION
            or self.previous_book_status not in SharedBook.EXCEPTION_RESTORABLE
        ):
            return
        other_active_exception = (
            Deal.objects.filter(
                shared_book_id=shared_book.pk,
                deal_type=Deal.DealType.EXCEPT,
                status__in=(
                    Deal.Status.REQUESTED,
                    Deal.Status.RESPONDED,
                    Deal.Status.MEETED,
                ),
            )
            .exclude(pk=self.pk)
            .exists()
        )
        if other_active_exception:
            return
        shared_book.withdraw_exception(self.previous_book_status)
        shared_book.save(update_fields=["status", "updated_at"])

    def _both_rated(self):
        """FSM 條件：雙方都已評價。"""
        return self.applicant_rated and self.responder_rated

    @transition(
        field=status,
        source=Status.MEETED,
        target=Status.DONE,
        conditions=[_both_rated],
    )
    def complete(self):
        """
        交易完成（雙方評價後）。

        狀態轉換：MEETED → DONE
        前置條件：申請者和回應者都已評價 (Phase 1-5)
        副作用（由 signal 處理）：
        - 更新信用等級
        - 發送完成通知
        """
        logger.info("FSM transition", extra={
            "model": self.__class__.__name__,
            "pk": str(self.pk),
            "from": self.status,
            "to": Deal.Status.DONE,
        })

    @transition(
        field=status,
        source=[Status.REQUESTED, Status.RESPONDED, Status.MEETED],
        target=Status.DONE,
    )
    def resolve_as_exception(self):
        """
        管理員或 Owner 處置例外，將交易強制完成。

        狀態轉換：REQUESTED/RESPONDED/MEETED → DONE
        """
        logger.info("FSM transition", extra={
            "model": self.__class__.__name__,
            "pk": str(self.pk),
            "from": self.status,
            "to": Deal.Status.DONE,
        })

    @property
    def both_parties_rated(self):
        """檢查雙方是否都已評價。"""
        return self.applicant_rated and self.responder_rated

    @property
    def can_confirm_return(self):
        """
        是否可以正常確認歸還。
        條件：雙方已評價，且為閱畢即還類型。
        """
        return self.both_parties_rated and self.shared_book.transferability == "RETURN"


# 接受申請時要把書轉「已被預約」的交易類別（RS/EX 的書不在「可移轉」，不可預約）
ACCEPT_RESERVES_BOOK = (
    Deal.DealType.LOAN,
    Deal.DealType.TRANSFER,
    Deal.DealType.REGRESS,
)
