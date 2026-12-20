"""Linked-row visibility in exports costs one query per linked model, not per row."""

from unittest.mock import patch

import pytest
from django.db import connection
from django.test import RequestFactory
from django.test.utils import CaptureQueriesContext

from rail_django.extensions.exporting.exporter.base import ModelExporterBase
from tests.models import TestCompany


@pytest.mark.django_db
def test_visible_or_none_uses_one_query_for_many_rows():
    companies = [
        TestCompany.objects.create(
            nom_entreprise=f"C{i}", secteur_activite="x", adresse_entreprise="x",
            email_entreprise=f"c{i}@example.com", est_active=i % 2 == 0,
        )
        for i in range(20)
    ]
    request = RequestFactory().get("/export/")
    exporter = ModelExporterBase(
        app_name="tests", model_name="TestCompany", request=request
    )
    with patch.object(
        exporter, "_scope_queryset", side_effect=lambda qs: qs.filter(est_active=True)
    ), CaptureQueriesContext(connection) as queries:
        shown = [exporter._visible_or_none(company) for company in companies]
    assert len(queries) == 1
    assert [c is not None for c in shown] == [i % 2 == 0 for i in range(20)]
