"""
書籍時間線服務 - 處理書籍詳情頁面的時間線事件邏輯

遵循單一職責原則，將複雜的時間線構建邏輯從視圖中分離出來。
"""

import logging
from typing import Dict, List, Any, Optional

from django.db.models import Q, QuerySet
from django.contrib.auth import get_user_model

from accounts.services.display_name_service import display_name_for
from books.models import SharedBook, BookPhoto
from deals.models import Deal, LoanExtension, ExchangeEvent
from deals.rules import deal_party_q
from core.constants import MAX_PHOTOS_PER_BOOK

User = get_user_model()

logger = logging.getLogger(__name__)


class BookTimelineService:
    """書籍時間線事件服務"""

    @staticmethod
    def visible_deal_ids(book: SharedBook, viewer) -> set:
        """
        viewer 看得到的這本書的交易 id（#13）。

        交易當事人（applicant／responder／書籍 owner，見 deals.rules.is_deal_party）
        才看得到該筆交易的事件、延長與面交照片；其他人只看得到與交易無關的
        上架事件與書況照片。未登入者一筆都看不到。
        """
        if viewer is None or not getattr(viewer, "is_authenticated", False):
            return set()
        return set(
            Deal.objects.filter(shared_book=book)
            .filter(deal_party_q(viewer))
            .values_list("pk", flat=True)
        )

    @staticmethod
    def get_timeline_events(book: SharedBook, *, viewer) -> List[Dict[str, Any]]:
        """
        取得 viewer 看得到的書籍時間線事件

        Args:
            book: SharedBook 實例
            viewer: 正在看的使用者（可為 AnonymousUser 或 None）；
                    只有交易當事人看得到該筆交易的事件

        Returns:
            按時間排序的時間線事件列表（新到舊）
        """
        timeline_events = []
        deal_ids = BookTimelineService.visible_deal_ids(book, viewer)

        # 1. 書籍上架事件
        timeline_events.extend(BookTimelineService._get_listing_events(book))

        has_exchange_audit = ExchangeEvent.objects.filter(shared_book=book).exists()

        # 2. 持久化交換事件（有新紀錄後優先於向下相容推導）
        timeline_events.extend(
            BookTimelineService._get_exchange_events(book, deal_ids)
        )

        # 3. 交易／延長（僅在尚無稽核事件時推導，以免重複）
        if not has_exchange_audit:
            timeline_events.extend(BookTimelineService._get_deal_events(book, deal_ids))
            timeline_events.extend(
                BookTimelineService._get_extension_events(book, deal_ids)
            )

        # 4. 書況照片上傳事件
        timeline_events.extend(BookTimelineService._get_photo_events(book, deal_ids))

        # 按時間排序（新到舊）
        timeline_events.sort(key=lambda x: x["time"], reverse=True)

        logger.debug(
            "timeline events built",
            extra={
                "book_id": book.id,
                "event_count": len(timeline_events),
            },
        )
        return timeline_events

    @staticmethod
    def _get_exchange_events(book: SharedBook, deal_ids: set) -> List[Dict[str, Any]]:
        qs = (
            ExchangeEvent.objects.filter(shared_book=book)
            .filter(Q(deal__isnull=True) | Q(deal__in=deal_ids))
            .select_related("actor__profile", "deal")
        )
        if not qs.exists():
            return []

        events = []
        for ev in qs.order_by("created_at"):
            events.append(
                {
                    "type": "exchange_event",
                    "sub_type": ev.event_type,
                    "time": ev.created_at,
                    "title": ev.get_event_type_display(),
                    "description": BookTimelineService._format_exchange_event(ev),
                    "user": ev.actor,
                    "deal": ev.deal,
                }
            )
        return events

    @staticmethod
    def _format_exchange_event(ev: ExchangeEvent) -> str:
        meta = ev.metadata or {}
        parts = []
        if ev.deal_id:
            parts.append(f"交易 #{str(ev.deal_id)[:8]}…")
        if ev.actor_id:
            parts.append(
                BookTimelineService._format_user_display(ev.actor).replace(
                    "分享了這本書", "操作"
                )
            )
        extra = meta.get("deal_type") or meta.get("note")
        if extra:
            parts.append(str(extra))
        return " · ".join(parts) if parts else ev.get_event_type_display()

    @staticmethod
    def _get_listing_events(book: SharedBook) -> List[Dict[str, Any]]:
        """取得書籍上架事件"""
        if not book.listed_at:
            return []

        return [
            {
                "type": "listed",
                "time": book.listed_at,
                "title": "書籍上架",
                "description": BookTimelineService._format_user_display(book.owner),
                "user": book.owner,
            }
        ]

    @staticmethod
    def _get_deal_events(book: SharedBook, deal_ids: set) -> List[Dict[str, Any]]:
        """取得交易相關事件（只含 viewer 是當事人的交易）"""
        deals = (
            Deal.objects.filter(shared_book=book, pk__in=deal_ids)
            .select_related("applicant__profile", "responder__profile")
            .order_by("created_at")
        )

        events = []
        for deal in deals:
            # 交易申請事件
            if deal.status in [
                Deal.Status.REQUESTED,
                Deal.Status.RESPONDED,
                Deal.Status.MEETED,
                Deal.Status.DONE,
            ]:
                events.append(
                    {
                        "type": "deal_created",
                        "time": deal.created_at,
                        "title": f"{deal.get_deal_type_display()}申請",
                        "description": BookTimelineService._format_deal_creation_description(
                            deal
                        ),
                        "user": deal.applicant,
                        "deal": deal,
                    }
                )

            # 面交完成事件
            if deal.status in [Deal.Status.MEETED, Deal.Status.DONE]:
                events.append(
                    {
                        "type": "deal_meeted",
                        "time": deal.updated_at,
                        "title": "面交完成",
                        "description": BookTimelineService._format_meeting_completion_description(
                            deal
                        ),
                        "user": deal.applicant,
                        "deal": deal,
                    }
                )

            # 交易完成事件
            if deal.status == Deal.Status.DONE:
                events.append(
                    {
                        "type": "deal_done",
                        "time": deal.updated_at,
                        "title": "交易完成",
                        "description": "雙方已完成評價",
                        "deal": deal,
                    }
                )

        return events

    @staticmethod
    def _get_extension_events(book: SharedBook, deal_ids: set) -> List[Dict[str, Any]]:
        """取得延長借閱事件（只含 viewer 是當事人的交易）"""
        extensions = (
            LoanExtension.objects.filter(deal__shared_book=book, deal__in=deal_ids)
            .select_related("requested_by__profile", "approved_by__profile")
            .order_by("created_at")
        )

        events = []
        for ext in extensions:
            status_display = (
                "（已核准）"
                if ext.status == "APPROVED"
                else f"（{ext.get_status_display()}）"
            )

            events.append(
                {
                    "type": "extension",
                    "time": ext.created_at,
                    "title": "延長借閱",
                    "description": f"延長 {ext.extra_days} 天{status_display}",
                    "user": ext.requested_by,
                }
            )

        return events

    @staticmethod
    def _get_photo_events(book: SharedBook, deal_ids: set) -> List[Dict[str, Any]]:
        """取得書況照片上傳事件（面交照片只給該交易當事人）"""
        book_photos = (
            BookPhoto.objects.filter(shared_book=book)
            .filter(Q(deal__isnull=True) | Q(deal__in=deal_ids))
            .select_related("uploader__profile", "deal")
            .order_by("-created_at")
        )

        events = []
        for photo in book_photos:
            description = BookTimelineService._format_photo_description(photo)

            events.append(
                {
                    "type": "photo_upload",
                    "time": photo.created_at,
                    "title": "書況照片",
                    "description": description,
                    "user": photo.uploader,
                    "photo": photo,
                    "deal": photo.deal,
                }
            )

        return events

    @staticmethod
    def get_book_photos(book: SharedBook, *, viewer) -> QuerySet[BookPhoto]:
        """
        取得 viewer 看得到的書籍照片（限制數量）

        Args:
            book: SharedBook 實例
            viewer: 正在看的使用者；面交照片只給該交易當事人

        Returns:
            照片 QuerySet（已限制數量）
        """
        deal_ids = BookTimelineService.visible_deal_ids(book, viewer)
        return book.photos.filter(Q(deal__isnull=True) | Q(deal__in=deal_ids))[
            :MAX_PHOTOS_PER_BOOK
        ]

    @staticmethod
    def check_wishlist_status(user: Optional[User], official_book_id: int) -> bool:
        """
        檢查用戶是否已將書籍加入願望清單

        Args:
            user: 用戶實例（可為 None）
            official_book_id: OfficialBook 的 ID

        Returns:
            True 表示已在願望清單中
        """
        if not user or not user.is_authenticated:
            return False

        from books.models import WishListItem

        return WishListItem.objects.filter(
            user=user,
            official_book_id=official_book_id,
        ).exists()

    @staticmethod
    def _format_user_display(user: User) -> str:
        """格式化用戶顯示名稱"""
        return f"{display_name_for(user)} 分享了這本書"

    @staticmethod
    def _format_deal_creation_description(deal: Deal) -> str:
        """格式化交易創建描述"""
        user_display = BookTimelineService._format_user_display(deal.applicant).replace(
            "分享了這本書", f"發起了{deal.get_deal_type_display()}"
        )
        return user_display

    @staticmethod
    def _format_meeting_completion_description(deal: Deal) -> str:
        """格式化面交完成描述"""
        user_display = BookTimelineService._format_user_display(deal.applicant).replace(
            "分享了這本書", "已收到書籍"
        )
        return f"書籍已交給 {user_display}"

    @staticmethod
    def _format_photo_description(photo: BookPhoto) -> str:
        """格式化照片描述"""
        description = BookTimelineService._format_user_display(photo.uploader).replace(
            "分享了這本書", "上傳了書況照片"
        )

        if photo.caption:
            description += f"：{photo.caption}"

        if photo.deal:
            description += f"（{photo.deal.get_deal_type_display()}）"

        return description
