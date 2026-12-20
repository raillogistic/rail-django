"""Import FK checks must follow limit_choices_to, like ForeignKey.validate."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from rail_django.extensions.importing.services.row_validator import _prefetch_fk_checks
from tests.models import TestCompany, TestProject


@pytest.mark.django_db
def test_import_rejects_company_outside_limit_choices_to():
    active = TestCompany.objects.create(
        nom_entreprise="A", secteur_activite="x", adresse_entreprise="x",
        email_entreprise="a@example.com",
    )
    closed = TestCompany.objects.create(
        nom_entreprise="B", secteur_activite="x", adresse_entreprise="x",
        email_entreprise="b@example.com", est_active=False,
    )
    field = TestProject._meta.get_field("entreprise_projet")
    rows = [
        SimpleNamespace(edited_values={"entreprise_projet": active.pk}),
        SimpleNamespace(edited_values={"entreprise_projet": closed.pk}),
    ]
    checked = {}
    with patch.object(field.remote_field, "limit_choices_to", {"est_active": True}):
        _prefetch_fk_checks(TestProject, rows, checked)
    assert checked[("entreprise_projet", active.pk)] is None
    assert checked[("entreprise_projet", closed.pk)] is not None
