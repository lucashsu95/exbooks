"""
交易狀態轉換服務。

此模組封裝 Deal 的狀態轉換邏輯，使用 django-fSM。
Service 層負責：
- 權限檢查
- 跨 Model 事務協調
- 觸發 FSM 狀態轉換

副作用（通知、書籍狀態更新）由 Signal 處理。
"""

import logging
from datetime import timedelta

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone
from django_fsm import can_proceed

from accounts.services.trust_service import get_borrowing_limits
from accounts.models import TrustScoreLedger, UserProfile
from books.models import BookPhoto, SharedBook
from books.services.book_service import (
    declare_exception,
    resolve_exception,
    validate_book_set_completeness,
)
from books.services.photo_service import (
    check_photo_quota,
)
from books.services.photo_service import (
    validate_and_process as process_book_photo,
)
from core.constants import MAX_PHOTOS_PER_DEAL
from deals.models import Deal, DealMessage, ExchangeEvent
from deals.services.exchange_event_service import record_exchange_event
from deals.services.notification_service import (
    notify_deal_cancelled,
    notify_deal_requested,
    notify_book_overdue,
    notify_meeting_confirmed_by_other,
)
from django.db.models import Q

from accounts.services.suspension_check import SUSPENDED_MESSAGE, is_suspended

logger = logging.getLogger(__name__)


# ============================================================================
# 配置常數
# ============================================================================

# --- 交易類別與書籍流通性的合法對應 ---
DEAL_TYPE_TRANSFERABILITY = {
    Deal.DealType.LOAN: SharedBook.Transferability.RETURN,  # BR-3
    Deal.DealType.RESTORE: SharedBook.Transferability.RETURN,  # BR-3
    Deal.DealType.TRANSFER: SharedBook.Transferability.TRANSFER,  # BR-4
    Deal.DealType.REGRESS: SharedBook.Transferability.TRANSFER,  # BR-4
    # EX 不限流通性
}

# --- 交易類別與書籍狀態的合法對應 ---
DEAL_TYPE_REQUIRED_STATUS = {
    Deal.DealType.LOAN: SharedBook.Status.TRANSFERABLE,  # BR-5
    Deal.DealType.TRANSFER: SharedBook.Status.TRANSFERABLE,  # BR-5
    Deal.DealType.RESTORE: SharedBook.Status.RESTORABLE,  # BR-6
    Deal.DealType.REGRESS: SharedBook.Status.TRANSFERABLE,  # RG 需 T 狀態
    # EX: T/O/R 皆可（在 create_deal 中特殊處理）
}

# --- 面交完成後書籍狀態轉移 ---
MEET_STATUS_MAP = {
    Deal.DealType.LOAN: SharedBook.Status.OCCUPIED,  # LN 面交 → O
    Deal.DealType.TRANSFER: SharedBook.Status.OCCUPIED,  # TF 面交 → O
    Deal.DealType.RESTORE: SharedBook.Status.SUSPENDED,  # RS 面交 → S
    Deal.DealType.REGRESS: SharedBook.Status.SUSPENDED,  # RG 面交 → S
    Deal.DealType.EXCEPT: SharedBook.Status.EXCEPTION,  # EX 面交 → E
}


# --- 接受申請時書籍必須處於的狀態 ---
ACCEPT_REQUIRED_BOOK_STATUS = {
    Deal.DealType.LOAN: (SharedBook.Status.TRANSFERABLE,),
    Deal.DealType.TRANSFER: (SharedBook.Status.TRANSFERABLE,),
    Deal.DealType.REGRESS: (SharedBook.Status.TRANSFERABLE,),
    Deal.DealType.RESTORE: (SharedBook.Status.RESTORABLE,),
    # EX：經 create_exception 建立時書已是 E；直接建立時仍是 T/O/R
    Deal.DealType.EXCEPT: (
        SharedBook.Status.EXCEPTION,
        *SharedBook.EXCEPTION_RESTORABLE,
    ),
}


# ============================================================================
# 內部輔助函式
# ============================================================================


def _get_responder(shared_book, deal_type):
    """
    根據交易類別自動判定回應者。

    LN → Owner（借出 Lend）
    RS → Owner（取回 Retrieve）
    TF → Keeper（轉出 Export）
    RG → Keeper（交回 Revert）
    EX → Owner（處置 Resolve）
    """
    if deal_type in (
        Deal.DealType.LOAN,
        Deal.DealType.RESTORE,
        Deal.DealType.EXCEPT,
    ):
        return shared_book.owner
    else:  # TF, RG
        return shared_book.keeper


def get_force_return_receiver(deal):
    """
    取得「強制歸還(force=true)」允許執行者（收書方）。

    規則：
    - LN/RS/RG/EX：Owner 為收書方
    - TF：Applicant（Reader）為收書方
    """
    if deal.deal_type == Deal.DealType.TRANSFER:
        return deal.applicant
    return deal.shared_book.owner


def can_confirm_return(deal, user, force=False):
    """
    確認歸還（結案）資格（單一事實來源），依交易類別定義（#5）：

    - LN／RS：回應者（owner，收書方）確認收到書後結案
    - RG：回應者（交回書的持有者）結案；書在面交時已回到 owner，結案不動書
    - TF：交易雙方任一方皆可結案，但結案「永遠不動書」
      （是否已到可結案的時點另由 transfer_close_blocked 判斷）
    - EX：不走確認歸還，由 owner 處置例外（resolve_exception_deal）
    - 強制模式：僅收書方（get_force_return_receiver）可執行

    寫側 confirm_return 與讀側 rules.py 的 is_return_confirmer
    predicate（非強制語意）皆以此為準。
    """
    if user is None or deal is None:
        return False
    if deal.deal_type == Deal.DealType.EXCEPT:
        return False
    if force:
        return user == get_force_return_receiver(deal)
    if deal.deal_type == Deal.DealType.TRANSFER:
        return user in (deal.applicant, deal.responder)
    return user == deal.responder


