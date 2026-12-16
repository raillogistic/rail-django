"""
Integration tests for export view endpoints.
"""

import json
import os
from pathlib import Path
from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from django.test import RequestFactory, override_settings

from rail_django.core.meta import get_model_graphql_meta
from rail_django.core.meta.config import OperationGuardConfig
from rail_django.extensions.auth import JWTManager
from rail_django.extensions.exporting import (
    EXCEL_AVAILABLE,
    ExportView,
    get_export_job,
    run_export_job,
)
from rail_django.testing import override_rail_settings
from tests.models import (
    TenantOrganization,
    TenantProject,
    TestCompany,
    TestCustomer,
    TestEmployee,
)

pytestmark = [pytest.mark.integration, pytest.mark.django_db]


def _export_settings():
    return {
        "export_fields": {
            "tests.testcustomer": [
                "nom_client",
                "email_client",
                "solde_compte",
                "est_actif",
            ]
        },
        "require_export_fields": True,
        "require_model_permissions": False,
        "require_field_permissions": False,
        "stream_csv": False,
        "enforce_streaming_csv": False,
        "allowed_models": ["tests.testcustomer"],
        "async_jobs": {"enable": False},
    }


@override_settings(RAIL_DJANGO_EXPORT=_export_settings())
def test_export_view_returns_csv_response():
    User = get_user_model()
    user = User.objects.create_user(username="export_user", password="pass12345")
    token = JWTManager.generate_token(user)["token"]

    TestCustomer.objects.create(
        nom_client="Alpha",
        prenom_client="Alice",
        email_client="alpha@example.com",
    )

    payload = {
        "app_name": "tests",
        "model_name": "TestCustomer",
        "file_extension": "csv",
        "filename": "customers",
        "fields": ["nom_client", "email_client"],
    }

    rf = RequestFactory()
    request = rf.post(
        "/export/",
        data=json.dumps(payload),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )

    response = ExportView.as_view()(request)
    assert response.status_code == 200
    assert response["Content-Disposition"] == 'attachment; filename="customers.csv"'
    assert b"Alpha" in response.content


@override_settings(RAIL_DJANGO_EXPORT=_export_settings())
def test_export_view_supports_camel_case_fields_with_falsy_values():
    User = get_user_model()
    user = User.objects.create_user(username="export_camel", password="pass12345")
    token = JWTManager.generate_token(user)["token"]

    TestCustomer.objects.create(
        nom_client="Gamma",
        prenom_client="Gina",
        email_client="gamma@example.com",
        solde_compte=Decimal("0.00"),
        est_actif=False,
    )

    payload = {
        "app_name": "tests",
        "model_name": "TestCustomer",
        "file_extension": "csv",
        "filename": "customers",
        "fields": ["soldeCompte", "estActif"],
    }

    rf = RequestFactory()
    request = rf.post(
        "/export/",
        data=json.dumps(payload),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )

    response = ExportView.as_view()(request)
    assert response.status_code == 200
    assert "❌".encode("utf-8") in response.content
    assert b"0.0" in response.content


@override_settings(RAIL_DJANGO_EXPORT=_export_settings())
def test_export_view_returns_excel_response():
    if not EXCEL_AVAILABLE:
        pytest.skip("openpyxl not available")
    User = get_user_model()
    user = User.objects.create_user(username="export_excel", password="pass12345")
    token = JWTManager.generate_token(user)["token"]

    TestCustomer.objects.create(
        nom_client="Bravo",
        prenom_client="Bob",
        email_client="bravo@example.com",
    )

    payload = {
        "app_name": "tests",
        "model_name": "TestCustomer",
        "file_extension": "xlsx",
        "filename": "customers",
        "fields": ["nom_client", "email_client"],
    }

    rf = RequestFactory()
    request = rf.post(
        "/export/",
        data=json.dumps(payload),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )

    response = ExportView.as_view()(request)
    assert response.status_code == 200
    assert response["Content-Disposition"] == 'attachment; filename="customers.xlsx"'
    assert response.content.startswith(b"PK")
    artifacts_dir = Path(
        os.environ.get("RAIL_DJANGO_TEST_ARTIFACTS_DIR", "tests/artifacts")
    )
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    file_path = artifacts_dir / "customers.xlsx"
    file_path.write_bytes(response.content)
    assert file_path.exists()
    assert file_path.stat().st_size > 0


@override_settings(RAIL_DJANGO_EXPORT=_export_settings())
def test_export_view_rejects_group_by_for_csv():
    User = get_user_model()
    user = User.objects.create_user(username="export_group_csv", password="pass12345")
    token = JWTManager.generate_token(user)["token"]

    payload = {
        "app_name": "tests",
        "model_name": "TestCustomer",
        "file_extension": "csv",
        "filename": "customers",
        "fields": ["nom_client", "email_client"],
        "group_by": "estActif",
    }

    rf = RequestFactory()
    request = rf.post(
        "/export/",
        data=json.dumps(payload),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )

    response = ExportView.as_view()(request)
    assert response.status_code == 400
    body = json.loads(response.content.decode("utf-8"))
    assert "xlsx" in body["error"]


