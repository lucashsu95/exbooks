import re
import secrets
from typing import Any, Dict, Optional

from django.core.cache import cache


class ConsentStore:
    """
    待確認 tool 執行的 server-side 綁定。

    Orchestrator 在發 consent_required 前把 args 存進 cache（token 為
    one-shot），ConsentView 執行時只信任 store 裡的 args，client 送的
    args 一律忽略。TTL 過期等同未確認。
    """

    CACHE_PREFIX = "ai_consent:"
    TTL = 600
    # secrets.token_urlsafe(32) 固定是 43 個 base64url 字元（#20）
    TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{43}")

    @classmethod
    def create(cls, user_id: Any, tool: str, args: Dict[str, Any]) -> str:
        token = secrets.token_urlsafe(32)
        cache.set(
            f"{cls.CACHE_PREFIX}{token}",
            {"user_id": user_id, "tool": tool, "args": args},
            cls.TTL,
        )
        return token

    @classmethod
    def consume(cls, user_id: Any, token: Optional[str]) -> Optional[Dict[str, Any]]:
        """
        取回並銷毀（one-shot）；token 缺失、格式不對、不存在或 user 不符都回 None。

        格式不對或 token 不存在時完全不寫 cache（#20）：以前任何偽造 token 都會
        寫一筆 claimed key，大量送出可以把其他人的 consent、對話紀錄與限流
        計數擠出 cache。
        """
        if not isinstance(token, str) or not cls.TOKEN_RE.fullmatch(token):
            return None
        key = f"{cls.CACHE_PREFIX}{token}"
        payload = cache.get(key)
        if payload is None or payload["user_id"] != user_id:
            return None
        # 確認是自己的 token 才宣告：add() 具 SET NX 語義（Redis/LocMem 皆原子），
        # 並發雙 POST 只有一筆能宣告成功（Django 5.2 尚無 get_delete）
        if not cache.add(f"{key}:claimed", True, cls.TTL):
            return None
        cache.delete(key)
        return payload