def transfer_close_blocked(deal):
    """
    傳遞交易（TF）目前是否還不能結案。

    TF 面交後書在申請者（現任持有者）手上、狀態借閱中；
    到期排程（process_book_due）會把書轉回可移轉，讓下一位接手。
    在那之前結案會讓到期排程跳過這筆交易，書就永遠停在借閱中，
    所以「書還在這筆交易的申請者手上借閱中」時不能結案。
    其他情況（已到期轉回可移轉、已被下一筆交易接手等）結案只是關閉紀錄。
    """
    book = deal.shared_book
    return (
        deal.deal_type == Deal.DealType.TRANSFER
        and book.status == SharedBook.Status.OCCUPIED
        and book.keeper_id == deal.applicant_id
    )


def validate_deal_applicant(applicant, shared_book, deal_type):
    """
    F-7: 每類型 applicant 身分驗證（單一事實來源；web/API/AI 路徑共用）。

    矩陣：RG → owner｜RS → keeper｜EX → keeper｜LG/TF → 第三人（BR-10）
    註：RS 由持有者發起返還（responder=owner）。舊 BR-10 豁免清單漏了 RS，
    導致合法 applicant（keeper）反被擋、第三人反而能發起——F-7 已修正。

    讀側（rules.py 的 can_initiate_* predicates）delegate 到本函式，
    不另行撰寫身分規則。

    Raises:
        PermissionDenied: applicant 不是該類型的合法發起者
        ValidationError: LG/TF 對自己的書（BR-10）、停權中申請借閱或轉讓（#16）
    """
    if deal_type in SUSPENSION_BLOCKED_DEAL_TYPES and is_suspended(applicant, fresh=True):
        raise ValidationError(SUSPENDED_MESSAGE)
    if deal_type == Deal.DealType.REGRESS:
        if applicant != shared_book.owner:
            raise PermissionDenied("只有擁有者可以發起回歸（收回借出書籍）交易")
    elif deal_type == Deal.DealType.RESTORE:
        if applicant != shared_book.keeper:
            raise PermissionDenied("只有目前持有者可以發起返還交易")
    elif deal_type == Deal.DealType.EXCEPT:
        if applicant != shared_book.keeper:
            raise PermissionDenied("只有持有者可以申請例外處理")
    elif applicant == shared_book.owner or applicant == shared_book.keeper:
        # BR-10: 不能借閱自己貢獻或持有的書籍（LG/TF）
        raise ValidationError("不能對自己貢獻或持有的書籍發起此交易")

    # 不能跟自己交易：例如書在 owner 自己手上時發起例外處理，
    # applicant 和 responder 會是同一人，可以自己接受、自己評自己、刷完成筆數
    if applicant == _get_responder(shared_book, deal_type):
        raise ValidationError("不能跟自己交易：這本書目前就在你自己手上")


# ============================================================================
# 交易建立
# ============================================================================


# 借閱類交易（受信用等級的冊數與天數上限管束）
BORROW_DEAL_TYPES = (Deal.DealType.LOAN, Deal.DealType.TRANSFER)
# 佔用借閱額度的交易狀態
ACTIVE_DEAL_STATUSES = (
    Deal.Status.REQUESTED,
    Deal.Status.RESPONDED,
    Deal.Status.MEETED,
)


def _applicant_borrowing_limits(applicant):
    """
    申請者的信用等級與借閱上限（create_deal 與 accept_deal 共用）。

    Raises:
        ValidationError: 帳號被限制或封鎖
    """
    user_groups = list(applicant.groups.values_list("name", flat=True))
    if "banned" in user_groups or "restricted" in user_groups:
        raise ValidationError("您的帳號已被限制或封鎖，無法申請借閱。")

    trust_level = 0
    for group_name in user_groups:
        if group_name.startswith("trust_lv"):
            try:
                trust_level = int(group_name.replace("trust_lv", ""))
                break
            except ValueError:
                continue
    return trust_level, get_borrowing_limits(trust_level)




def create_deal(
    applicant,
    shared_book,
    deal_type,
    book_set=None,
    loan_duration_days=None,
    meeting_location="",
    meeting_time=None,
    note=None,
):
    """
    建立交易申請（Web／API 的一般申請入口）。

    例外處理（EX）不能從這裡建立（#24）：直接建 EX 交易時書不會轉成
    例外狀況，接受後書會卡在 V／P 沒有路可退。EX 一律走 create_exception。

    其餘說明見 _create_deal。

    Raises:
        ValidationError: deal_type 為 EX，或 _create_deal 的各項檢查未通過
    """
    if deal_type == Deal.DealType.EXCEPT:
        raise ValidationError("例外處理請從書籍頁的「申請例外處理」送出。")
    return _create_deal(
        applicant=applicant,
        shared_book=shared_book,
        deal_type=deal_type,
        book_set=book_set,
        loan_duration_days=loan_duration_days,
        meeting_location=meeting_location,
        meeting_time=meeting_time,
        note=note,
    )