@override_settings(RAIL_DJANGO_EXPORT=_export_settings())
def test_export_view_supports_group_by_for_excel():
    if not EXCEL_AVAILABLE:
        pytest.skip("openpyxl not available")

    User = get_user_model()
    user = User.objects.create_user(
        username="export_group_excel", password="pass12345"
    )
    token = JWTManager.generate_token(user)["token"]

    TestCustomer.objects.create(
        nom_client="Grouped",
        prenom_client="Gina",
        email_client="grouped@example.com",
        est_actif=True,
    )

    payload = {
        "app_name": "tests",
        "model_name": "TestCustomer",
        "file_extension": "xlsx",
        "filename": "customers",
        "fields": ["nom_client", "email_client"],
        "group_by": "estActif",
    }

    rf = RequestFactory()
    request = rf.post(
        "/export/",
        data=json.dumps(payload),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )

    response = ExportView.as_view()(request)
    assert response.status_code == 200
    assert response.content.startswith(b"PK")


VISIBILITY_FIELDS = {
    "tests.testcompany": ["nom_entreprise", "employes.poste_employe"],
    "tests.testemployee": [
        "poste_employe",
        "entreprise_employe",
        "entreprise_employe.nom_entreprise",
        "entreprise_employe.employes",
        "entreprise_employe.employes.poste_employe",
    ],
}


def _visibility_settings(**overrides):
    return {
        **_export_settings(),
        "export_fields": VISIBILITY_FIELDS,
        "allowed_models": [],
        **overrides,
    }


@pytest.fixture
def companies(monkeypatch):
    """Two companies; ``mine`` only sees its own through the GraphQL list resolver."""
    User = get_user_model()
    users = {
        "mine": User.objects.create_user(username="mine"),
        "admin": User.objects.create_superuser(username="admin"),
    }
    other = User.objects.create_user(username="other")
    for name, owner in (("Mine", users["mine"]), ("Other", other)):
        company = TestCompany.objects.create(
            nom_entreprise=name, secteur_activite="x", adresse_entreprise="x",
            email_entreprise="x@example.com", nombre_employes=1,
        )
        TestEmployee.objects.create(
            utilisateur_employe=owner, entreprise_employe=company,
            poste_employe=f"EMP-{name}",
            date_embauche="2026-01-01", salaire_employe=1,
        )

    def visible_companies(queryset, info, **kwargs):
        # Like real resolvers, read more of info than its context.
        if info.context.user.is_superuser or info.field_name == "x":
            return queryset
        return queryset.filter(nom_entreprise="Mine").distinct()

    _set_list_resolver(monkeypatch, TestCompany, visible_companies)
    return users


def _set_list_resolver(monkeypatch, model, resolver):
    monkeypatch.setattr(
        get_model_graphql_meta(model).resolvers, "queries", {"list": resolver}
    )


def _export(user, model_name, *fields, **extra):
    request = RequestFactory().post(
        "/export/",
        data=json.dumps({
            "app_name": "tests", "model_name": model_name,
            "file_extension": "csv", "fields": list(fields), **extra,
        }),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {JWTManager.generate_token(user)['token']}",
    )
    return ExportView.as_view()(request)


def _rows(response):
    content = (
        b"".join(response.streaming_content) if response.streaming else response.content
    )
    assert response.status_code == 200, content
    return sorted(content.decode("utf-8").split("\r\n")[1:-1])


@pytest.mark.parametrize("stream", [True, False])
def test_export_uses_graphql_list_visibility(companies, stream):
    with override_settings(RAIL_DJANGO_EXPORT=_visibility_settings(stream_csv=stream)):
        assert _rows(_export(companies["mine"], "TestCompany", "nom_entreprise")) == ["Mine"]
        assert _rows(_export(companies["admin"], "TestCompany", "nom_entreprise")) == [
            "Mine", "Other",
        ]


@override_settings(RAIL_DJANGO_EXPORT=_visibility_settings())
def test_export_hides_related_rows_the_user_cannot_list(companies, monkeypatch):
    direct = "entreprise_employe"
    name = "entreprise_employe.nom_entreprise"
    company = str(TestCompany.objects.get(nom_entreprise="Mine"))
    # TestEmployee has no resolver: every row stays, as before.
    assert _rows(_export(companies["mine"], "TestEmployee", "poste_employe", direct, name)) == [
        f"EMP-Mine,{company},Mine", "EMP-Other,,",
    ]
    assert "EMP-Other,Other" in _rows(
        _export(companies["admin"], "TestEmployee", "poste_employe", name)
    )

    # To-many relations, read through a field or as a whole.
    _set_list_resolver(
        monkeypatch, TestEmployee,
        lambda queryset, info, **kwargs: queryset.filter(poste_employe="EMP-Mine"),
    )
    TestEmployee.objects.filter(poste_employe="EMP-Other").update(
        entreprise_employe=TestCompany.objects.get(nom_entreprise="Mine")
    )
    employee = str(TestEmployee.objects.get(poste_employe="EMP-Mine"))
    assert _rows(_export(companies["mine"], "TestCompany", "employes.poste_employe")) == [
        "EMP-Mine"
    ]
    assert _rows(
        _export(companies["mine"], "TestEmployee", "entreprise_employe.employes")
    ) == [employee]


