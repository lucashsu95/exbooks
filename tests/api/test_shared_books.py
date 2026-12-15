import pytest
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from tests.api._auth import mark_email_verified
from django.contrib.auth import get_user_model
from books.models.official_book import OfficialBook
from books.models.shared_book import SharedBook

User = get_user_model()


@pytest.mark.django_db
class TestSharedBookAPI:
    def setup_method(self):
        self.client = APIClient()
        self.user = User.objects.create_user(
            username="bookowner", password="password123", email="owner@example.com"
        )
        mark_email_verified(self.user)
        self.other_user = User.objects.create_user(
            username="otheruser", password="password123", email="other@example.com"
        )
        mark_email_verified(self.other_user)

        self.off_book = OfficialBook.objects.create(
            isbn="1112223334445", title="Shared Book Title", author="Shared Author"
        )
        self.shared_book = SharedBook.objects.create(
            official_book=self.off_book,
            owner=self.user,
            keeper=self.user,
            status=SharedBook.Status.SUSPENDED,
            condition_description="Good condition",
        )

    def test_list_shared_books(self):
        self.client.force_authenticate(user=self.user)
        url = reverse("books:shared-list")
        response = self.client.get(url)
        assert response.status_code == status.HTTP_200_OK
        if "results" in response.data:
            assert len(response.data["results"]) >= 1
            assert (
                response.data["results"][0]["official_book"]["title"]
                == "Shared Book Title"
            )
        else:
            assert len(response.data) >= 1
            assert response.data[0]["official_book"]["title"] == "Shared Book Title"

    def test_get_shared_book_detail(self):
        self.client.force_authenticate(user=self.user)
        url = reverse("books:shared-detail", kwargs={"pk": self.shared_book.pk})
        response = self.client.get(url)
        assert response.status_code == status.HTTP_200_OK
        assert response.data["official_book"]["title"] == "Shared Book Title"

    def test_list_for_transfer_action(self):
        # Authenticate as owner
        token_url = reverse("token_obtain_pair")
        token_res = self.client.post(
            token_url, {"username": "bookowner", "password": "password123"}
        )
        token = token_res.data["access"]
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

        url = reverse(
            "books:shared-list-for-transfer", kwargs={"pk": self.shared_book.pk}
        )
        response = self.client.post(url)

        assert response.status_code == status.HTTP_200_OK
        self.shared_book.refresh_from_db()
        assert self.shared_book.status == SharedBook.Status.TRANSFERABLE

    def test_suspend_action(self):
        # Correctly transition to TRANSFERABLE first using FSM method
        self.shared_book.list_for_transfer()
        self.shared_book.save()

        # Authenticate as owner
        token_url = reverse("token_obtain_pair")
        token_res = self.client.post(
            token_url, {"username": "bookowner", "password": "password123"}
        )
        token = token_res.data["access"]
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

        url = reverse("books:shared-suspend", kwargs={"pk": self.shared_book.pk})
        response = self.client.post(url)

        assert response.status_code == status.HTTP_200_OK
        self.shared_book.refresh_from_db()
        assert self.shared_book.status == SharedBook.Status.SUSPENDED

    def test_unauthorized_action(self):
        # Authenticate as other user
        token_url = reverse("token_obtain_pair")
        token_res = self.client.post(
            token_url, {"username": "otheruser", "password": "password123"}
        )
        token = token_res.data["access"]
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

        url = reverse(
            "books:shared-list-for-transfer", kwargs={"pk": self.shared_book.pk}
        )
        response = self.client.post(url)

        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_update_shared_book_by_owner(self):
        # Authenticate as owner
        token_url = reverse("token_obtain_pair")
        token_res = self.client.post(
            token_url, {"username": "bookowner", "password": "password123"}
        )
        token = token_res.data["access"]
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

        url = reverse("books:shared-detail", kwargs={"pk": self.shared_book.pk})
        response = self.client.patch(url, {"condition_description": "Slightly worn"})

        assert response.status_code == status.HTTP_200_OK
        self.shared_book.refresh_from_db()
        assert self.shared_book.condition_description == "Slightly worn"