@transaction.atomic
def _create_deal(
    applicant,
    shared_book,
    deal_type,
    book_set=None,
    loan_duration_days=None,
    meeting_location="",
    meeting_time=None,
    note=None,
):
    """
    建立交易申請（內部實作；EX 只由 create_exception 呼叫）。

    Business Rules:
    - BR-3: LN/RS 僅適用於「閱畢即還」書籍
    - BR-4: TF/RG 僅適用於「開放傳遞」書籍
    - BR-5: 只有狀態為 T 的書籍可發起 LN/TF 交易
    - BR-6: 只有狀態為 R 的書籍可發起 RS 交易
    - BR-7: 套書必須整套借出
    - BR-10: 用戶不能借閱自己貢獻或持有的書籍（RG/EX 豁免，見內註）
    - F-7: 每類型 applicant 身分驗證（RG→Owner、RS→Keeper、EX→Keeper、LG/TF→第三人）

    原子性：Deal、備註 DealMessage 與稽核事件在同一 transaction，
    中途中斷整體回滾，不會留半成品 deal。
    通知經 transaction.on_commit 延遲到 commit 後派發，回滾不會外發。

    Returns:
        Deal: 建立的交易
    """
    logger.info(
        "create_deal requested",
        extra={
            "applicant_id": applicant.id,
            "book_id": shared_book.id,
            "deal_type": deal_type,
        },
    )
    # 借閱權限檢查 (Trust Level - Groups)
    limits = None
    if deal_type in BORROW_DEAL_TYPES:
        # 先鎖申請者的 profile，再做任何讀取（#26，見 _lock_borrower_profile）
        _lock_borrower_profile(applicant.pk)
        trust_level, limits = _applicant_borrowing_limits(applicant)

        if trust_level < shared_book.min_trust_level:
            raise ValidationError(
                "您的信用等級不足，無法申請此書籍。"
                f" 目前等級為 {trust_level}，"
                f" 需至少 {shared_book.min_trust_level}。"
            )

        # profile 已在最前面鎖住：同一人平行送出的申請會排隊，
        # 後到的那筆在這裡數得到先到那筆剛建立的交易
        active_deals = Deal.objects.filter(
            applicant=applicant,
            status__in=ACTIVE_DEAL_STATUSES,
        ).count()

        if active_deals >= limits["max_books"]:
            raise ValidationError(
                f"您目前信用等級只能同時借閱 {int(limits['max_books'])} 本書"
            )

        # 檢查借閱天數（如果有指定）
        if loan_duration_days and loan_duration_days > limits["max_days"]:
            raise ValidationError(
                f"您目前信用等級最長只能借閱 {int(limits['max_days'])} 天"
            )

    # F-7: 每類型 applicant 身分驗證（單一來源，見 validate_deal_applicant）
    validate_deal_applicant(applicant, shared_book, deal_type)

    # BR-3/BR-4: 驗證交易類別與流通性
    if deal_type in DEAL_TYPE_TRANSFERABILITY:
        required = DEAL_TYPE_TRANSFERABILITY[deal_type]
        if shared_book.transferability != required:
            raise ValidationError(
                f"「{Deal.DealType(deal_type).label}」僅適用於"
                f"「{SharedBook.Transferability(required).label}」書籍"
            )

    # BR-5/BR-6: 驗證書籍狀態
    if deal_type == Deal.DealType.EXCEPT:
        valid_statuses = (
            SharedBook.Status.TRANSFERABLE,
            SharedBook.Status.OCCUPIED,
            SharedBook.Status.RESTORABLE,
        )
        if shared_book.status not in valid_statuses:
            raise ValidationError(
                f"書籍目前狀態「{shared_book.get_status_display()}」無法發起例外處理"
            )
    else:
        required_status = DEAL_TYPE_REQUIRED_STATUS[deal_type]
        if shared_book.status != required_status:
            raise ValidationError(
                f"書籍狀態必須為「{SharedBook.Status(required_status).label}」"
                f"才能發起此交易，目前為「{shared_book.get_status_display()}」"
            )

    # 套書歸屬以 shared_book 為準；caller 指定的 book_set 必須一致，
    # 避免把交易掛到別人的套書（API 端 book_set 已是唯讀欄位）
    if book_set is not None and book_set != shared_book.book_set:
        raise ValidationError("指定的套書與書籍所屬套書不符。")

    # BR-7: 套書驗證
    if shared_book.book_set and deal_type in (
        Deal.DealType.LOAN,
        Deal.DealType.TRANSFER,
    ):
        validate_book_set_completeness(shared_book.book_set)
        book_set = shared_book.book_set

    responder = _get_responder(shared_book, deal_type)
    # 申請者已在 validate_deal_applicant 查過；回應者停權中也不能對他的書申請（#16）
    assert_deal_parties_not_suspended(deal_type, None, [responder])

    # 計算借期與到期日（僅 LN/TF 需要）
    # 借期在申請時鎖定在交易上（#11）：之後 owner 改書籍借期不影響這筆交易；
    # 實際天數取「指定或書籍預設」與信用等級上限的較小值（#26）
    due_date = None
    duration = None
    if deal_type in BORROW_DEAL_TYPES:
        duration = min(
            loan_duration_days or shared_book.loan_duration_days,
            int(limits["max_days"]),
        )
        due_date = timezone.now().date() + timedelta(days=duration)

    deal = Deal.objects.create(
        shared_book=shared_book,
        book_set=book_set,
        deal_type=deal_type,
        status=Deal.Status.REQUESTED,
        previous_book_status=shared_book.status,
        applicant=applicant,
        responder=responder,
        due_date=due_date,
        loan_duration_days=duration,
        meeting_location=meeting_location,
        meeting_time=meeting_time,
    )

    # 如果有填寫備註，存入第一條交易留言
    if note:
        DealMessage.objects.create(deal=deal, sender=applicant, content=note)

    transaction.on_commit(lambda: notify_deal_requested(deal))

    record_exchange_event(
        shared_book=shared_book,
        event_type=ExchangeEvent.EventType.DEAL_REQUESTED,
        deal=deal,
        actor=applicant,
        metadata={
            "deal_type": deal_type,
            "due_date": str(deal.due_date) if deal.due_date else None,
        },
    )

    logger.info(
        "deal created",
        extra={
            "deal_id": deal.id,
            "deal_type": deal_type,
            "applicant_id": applicant.id,
            "responder_id": deal.responder_id,
        },
    )
    return deal


# ============================================================================
# 例外處理
# ============================================================================


@transaction.atomic
@transaction.atomic
def create_exception(book, applicant, description=""):
    """
    申請例外處理：建立 EX 交易並將書籍狀態轉為 EXCEPTION。

    Args:
        book: SharedBook（T/O/R 狀態才可申請，由 create_deal 驗證）
        applicant: 申請者（必須是持有者，由 create_deal 驗證）
        description: 例外描述（存入第一筆交易留言）

    Returns:
        Deal: EX 交易

    Raises:
        PermissionDenied: 申請者非持有者
        ValidationError: 書籍狀態不符等
    """
    # 建交易與書轉例外狀況在同一個 transaction，任一步失敗都整筆回滾
    deal = _create_deal(
        applicant=applicant,
        shared_book=book,
        deal_type=Deal.DealType.EXCEPT,
        note=description,
    )
    declare_exception(book)
    return deal