@override_settings(RAIL_DJANGO_EXPORT=_visibility_settings())
def test_export_fails_closed_when_the_resolver_fails(companies, monkeypatch):
    def broken(queryset, info, **kwargs):
        raise RuntimeError("boom")

    _set_list_resolver(monkeypatch, TestCompany, broken)
    response = _export(companies["mine"], "TestCompany", "nom_entreprise")
    assert response.status_code == 400
    assert _rows(
        _export(companies["mine"], "TestEmployee", "entreprise_employe.nom_entreprise")
    ) == ['""', '""']


@pytest.mark.parametrize("operation", ["list", "export"])
@override_settings(RAIL_DJANGO_EXPORT=_visibility_settings())
def test_export_honours_operation_guards(companies, monkeypatch, operation):
    monkeypatch.setitem(
        get_model_graphql_meta(TestCompany)._operation_guards, operation,
        OperationGuardConfig(name=operation, condition=lambda **kwargs: False),
    )
    assert _export(companies["mine"], "TestCompany", "nom_entreprise").status_code == 403
    assert len(_rows(_export(companies["admin"], "TestCompany", "nom_entreprise"))) == 2


@override_settings(RAIL_DJANGO_EXPORT=_visibility_settings())
def test_export_follows_list_rather_than_the_wildcard_guard(companies, monkeypatch):
    guards = get_model_graphql_meta(TestCompany)._operation_guards
    for operation, allowed in (("*", False), ("list", True)):
        monkeypatch.setitem(guards, operation, OperationGuardConfig(
            name=operation, condition=lambda allowed=allowed, **kwargs: allowed,
        ))
    assert _rows(_export(companies["mine"], "TestCompany", "nom_entreprise")) == ["Mine"]


def test_async_export_uses_graphql_list_visibility(companies, monkeypatch, tmp_path):
    monkeypatch.setattr(
        "rail_django.extensions.exporting.views.helpers.start_export_job_thread",
        run_export_job,
    )
    export_settings = _visibility_settings(
        async_jobs={"enable": True, "backend": "thread", "storage_dir": str(tmp_path)}
    )
    with override_settings(RAIL_DJANGO_EXPORT=export_settings):
        for username, total in (("mine", 1), ("admin", 2)):
            response = _export(
                companies[username], "TestCompany", "nom_entreprise", **{"async": True}
            )
            assert response.status_code == 202, response.content
            job = get_export_job(json.loads(response.content)["job_id"])
            assert (job["status"], job["total_rows"]) == ("completed", total), job
            exported = Path(job["file_path"]).read_text(encoding="utf-8")
            assert "Mine" in exported
            assert ("Other" in exported) is (username == "admin")


def test_export_applies_tenant_scope(tmp_path, monkeypatch):
    """Sync and async exports keep the tenant of the request."""
    monkeypatch.setattr(
        "rail_django.extensions.exporting.views.helpers.start_export_job_thread",
        run_export_job,
    )
    user = get_user_model().objects.create_user(username="tenant_user")
    organizations = [TenantOrganization.objects.create(name=name) for name in "AB"]
    for organization in organizations:
        TenantProject.objects.create(name=f"P{organization.name}", organization=organization)
    export_settings = _visibility_settings(
        export_fields={"tests.tenantproject": ["name"]},
        async_jobs={"enable": True, "backend": "thread", "storage_dir": str(tmp_path)},
    )
    tenancy = {
        "enabled": True, "tenant_header": "X-Tenant-ID",
        "tenant_authorizer": lambda request, tenant_id, **kwargs: True,
    }
    with override_settings(RAIL_DJANGO_EXPORT=export_settings), override_rail_settings(
        schema_settings={"tenant_export": {"multitenancy_settings": tenancy}}
    ):
        for is_async in (False, True):
            request = RequestFactory().post(
                "/export/",
                data=json.dumps({
                    "app_name": "tests", "model_name": "TenantProject",
                    "schema_name": "tenant_export", "file_extension": "csv",
                    "fields": ["name"], "async": is_async,
                }),
                content_type="application/json",
                HTTP_AUTHORIZATION=f"Bearer {JWTManager.generate_token(user)['token']}",
                HTTP_X_TENANT_ID=str(organizations[0].pk),
            )
            response = ExportView.as_view()(request)
            if not is_async:
                assert _rows(response) == ["PA"]
                continue
            job = get_export_job(json.loads(response.content)["job_id"])
            assert job["status"] == "completed", job
            exported = Path(job["file_path"]).read_text(encoding="utf-8")
            assert "PA" in exported and "PB" not in exported
