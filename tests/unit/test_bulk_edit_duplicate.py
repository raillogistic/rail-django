"""Bulk edit must refuse two rows given the same unique value with a clear error."""

import pytest
from django.contrib.auth import get_user_model
from django.test import override_settings

from rail_django.extensions.table.services.bulk_edit import apply_bulk_edit
from tests.models import TestCustomer


@pytest.mark.django_db
def test_bulk_edit_duplicate_unique_value_returns_error():
    admin = get_user_model().objects.create_superuser("bulk_admin", password="x")
    rows = [
        TestCustomer.objects.create(
            nom_client=f"C{i}", prenom_client="x", email_client=f"c{i}@example.com"
        )
        for i in range(2)
    ]
    with override_settings(TABLE_V3_ENABLE_MUTATIONS=True):
        result = apply_bulk_edit(
            "tests",
            "TestCustomer",
            [str(row.pk) for row in rows],
            {"email_client": "same@example.com"},
            user=admin,
        )
    assert result["ok"] is False, result
    assert result["errors"][0]["code"] == "TABLE_VALIDATION", result
    assert set(TestCustomer.objects.values_list("email_client", flat=True)) == {
        "c0@example.com",
        "c1@example.com",
    }