@transaction.atomic
def resolve_exception_deal(deal, resolution):
    """
    處置例外：書籍端 resolve_exception + 交易端 resolve_as_exception。

    Args:
        deal: EX 類型的 Deal（授權由 View 層 can_resolve_exception 保證）
        resolution: 'lost' | 'destroyed' | 'found'

    Raises:
        ValidationError: 非例外交易、書籍不在例外狀態、狀態轉換不允許
    """
    if deal.deal_type != Deal.DealType.EXCEPT:
        raise ValidationError("此交易不是例外處理類型")

    if deal.shared_book.status != SharedBook.Status.EXCEPTION:
        raise ValidationError("書籍不在例外狀態")

    resolve_exception(deal.shared_book, resolution)

    if not can_proceed(deal.resolve_as_exception):
        raise ValidationError("此交易狀態無法處置例外")
    deal.resolve_as_exception()
    deal.save(update_fields=["status", "updated_at"])

    logger.info(
        "exception deal resolved",
        extra={"deal_id": deal.id, "resolution": resolution},
    )
    return deal


# ============================================================================
# 交易留言 / 面交照片
# ============================================================================


def send_deal_message(deal, sender, content):
    """
    發送交易留言（授權由 View 層 can_send_message 保證）。

    Raises:
        ValidationError: 交易已結束（CANCELLED/DONE）
    """
    if deal.status in (Deal.Status.CANCELLED, Deal.Status.DONE):
        raise ValidationError("此交易已結束，無法再發送留言。")

    return DealMessage.objects.create(deal=deal, sender=sender, content=content)


def upload_deal_photos(deal, uploader, photos, caption=""):
    """
    面交後上傳書況照片（授權由 View 層 can_upload_deal_photos 保證）。

    條件：交易為 MEETED、書籍為「開放傳遞」。

    Returns:
        list[BookPhoto]: 已建立的照片

    Raises:
        ValidationError: 流通性不符、狀態不符、照片驗證/處理失敗
    """
    if deal.shared_book.transferability != SharedBook.Transferability.TRANSFER:
        raise ValidationError("只有「開放傳遞」的書籍可以上傳書況照片。")

    if deal.status != Deal.Status.MEETED:
        raise ValidationError("此交易狀態無法上傳照片。")

    photos = check_photo_quota(0, photos, MAX_PHOTOS_PER_DEAL)
    created = []
    with transaction.atomic():
        # 鎖住交易再數，平行上傳不會一起超過上限
        Deal.objects.select_for_update().only("pk").get(pk=deal.pk)
        check_photo_quota(deal.photos.count(), photos, MAX_PHOTOS_PER_DEAL)
        for photo_file in photos:
            processed = process_book_photo(photo_file)
            created.append(
                BookPhoto.objects.create(
                    shared_book=deal.shared_book,
                    deal=deal,
                    uploader=uploader,
                    photo=processed,
                    caption=caption,
                )
            )
    return created


# ============================================================================
# FSM 狀態轉換封裝
# ============================================================================
#
# 鎖序（全部交易 service 一致）：先鎖交易，再鎖書籍。
# 借閱類交易的申請與接受，會在這之前先鎖申請者 profile（見 _lock_borrower_profile）。
# 鎖住後一律重讀，再檢查狀態，避免用過期資料覆寫同時發生的轉換。
# 同一本書的多筆交易（accept 的 BR-15 自動取消）在鎖住書之後才讀取。


def _lock_deal_and_book(deal):
    """
    依統一鎖序鎖住交易與書籍並重讀（呼叫端須在 transaction.atomic 內）。

    回傳重讀後的 deal，deal.shared_book 是已鎖住的書籍實例。
    """
    deal = Deal.objects.select_for_update().get(id=deal.id)
    deal.shared_book = SharedBook.objects.select_for_update().get(
        id=deal.shared_book_id
    )
    return deal



def _lock_borrower_profile(user_id):
    """
    鎖住借閱者的 profile（#26 借閱冊數上限的併發保護）。

    同一人的借閱申請與接受都先拿這把鎖，所以會排隊執行。這個鎖必須是
    transaction 裡的第一個查詢：正式環境的 MySQL 是 REPEATABLE READ，
    第一次一般讀取就會固定畫面；如果先讀了信用等級或交易，再鎖再數，
    後到的那筆數的是舊畫面，看不到先到那筆剛 commit 的交易，兩筆會一起通過上限。
    鎖之後才建立畫面，就看得到。

    鎖序：借閱者 profile → 交易 → 書籍。只用 user_id 鎖，不先讀 user 物件。
    """
    UserProfile.objects.select_for_update().filter(user_id=user_id).values_list(
        "pk", flat=True
    ).first()


def _assert_borrow_quota_on_accept(deal):
    """
    接受時重驗申請者的借閱冊數（#26）：申請後信用等級可能下降，
    或同一人有多筆申請同時被接受。

    只數已接受、尚未結束的借閱（RESPONDED／MEETED），還在申請中的不算；
    呼叫端（accept_deal）已在最前面鎖住申請者 profile，再鎖交易與書。
    """
    applicant = deal.applicant
    _, limits = _applicant_borrowing_limits(applicant)
    accepted = (
        Deal.objects.filter(
            applicant=applicant,
            status__in=(Deal.Status.RESPONDED, Deal.Status.MEETED),
        )
        .exclude(pk=deal.pk)
        .count()
    )
    if accepted >= limits["max_books"]:
        raise ValidationError(
            "申請者目前的信用等級只能同時借閱 "
            f"{int(limits['max_books'])} 本書，無法再接受這筆申請"
        )


