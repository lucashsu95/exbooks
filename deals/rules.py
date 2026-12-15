import rules


# Predicates
@rules.predicate
def is_applicant(user, deal):
    return deal is not None and user == deal.applicant


@rules.predicate
def is_responder(user, deal):
    return deal is not None and user == deal.responder


@rules.predicate
def is_owner(user, deal):
    return deal is not None and user == deal.shared_book.owner


@rules.predicate
def is_keeper(user, deal):
    return deal is not None and user == deal.shared_book.keeper


@rules.predicate
def is_force_return_receiver(user, deal):
    from .services import deal_service

    return deal is not None and user == deal_service.get_force_return_receiver(deal)


@rules.predicate
def is_involved(user, deal):
    return is_applicant(user, deal) | is_responder(user, deal)


# 交易當事人（見 GLOSSARY）：applicant / responder / 書籍 owner。
# 交易詳情、子路由可見性、留言、面交照片、API 可見範圍都用這一條規則；
# 查詢集版本見 deal_party_q（欄位清單須與此一致）。
#
# 「書籍目前的 keeper」不算當事人：交易當下的持有者一定是 applicant 或
# responder（LN/EX 由 keeper 發起或回應、RS/TF/RG 同理），多加 keeper
# 只會讓「之後才拿到書的人」看到以前每一筆交易的私訊與面交照片。
is_deal_party = is_involved | is_owner


def deal_party_q(user, prefix=""):
    """is_deal_party 的 queryset 版本；prefix 例如 "deal__"。"""
    from django.db.models import Q

    return (
        Q(**{f"{prefix}applicant": user})
        | Q(**{f"{prefix}responder": user})
        | Q(**{f"{prefix}shared_book__owner": user})
    )


# Deal permissions
rules.add_perm("deals.can_view_deal", is_deal_party)
rules.add_perm("deals.can_accept_deal", is_responder)
rules.add_perm("deals.can_decline_deal", is_responder)
rules.add_perm("deals.can_cancel_deal", is_applicant)

rules.add_perm("deals.can_complete_meeting", is_involved)
# 面交卡住時的出口：已回應、還沒完成面交的交易，雙方任一方都可以取消
rules.add_perm("deals.can_cancel_before_meeting", is_involved)
rules.add_perm("deals.can_send_message", is_deal_party)
rules.add_perm("deals.can_rate_deal", is_involved)

# Extension permissions
rules.add_perm("deals.can_request_extension", is_applicant)


# For extensions, the object passed might be the Extension object or the Deal.
# The plan says "can_request_extension, can_approve_extension, etc."
# Let's create predicates for LoanExtension
@rules.predicate
def is_extension_applicant(user, extension):
    return extension is not None and user == extension.requested_by


@rules.predicate
def is_extension_reviewer(user, extension):
    if extension is None:
        return False
    # delegate 到 service 單一來源，不另寫身分規則
    from .services import extension_service

    return extension_service.is_owner_or_keeper_reviewer(
        extension.deal.shared_book, user
    )


rules.add_perm("deals.can_approve_extension", is_extension_reviewer)
rules.add_perm("deals.can_reject_extension", is_extension_reviewer)
rules.add_perm("deals.can_cancel_extension", is_extension_applicant)


# Return permissions
@rules.predicate
def is_return_confirmer(user, deal):
    if deal is None:
        return False
    # delegate 到 service 單一來源（非強制語意）
    from .services import deal_service

    return deal_service.can_confirm_return(deal, user)


rules.add_perm("deals.can_confirm_return", is_return_confirmer)
rules.add_perm("deals.can_force_return", is_force_return_receiver)


# Upload photos
@rules.predicate
def can_upload_photos(user, deal):
    # Only keeper can upload photos
    return deal is not None and user == deal.shared_book.keeper


rules.add_perm("deals.can_upload_deal_photos", can_upload_photos)


@rules.predicate
def is_book_keeper(user, book):
    return book is not None and user == book.keeper


@rules.predicate
def is_book_owner(user, book):
    return book is not None and user == book.owner


rules.add_perm("deals.can_create_exception", is_book_keeper)
rules.add_perm("deals.can_resolve_exception", is_book_owner)


# ============================================================================
# 交易發起（book-scoped）：delegate 到 deals service 的單一來源
# （validate_deal_applicant），rules 端不另寫身分規則。
# ============================================================================


def _can_initiate(user, book, deal_type):
    from django.core.exceptions import PermissionDenied, ValidationError

    from .services import deal_service

    if book is None:
        return False
    try:
        deal_service.validate_deal_applicant(user, book, deal_type)
        return True
    except (PermissionDenied, ValidationError):
        return False


@rules.predicate
def can_initiate_loan(user, book):
    return _can_initiate(user, book, "LN")


@rules.predicate
def can_initiate_transfer(user, book):
    return _can_initiate(user, book, "TF")


@rules.predicate
def can_initiate_restore(user, book):
    return _can_initiate(user, book, "RS")


@rules.predicate
def can_initiate_regress(user, book):
    return _can_initiate(user, book, "RG")


@rules.predicate
def can_initiate_except(user, book):
    return _can_initiate(user, book, "EX")


rules.add_perm("deals.can_initiate_loan", can_initiate_loan)
rules.add_perm("deals.can_initiate_transfer", can_initiate_transfer)
rules.add_perm("deals.can_initiate_restore", can_initiate_restore)
rules.add_perm("deals.can_initiate_regress", can_initiate_regress)
rules.add_perm("deals.can_initiate_except", can_initiate_except)
