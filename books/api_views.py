from rest_framework import viewsets, status
from rest_framework.permissions import IsAuthenticatedOrReadOnly, IsAuthenticated
from rest_framework.response import Response
from rest_framework.decorators import action
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from rest_framework.exceptions import PermissionDenied, ValidationError
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework import filters
from books.models.official_book import OfficialBook
from books.models.shared_book import SharedBook
from books.serializers import (
    OfficialBookSerializer,
    PublicSharedBookSerializer,
    SharedBookSerializer,
)
from books.services import book_service


class OfficialBookViewSet(viewsets.ReadOnlyModelViewSet):
    """
    API endpoint that allows OfficialBooks to be viewed and searched.
    """

    queryset = OfficialBook.objects.all().order_by("id")
    serializer_class = OfficialBookSerializer
    permission_classes = [IsAuthenticatedOrReadOnly]
    filter_backends = [DjangoFilterBackend, filters.SearchFilter]
    search_fields = ["title", "author", "isbn"]


class _SharedBookSearchFilter(filters.SearchFilter):
    """未登入不能用 condition_description 搜尋（避免拿搜尋結果反推取書地點）。"""

    def get_search_fields(self, view, request):
        if not request.user.is_authenticated:
            return getattr(view, "anonymous_search_fields", None)
        return super().get_search_fields(view, request)


class SharedBookViewSet(viewsets.ModelViewSet):
    """
    API endpoint for managing SharedBooks.

    未登入只能讀，而且只看得到可移轉（T）的書，回傳欄位不含持有者身分與
    condition_description（與公開書單頁 books/views_public.py 同一標準）。
    """

    queryset = (
        SharedBook.objects.select_related(
            "official_book", "owner__profile", "keeper__profile"
        )
        .all()
        .order_by("-listed_at")
    )
    serializer_class = SharedBookSerializer
    permission_classes = [IsAuthenticatedOrReadOnly]
    filter_backends = [DjangoFilterBackend, _SharedBookSearchFilter]
    search_fields = [
        "official_book__title",
        "official_book__author",
        "condition_description",
    ]
    anonymous_search_fields = [
        "official_book__title",
        "official_book__author",
    ]

    def get_queryset(self):
        queryset = super().get_queryset()
        if not self.request.user.is_authenticated:
            queryset = queryset.filter(status=SharedBook.Status.TRANSFERABLE)
        return queryset

    def get_serializer_class(self):
        if not self.request.user.is_authenticated:
            return PublicSharedBookSerializer
        return super().get_serializer_class()

    def get_permissions(self):
        if self.action in ["create", "update", "partial_update", "destroy"]:
            return [IsAuthenticated()]
        return super().get_permissions()

    def perform_update(self, serializer):
        # Ensure only the owner can update the book
        if serializer.instance.owner != self.request.user:
            raise PermissionDenied("Only the owner can update this book.")
        # 與 Web 端 update_book 同一規則：有進行中交易時不能改流通方式（#11）
        with transaction.atomic():
            try:
                book_service.assert_terms_change_allowed(
                    serializer.instance,
                    serializer.validated_data.get("transferability"),
                )
            except DjangoValidationError as e:
                raise ValidationError({"transferability": e.messages}) from e
            serializer.save()

    def perform_destroy(self, instance):
        # 與 Web 端 book_delete 一致：僅 owner 可刪除
        if instance.owner != self.request.user:
            raise PermissionDenied("Only the owner can delete this book.")
        instance.delete()

    @action(detail=True, methods=["post"], permission_classes=[IsAuthenticated])
    def list_for_transfer(self, request, pk=None):
        """
        Mark the book as transferable (T).
        """
        book = self.get_object()
        if book.owner != request.user:
            return Response(
                {"error": "Only the owner can perform this action."},
                status=status.HTTP_403_FORBIDDEN,
            )

        try:
            book_service.list_book(book)
            # The service might handle the transition.
            # According to models.py, we should use the FSM transition method.
            # If book_service.list_book already calls book.list_for_transfer(), it's fine.
            return Response(
                {"status": "Book listed for transfer successfully."},
                status=status.HTTP_200_OK,
            )
        except Exception as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=["post"], permission_classes=[IsAuthenticated])
    def suspend(self, request, pk=None):
        """
        Suspend the book (S).
        """
        book = self.get_object()
        if book.owner != request.user:
            return Response(
                {"error": "Only the owner can perform this action."},
                status=status.HTTP_403_FORBIDDEN,
            )

        try:
            book_service.suspend_book(book)
            return Response(
                {"status": "Book suspended successfully."}, status=status.HTTP_200_OK
            )
        except Exception as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