@transaction.atomic
def accept_deal(deal):
    """
    回應者接受交易申請。

    使用 FSM 狀態轉換：REQUESTED → RESPONDED

    副作用（由 Signal 處理）：
    - BR-15: 同一冊書其餘 Q 狀態申請自動取消
    - 書籍狀態變更為 V（已被預約）
    - 發送通知

    Raises:
        ValidationError: 如果狀態轉換不允許
    """
    logger.info("accept_deal", extra={"deal_id": deal.id})
    # 借閱類交易先鎖申請者 profile，再鎖交易與書（#26，見 _lock_borrower_profile）。
    # 交易類別建立後不會變，用傳進來的物件判斷即可，不先查資料庫
    if deal.deal_type in BORROW_DEAL_TYPES:
        _lock_borrower_profile(deal.applicant_id)
    # 行鎖：確保接受流程原子性，防止併發接受 (Phase 1-4)
    deal = _lock_deal_and_book(deal)
    # 停權檢查放在鎖之後（停權查詢是一般讀取，放前面會凍結 MySQL 的畫面），
    # 雙方都要查：申請者停權中的借閱、轉讓也不能被接受（#16）
    assert_deal_parties_not_suspended(
        deal.deal_type, deal.responder, [deal.applicant]
    )

    if not can_proceed(deal.accept):
        raise ValidationError("只有「已請求」狀態的交易可以接受")

    # 書籍狀態可能在申請後改變（下架、被強制歸還等），先擋下來，
    # 不讓 accept 內的 FSM 轉換直接崩潰
    allowed = ACCEPT_REQUIRED_BOOK_STATUS[deal.deal_type]
    if deal.shared_book.status not in allowed:
        raise ValidationError(
            f"書籍目前狀態為「{deal.shared_book.get_status_display()}」，無法接受此交易"
        )

    if deal.deal_type in BORROW_DEAL_TYPES:
        _assert_borrow_quota_on_accept(deal)

    deal.accept()
    deal.save()

    record_exchange_event(
        shared_book=deal.shared_book,
        event_type=ExchangeEvent.EventType.DEAL_ACCEPTED,
        deal=deal,
        actor=deal.responder,
        metadata={"deal_type": deal.deal_type},
    )

    cancelled_count = len(getattr(deal, "_auto_cancelled_deals", []) or [])
    for other in getattr(deal, "_auto_cancelled_deals", []) or []:
        record_exchange_event(
            shared_book=other.shared_book,
            event_type=ExchangeEvent.EventType.DEAL_SUPERSEDED,
            deal=other,
            actor=deal.responder,
            metadata={"superseded_by_deal_id": str(deal.id)},
        )

    logger.debug(
        "deal accepted",
        extra={
            "deal_id": deal.id,
            "auto_cancelled": cancelled_count,
        },
    )
    return deal


@transaction.atomic
def decline_deal(deal):
    """
    回應者拒絕交易申請。

    使用 FSM 狀態轉換：REQUESTED → CANCELLED

    副作用：
    - EX 申請被拒絕時還原書籍狀態（見 Deal.decline）
    - 發送拒絕通知（由 Signal 處理）

    依統一鎖序（先交易後書籍）鎖住後重讀再檢查狀態。

    Raises:
        ValidationError: 如果狀態轉換不允許
    """
    logger.info("decline_deal", extra={"deal_id": deal.id})
    deal = _lock_deal_and_book(deal)
    if not can_proceed(deal.decline):
        raise ValidationError("只有「已請求」狀態的交易可以拒絕")

    deal.decline()
    deal.save()

    record_exchange_event(
        shared_book=deal.shared_book,
        event_type=ExchangeEvent.EventType.DEAL_DECLINED,
        deal=deal,
        actor=deal.responder,
        metadata={"deal_type": deal.deal_type},
    )

    logger.debug("deal declined", extra={"deal_id": deal.id})
    return deal


@transaction.atomic
def cancel_deal(deal):
    """
    申請者取消交易申請。

    使用 FSM 狀態轉換：REQUESTED → CANCELLED

    副作用：
    - BR-14: 只有 EX 會還原書籍狀態（見 Deal.cancel_request）
    - 發送取消通知（由 Signal 處理）

    依統一鎖序（先交易後書籍）鎖住後重讀，
    避免用過期的交易或書籍狀態覆寫同時發生的轉換。

    Raises:
        ValidationError: 如果狀態轉換不允許
    """
    logger.info("cancel_deal", extra={"deal_id": deal.id})
    deal = _lock_deal_and_book(deal)
    if not can_proceed(deal.cancel_request):
        raise ValidationError("只有「已請求」狀態的交易可以取消")

    deal.cancel_request()
    deal.save()

    record_exchange_event(
        shared_book=deal.shared_book,
        event_type=ExchangeEvent.EventType.DEAL_CANCELLED_REQUEST,
        deal=deal,
        actor=deal.applicant,
        metadata={"deal_type": deal.deal_type},
    )

    logger.debug("deal cancelled", extra={"deal_id": deal.id})
    return deal


def _meeting_confirm_field(deal, actor):
    """回傳 actor 在這筆交易對應的面交確認欄位名稱；非交易雙方回 None。"""
    if actor is None:
        return None
    if actor == deal.applicant:
        return "applicant_meeting_confirmed_at"
    if actor == deal.responder:
        return "responder_meeting_confirmed_at"
    return None