PRIVATE_FIELDS = {
    "owner",
    "owner_nickname",
    "keeper",
    "keeper_nickname",
    "book_set",
    "condition_description",
}


def _results(response):
    return response.data["results"] if "results" in response.data else response.data


@pytest.mark.django_db
class TestSharedBookAnonymousAPI:
    """#10：未登入只看得到可移轉（T）的書，且不含持有者身分與 condition_description。"""

    def setup_method(self):
        self.client = APIClient()
        self.owner = User.objects.create_user(
            username="anonowner", password="password123", email="anonowner@example.com"
        )
        mark_email_verified(self.owner)
        self.off_book = OfficialBook.objects.create(
            isbn="9990001112223", title="Anon Visible Title", author="Anon Author"
        )
        self.books = {
            code: SharedBook.objects.create(
                official_book=self.off_book,
                owner=self.owner,
                keeper=self.owner,
                status=code,
                condition_description=f"取書地點：宿舍 A 棟／{code}",
            )
            for code in (
                SharedBook.Status.TRANSFERABLE,
                SharedBook.Status.SUSPENDED,
                SharedBook.Status.RESERVED,
                SharedBook.Status.OCCUPIED,
                SharedBook.Status.EXCEPTION,
            )
        }
        self.list_url = reverse("books:shared-list")

    def _detail_url(self, code):
        return reverse("books:shared-detail", kwargs={"pk": self.books[code].pk})

    def test_anonymous_list_only_transferable(self):
        response = self.client.get(self.list_url)
        assert response.status_code == status.HTTP_200_OK
        ids = {item["id"] for item in _results(response)}
        assert ids == {str(self.books[SharedBook.Status.TRANSFERABLE].pk)}

    def test_anonymous_list_hides_private_fields(self):
        response = self.client.get(self.list_url)
        for item in _results(response):
            assert PRIVATE_FIELDS.isdisjoint(item.keys())
            assert item["official_book"]["title"] == "Anon Visible Title"

    def test_anonymous_detail_transferable_hides_private_fields(self):
        response = self.client.get(self._detail_url(SharedBook.Status.TRANSFERABLE))
        assert response.status_code == status.HTTP_200_OK
        assert PRIVATE_FIELDS.isdisjoint(response.data.keys())
        assert "宿舍" not in str(response.data)

    @pytest.mark.parametrize(
        "code",
        [
            SharedBook.Status.SUSPENDED,
            SharedBook.Status.RESERVED,
            SharedBook.Status.OCCUPIED,
            SharedBook.Status.EXCEPTION,
        ],
    )
    def test_anonymous_detail_non_transferable_404(self, code):
        response = self.client.get(self._detail_url(code))
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_anonymous_search_ignores_condition_description(self):
        response = self.client.get(self.list_url, {"search": "宿舍"})
        assert response.status_code == status.HTTP_200_OK
        assert _results(response) == []

    def test_anonymous_search_by_title_still_works(self):
        response = self.client.get(self.list_url, {"search": "Anon Visible"})
        assert len(_results(response)) == 1

    def test_anonymous_cannot_write(self):
        response = self.client.patch(
            self._detail_url(SharedBook.Status.TRANSFERABLE),
            {"condition_description": "x"},
        )
        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_authenticated_keeps_full_view(self):
        viewer = User.objects.create_user(
            username="viewer", password="password123", email="viewer@example.com"
        )
        self.client.force_authenticate(user=viewer)
        response = self.client.get(self.list_url)
        items = _results(response)
        assert len(items) == len(self.books)
        assert "owner" in items[0] and "condition_description" in items[0]
        response = self.client.get(self.list_url, {"search": "宿舍"})
        assert len(_results(response)) == len(self.books)
