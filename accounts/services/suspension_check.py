"""
停權判斷（#16）。不 import 其他 service，給 middleware、JWT 驗證、各 app 的
service 共用，避免循環 import。
"""

SUSPENDED_MESSAGE = (
    "你的帳號目前停權中，只能提出申訴、查看通知、匯出資料，以及完成手上書籍的歸還。"
)


def is_suspended(user, fresh: bool = False) -> bool:
    """已登入且目前停權中（暫時停權依結束時間判斷，期滿即不算）。

    middleware 每個請求都拿到新的 user，用快取的 profile 就好；
    service 收到的 user 物件可能是停權前就載入的，傳 fresh=True 從資料庫重讀。
    """
    if not getattr(user, "is_authenticated", False):
        return False
    if fresh:
        from accounts.models import UserProfile

        profile = UserProfile.objects.filter(user_id=user.pk).first()
    else:
        profile = getattr(user, "profile", None)
    return bool(profile is not None and profile.is_currently_suspended)