@transaction.atomic
def complete_meeting(deal, actor):
    """
    交易一方確認面交（#4：雙方都確認才算面交完成）。

    - 第一位確認者：只記錄確認時間，交易維持「已回應」，通知對方確認
    - 第二位確認者：狀態轉換 RESPONDED → MEETED

    轉換的副作用（由 Deal.complete_meeting 與 Signal 處理）：
    - BR-8: 變更 SharedBook.keeper
    - 書籍狀態依交易類別轉移（見 MEET_STATUS_MAP）
    - 重新計算到期日
    - 發送面交完成通知

    依統一鎖序（先交易後書籍）鎖住後重讀再檢查狀態，
    兩邊同時按確認時，後拿到鎖的那一方會看到對方的確認並完成轉換。

    Args:
        deal: 交易
        actor: 按下確認的使用者（必須是申請者或回應者）

    Raises:
        PermissionDenied: actor 不是交易雙方
        ValidationError: 狀態不允許、或 actor 已經確認過
    """
    logger.info(
        "complete_meeting",
        extra={"deal_id": deal.id, "actor_id": getattr(actor, "id", None)},
    )
    deal = _lock_deal_and_book(deal)
    if deal.status != Deal.Status.RESPONDED:
        raise ValidationError("只有「已回應」狀態的交易可以確認面交")

    field = _meeting_confirm_field(deal, actor)
    if field is None:
        raise PermissionDenied("只有交易雙方可以確認面交")
    # 接受後才停權的一方，借閱、轉讓不能完成面交拿到書（#16）
    other = deal.responder if actor == deal.applicant else deal.applicant
    assert_deal_parties_not_suspended(deal.deal_type, actor, [other])
    if getattr(deal, field):
        raise ValidationError("您已確認過面交，正在等對方確認")

    setattr(deal, field, timezone.now())

    if not can_proceed(deal.complete_meeting):
        # 對方還沒確認：只記下這一方的確認
        deal.save(update_fields=[field, "updated_at"])
        record_exchange_event(
            shared_book=deal.shared_book,
            event_type=ExchangeEvent.EventType.DEAL_MEETING_CONFIRMED,
            deal=deal,
            actor=actor,
            metadata={"deal_type": deal.deal_type},
        )
        transaction.on_commit(
            lambda: notify_meeting_confirmed_by_other(deal, actor, other)
        )
        logger.debug(
            "meeting confirmed by one side",
            extra={"deal_id": deal.id, "actor_id": actor.id},
        )
        return deal

    deal.complete_meeting()
    deal.save()

    shared_book = deal.shared_book
    record_exchange_event(
        shared_book=deal.shared_book,
        event_type=ExchangeEvent.EventType.DEAL_MEETING_COMPLETED,
        deal=deal,
        actor=actor,
        metadata={
            "deal_type": deal.deal_type,
            "due_date": str(deal.due_date) if deal.due_date else None,
        },
    )
    record_exchange_event(
        shared_book=deal.shared_book,
        event_type=ExchangeEvent.EventType.KEEPER_CHANGED,
        deal=deal,
        actor=None,
        metadata={
            "keeper_id": shared_book.keeper_id,
            "book_status": shared_book.status,
        },
    )

    logger.debug(
        "meeting completed",
        extra={
            "deal_id": deal.id,
            "book_status": shared_book.status,
            "deal_type": deal.deal_type,
        },
    )
    return deal


@transaction.atomic
def cancel_before_meeting(deal, actor):
    """
    已回應、面交還沒完成時，交易任一方取消（#4 面交卡住時的出口）。

    面交要雙方都確認才算完成；一方一直不確認時，任一方都可以取消，
    書回到交易前的狀態（見 Deal.cancel_before_meeting），不會有人被硬塞書。

    依統一鎖序（先交易後書籍）鎖住後重讀再檢查狀態：
    對方剛好按下確認、面交已完成時，取消會被擋下。

    Raises:
        PermissionDenied: actor 不是交易雙方
        ValidationError: 交易不是「已回應」
    """
    logger.info(
        "cancel_before_meeting",
        extra={"deal_id": deal.id, "actor_id": getattr(actor, "id", None)},
    )
    deal = _lock_deal_and_book(deal)
    if deal.status != Deal.Status.RESPONDED:
        raise ValidationError("只有「已回應」、還沒完成面交的交易可以取消")
    if _meeting_confirm_field(deal, actor) is None:
        raise PermissionDenied("只有交易雙方可以取消")

    deal.cancel_before_meeting()
    deal.save()

    record_exchange_event(
        shared_book=deal.shared_book,
        event_type=ExchangeEvent.EventType.DEAL_CANCELLED_BEFORE_MEETING,
        deal=deal,
        actor=actor,
        metadata={
            "deal_type": deal.deal_type,
            "book_status": deal.shared_book.status,
            "applicant_meeting_confirmed": bool(deal.applicant_meeting_confirmed_at),
            "responder_meeting_confirmed": bool(deal.responder_meeting_confirmed_at),
        },
    )
    transaction.on_commit(lambda: notify_deal_cancelled(deal, actor))

    logger.debug("deal cancelled before meeting", extra={"deal_id": deal.id})
    return deal


# ============================================================================
# 非狀態轉換的業務邏輯
# ============================================================================
#
# Note: BR-9（雙方評價後自動完成交易）的邏輯已在 rating_service.create_rating
# 內部實作，因此不再需要獨立的 complete_deal 公開函數。
# ============================================================================


