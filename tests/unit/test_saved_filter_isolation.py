import pytest
from types import SimpleNamespace
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser

from rail_django.extensions.filters.models import SavedFilter

pytestmark = pytest.mark.unit


@pytest.mark.django_db
class TestSavedFilterIsolation:
    def _make_user(self, username: str, *, is_superuser: bool = False):
        User = get_user_model()
        return User.objects.create_user(
            username=username,
            email=f"{username}@example.com",
            password="test-password-123",
            is_superuser=is_superuser,
            is_staff=is_superuser,
        )

    def _info(self, user):
        return SimpleNamespace(context=SimpleNamespace(user=user))

    def test_resolve_visible_filters_isolates_private_filters(self):
        user_a = self._make_user("sf_user_a")
        user_b = self._make_user("sf_user_b")
        admin = self._make_user("sf_admin", is_superuser=True)

        a_private = SavedFilter.objects.create(
            name="A Private",
            model_name="Order",
            filter_json={},
            created_by=user_a,
            is_shared=False,
        )
        b_private = SavedFilter.objects.create(
            name="B Private",
            model_name="Order",
            filter_json={},
            created_by=user_b,
            is_shared=False,
        )
        b_shared = SavedFilter.objects.create(
            name="B Shared",
            model_name="Order",
            filter_json={},
            created_by=user_b,
            is_shared=True,
        )

        qs = SavedFilter.objects.all()

        # Anonymous sees nothing
        assert list(SavedFilter.resolve_visible_filters(qs, self._info(AnonymousUser()))) == []

        # User A sees own private + B's shared, never B's private
        visible_a = set(
            SavedFilter.resolve_visible_filters(qs, self._info(user_a)).values_list("id", flat=True)
        )
        assert visible_a == {a_private.id, b_shared.id}
        assert b_private.id not in visible_a

        # Superuser sees all
        visible_admin = set(
            SavedFilter.resolve_visible_filters(qs, self._info(admin)).values_list("id", flat=True)
        )
        assert visible_admin == {a_private.id, b_private.id, b_shared.id}

    def test_is_owner_and_can_view_guards(self):
        user_a = self._make_user("sf_guard_a")
        user_b = self._make_user("sf_guard_b")
        admin = self._make_user("sf_guard_admin", is_superuser=True)

        b_private = SavedFilter.objects.create(
            name="B Only",
            model_name="Order",
            filter_json={},
            created_by=user_b,
            is_shared=False,
        )
        b_shared = SavedFilter.objects.create(
            name="B Public",
            model_name="Order",
            filter_json={},
            created_by=user_b,
            is_shared=True,
        )

        # Anonymous denied
        assert SavedFilter.can_view(AnonymousUser(), "retrieve", None, b_shared, SavedFilter) is False
        assert SavedFilter.is_owner(AnonymousUser(), "update", None, b_private, SavedFilter) is False

        # None instance denied for non-superuser
        assert SavedFilter.is_owner(user_a, "update", None, None, SavedFilter) is False
        assert SavedFilter.can_view(user_a, "retrieve", None, None, SavedFilter) is False

        # User A cannot view B private, can view B shared, cannot update/delete either
        assert SavedFilter.can_view(user_a, "retrieve", None, b_private, SavedFilter) is False
        assert SavedFilter.can_view(user_a, "retrieve", None, b_shared, SavedFilter) is True
        assert SavedFilter.is_owner(user_a, "update", None, b_private, SavedFilter) is False
        assert SavedFilter.is_owner(user_a, "delete", None, b_shared, SavedFilter) is False

        # Owner allowed
        assert SavedFilter.can_view(user_b, "retrieve", None, b_private, SavedFilter) is True
        assert SavedFilter.is_owner(user_b, "update", None, b_private, SavedFilter) is True

        # Superuser allowed
        assert SavedFilter.can_view(admin, "retrieve", None, b_private, SavedFilter) is True
        assert SavedFilter.is_owner(admin, "delete", None, b_private, SavedFilter) is True