@transaction.atomic
def process_book_due(deal):
    """
    處理借閱到期（由排程任務呼叫）。

    - 「閱畢即還」書籍到期 → 狀態變 R（應返還）+ 遞增逾期次數
    - 「開放傳遞」書籍到期 → 狀態變 T（可移轉）
    - BR-12: 「閱畢即還」到期前未提出還書申請即視為逾期

    依統一鎖序（先交易後書籍）鎖住後重讀，下面的檢查都用鎖住後的資料：
    排程重疊執行、或排程跑到一半時對方剛好確認歸還，都不會重複扣分或
    把剛歸還的書改成應返還。

    Note: 此函式不變更 Deal 狀態，只更新 SharedBook 狀態。
    """
    deal = _lock_deal_and_book(deal)
    if deal.status != Deal.Status.MEETED:
        logger.debug("process_book_due skipped: not MEETED", extra={"deal_id": deal.id})
        return

    # 到期日當天還在借期內，過了到期日才處理（與 is_overdue、強制歸還一致）
    if not deal.due_date or deal.due_date >= timezone.now().date():
        logger.debug("process_book_due skipped: not due yet", extra={"deal_id": deal.id})
        return

    shared_book = deal.shared_book

    # 書必須還是借閱中、而且在這筆交易的借閱者手上；
    # 否則是舊交易，不能拿去動下一位借閱者的書、扣下一位的分數
    if (
        shared_book.status != SharedBook.Status.OCCUPIED
        or shared_book.keeper_id != deal.applicant_id
    ):
        logger.debug(
            "process_book_due skipped: book not with this deal's applicant",
            extra={"deal_id": deal.id, "book_status": shared_book.status},
        )
        return

    if shared_book.transferability == SharedBook.Transferability.RETURN:
        # BR-12: 「閱畢即還」書籍到期 = 逾期
        shared_book.mark_as_overdue()

        # BR-4.2: 遞增持有者的逾期次數
        keeper = shared_book.keeper
        keeper.profile.overdue_count += 1
        keeper.profile.save(update_fields=["overdue_count", "updated_at"])

        # 更新信用積分
        from accounts.services.trust_service import update_trust_score

        update_trust_score(keeper, ledger_source=TrustScoreLedger.Source.OVERDUE_ADJUST)
    else:  # TRANSFER
        shared_book.mark_as_returned()

    shared_book.save(update_fields=["status", "updated_at"])

    logger.info(
        "book due processed",
        extra={
            "deal_id": deal.id,
            "book_id": shared_book.id,
            "new_status": shared_book.status,
            "transferability": shared_book.transferability,
        },
    )

    record_exchange_event(
        shared_book=shared_book,
        event_type=ExchangeEvent.EventType.BOOK_OVERDUE_PROCESSED,
        deal=deal,
        actor=None,
        metadata={
            "transferability": shared_book.transferability,
            "new_status": shared_book.status,
            "due_date": str(deal.due_date) if deal.due_date else None,
        },
    )

    # 通知持有者與貢獻者書籍已逾期（commit 後才寄，回滾不外發）
    transaction.on_commit(lambda: notify_book_overdue(deal))


def _return_book_on_confirm(deal, shared_book):
    """
    確認歸還時依書籍目前狀態處理（shared_book 須已上鎖）。

    - TF：結案永遠不動書（#5：傳遞交易沒有「歸還給 owner」這一步，
      書由到期排程轉回可移轉後交給下一位，呼叫端已擋下還在借期內的情況）
    - 借閱中 O → 可移轉 T，持有人回到 owner（一般歸還）
    - 應返還 R → 可移轉 T，持有人回到 owner（逾期排程跑過後的歸還）
    - RS 面交後書已在 owner 手上（暫不開放 S）→ 重新上架 T
    - RG 面交後書已在 owner 手上（暫不開放 S）→ 維持 S（owner 收回不再流通）
    """
    status = shared_book.status
    if deal.deal_type == Deal.DealType.TRANSFER:
        return
    if status in (SharedBook.Status.OCCUPIED, SharedBook.Status.RESTORABLE):
        # 書必須還在這筆交易的借閱者手上；否則是別筆交易借出的，不能動
        if shared_book.keeper_id != deal.applicant_id:
            raise ValidationError("書籍目前不在這筆交易的借閱者手上，無法確認歸還")
        shared_book.mark_as_returned()
        shared_book.keeper = shared_book.owner
        shared_book.save(update_fields=["status", "keeper", "updated_at"])
    elif (
        deal.deal_type == Deal.DealType.RESTORE
        and status == SharedBook.Status.SUSPENDED
    ):
        shared_book.list_for_transfer()
        shared_book.listed_at = timezone.now()
        shared_book.save(update_fields=["status", "listed_at", "updated_at"])
    elif (
        deal.deal_type == Deal.DealType.REGRESS
        and status == SharedBook.Status.SUSPENDED
    ):
        pass
    else:
        raise ValidationError(
            f"書籍目前狀態為「{shared_book.get_status_display()}」，無法確認歸還"
        )


@transaction.atomic
def confirm_return(deal, confirmed_by, force=False):
    """
    確認書籍歸還並重新上架。

    此函式用於書籍歸還流程：
    1. 借閱者完成閱讀，歸還書籍給收書方
    2. 收書方確認收到書籍後，可將書籍重新上架

    Args:
        deal: Deal 物件，必須為 MEETED 狀態
        confirmed_by: 確認歸還的使用者
        force: 是否強制歸還（強制歸還僅限逾期後由收書方發起，跳過評價）

    Returns:
        Deal: 更新後的交易物件

    Raises:
        ValidationError: 如果交易狀態不符或權限不足
    """
    logger.info(
        "confirm_return",
        extra={
            "deal_id": deal.id,
            "confirmed_by_id": confirmed_by.id,
            "force": force,
        },
    )
    # 行鎖：確保歸還流程與書籍狀態更新原子性。
    # 依統一鎖序（先交易後書籍），狀態檢查放在鎖住重讀之後
    deal = _lock_deal_and_book(deal)
    shared_book = deal.shared_book

    # 狀態檢查：只有 MEETED 狀態可以確認歸還
    if deal.status != Deal.Status.MEETED:
        raise ValidationError("只有「已面交」狀態的交易可以確認歸還")

    if deal.deal_type == Deal.DealType.EXCEPT:
        raise ValidationError("例外處理交易由擁有者處置結案，不走確認歸還")

    # 權限檢查：依交易類別決定誰能確認（判定單一來源見 can_confirm_return）
    if not can_confirm_return(deal, confirmed_by, force=force):
        if force:
            raise ValidationError("只有收書方可以強制確認歸還")
        raise ValidationError("您不是這筆交易可以確認歸還的一方")

    # #5：傳遞交易在借期內書還在現任持有者手上，不能結案
    # （結案也不會把書收回，見 _return_book_on_confirm）
    if not force and transfer_close_blocked(deal):
        raise ValidationError(
            "傳遞交易要等借期到了、書轉回可移轉後才能結案；結案不會把書收回"
        )

    # 一般模式：雙方完成互評才可確認歸還（強制模式跳過，由系統代評）
    if not force and not deal.both_parties_rated:
        raise ValidationError(
            "請先完成互評後再確認歸還。若對方遲遲不評價，您可以使用強制歸還。"
        )

    # 檢查是否為「閱畢即還」模式（或是開放傳遞中的傳遞交易）
    if (
        shared_book.transferability != SharedBook.Transferability.RETURN
        and deal.deal_type not in (Deal.DealType.TRANSFER, Deal.DealType.REGRESS)
    ):
        raise ValidationError("只有閱畢即還書籍或開放傳遞的歸還/傳遞交易可以確認歸還")

    # 強制歸還的物理限制：
    if force:
        # 1. 徹底移除「開放傳遞(TRANSFER)」的強制歸還權限
        if deal.deal_type == Deal.DealType.TRANSFER:
            raise ValidationError(
                "開放傳遞交易不支援強制歸還，若未評價將由系統排程自動代評"
            )

        # 2. 其他交易（LOAN/RESTORE/REGRESS）必須逾期才能強制歸還
        if deal.deal_type in (
            Deal.DealType.LOAN,
            Deal.DealType.RESTORE,
            Deal.DealType.REGRESS,
        ):
            if not deal.due_date:
                raise ValidationError("無到期日的交易無法執行強制歸還")

            # 若當下日期 <= 到期日，代表還沒逾期
            if timezone.now().date() <= deal.due_date:
                raise ValidationError(
                    "交易尚未逾期，請等待對方評價，或等待到期後再強制歸還"
                )

    # 強制歸還：自動補齊未完成評價（系統代評 3 星）
    if force:
        from deals.services.rating_service import create_rating

        if not deal.applicant_rated:
            create_rating(
                deal, deal.applicant, 3, 3, 3, "系統代評：逾期強制歸還自動補齊"
            )
            deal.refresh_from_db(fields=["applicant_rated", "responder_rated"])

        if not deal.responder_rated:
            create_rating(
                deal, deal.responder, 3, 3, 3, "系統代評：逾期強制歸還自動補齊"
            )
            deal.refresh_from_db(fields=["applicant_rated", "responder_rated"])

    _return_book_on_confirm(deal, shared_book)

    record_exchange_event(
        shared_book=shared_book,
        event_type=ExchangeEvent.EventType.DEAL_CONFIRM_RETURN,
        deal=deal,
        actor=confirmed_by,
        metadata={
            "force": force,
            "deal_type": deal.deal_type,
        },
    )
    record_exchange_event(
        shared_book=shared_book,
        event_type=ExchangeEvent.EventType.KEEPER_CHANGED,
        deal=deal,
        actor=confirmed_by,
        metadata={
            "keeper_id": shared_book.keeper_id,
            "note": "return_to_owner",
        },
    )

    # 按下歸還完成按鈕後，交易正式結束
    if can_proceed(deal.complete):
        deal.complete()
        deal.save()

        record_exchange_event(
            shared_book=shared_book,
            event_type=ExchangeEvent.EventType.DEAL_COMPLETED,
            deal=deal,
            actor=None,
            metadata={"deal_type": deal.deal_type},
        )

        # 交易完成，更新雙方信用積分
        from accounts.services.trust_service import update_trust_score

        update_trust_score(
            deal.applicant,
            ledger_source=TrustScoreLedger.Source.DEAL_COMPLETED,
        )
        update_trust_score(
            deal.responder,
            ledger_source=TrustScoreLedger.Source.DEAL_COMPLETED,
        )

        logger.info(
            "return confirmed, deal completed",
            extra={
                "deal_id": deal.id,
                "force": force,
                "book_id": shared_book.id,
            },
        )

    return deal


# ============================================================================
# 停權（#16）
# ============================================================================

# 停權中不能發起或接受的交易類型：借閱、轉讓。
# 返還（RS）、回歸（RG）、例外處理（EX）是讓書回到原處的流程，停權中仍可進行。
SUSPENSION_BLOCKED_DEAL_TYPES = (Deal.DealType.LOAN, Deal.DealType.TRANSFER)

OTHER_PARTY_SUSPENDED_MESSAGE = "對方帳號目前停權中，暫時不能進行借閱或轉讓。"


def assert_deal_parties_not_suspended(deal_type, actor, others):
    """
    借閱、轉讓的雙方都不能是停權中（#16）。

    actor 是這次操作的人，停權時顯示停權說明；others 是交易另一方，
    停權時顯示對方停權。其他交易類別（返還、回歸、例外處理）不擋。
    """
    if deal_type not in SUSPENSION_BLOCKED_DEAL_TYPES:
        return
    if actor is not None and is_suspended(actor, fresh=True):
        raise ValidationError(SUSPENDED_MESSAGE)
    for user in others:
        if user is not None and is_suspended(user, fresh=True):
            raise ValidationError(OTHER_PARTY_SUSPENDED_MESSAGE)


def cancel_pending_deals_for_suspension(user):
    """
    使用者被停權時，取消他參與、還沒面交的借閱／轉讓交易，並通知對方。

    - 申請中：他是申請者就取消申請，他是回應者就婉拒
    - 已回應：以他的身分走面交前取消
    已面交的交易保留，讓書可以完成歸還。

    Returns:
        int: 取消的交易數
    """
    pending = (
        Deal.objects.filter(
            deal_type__in=SUSPENSION_BLOCKED_DEAL_TYPES,
            status__in=[Deal.Status.REQUESTED, Deal.Status.RESPONDED],
        )
        .filter(Q(applicant=user) | Q(responder=user))
        .select_related("shared_book")
    )
    count = 0
    for deal in pending:
        if deal.status == Deal.Status.REQUESTED:
            if deal.applicant_id == user.pk:
                cancel_deal(deal)
            else:
                decline_deal(deal)
        else:
            cancel_before_meeting(deal, user)
        count += 1
    if count:
        logger.info(
            "pending deals cancelled for suspension",
            extra={"user_id": user.pk, "count": count},
        )
    return count
