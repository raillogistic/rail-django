from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.test import RequestFactory, override_settings

from rail_django.extensions.auth.jwt import RefreshTokenStore
from rail_django.extensions.auth.queries import (
    MeQuery,
    _build_auth_user_type_fields,
)
from rail_django.http.api.views.base import BaseAPIView


@pytest.mark.unit
@override_settings(JWT_ALLOW_COOKIE_AUTH=True, JWT_AUTH_COOKIE="jwt", JWT_ENFORCE_CSRF=True)
def test_base_api_view_cookie_auth_and_csrf_enforcement():
    rf = RequestFactory()
    view = BaseAPIView()

    # GET with auth cookie succeeds without CSRF token.
    get_req = rf.get("/api/v1/media/report.pdf")
    get_req.COOKIES["jwt"] = "cookie-jwt"
    get_req.user = SimpleNamespace(is_authenticated=False)
    fake_user = SimpleNamespace(pk=7, is_authenticated=True)
    with patch("rail_django.extensions.auth.JWTManager.authenticate", return_value=(fake_user, {"user_id": 7})):
        assert view._authenticate_request(get_req) is None
        assert get_req.user is fake_user
        assert get_req.auth_method == "cookie_token"

    # Unsafe POST with auth cookie rejects missing/invalid CSRF with 403 CSRF_FAILED.
    post_req = rf.post("/api/v1/export/")
    post_req.COOKIES["jwt"] = "cookie-jwt"
    post_req.user = SimpleNamespace(is_authenticated=False)
    with patch("rail_django.utils.csrf.validate_csrf_request", return_value=False):
        resp = view._authenticate_request(post_req)
        assert resp is not None
        assert resp.status_code == 403
        assert b"CSRF_FAILED" in resp.content


@pytest.mark.unit
def test_auth_user_type_exposes_mfa_enabled_and_my_sessions():
    attrs = _build_auth_user_type_fields()
    assert "mfa_enabled" in attrs
    assert "resolve_mfa_enabled" in attrs

    fake_user = SimpleNamespace(
        mfa_devices=SimpleNamespace(filter=lambda is_active=True: SimpleNamespace(exists=lambda: True))
    )
    assert attrs["resolve_mfa_enabled"](fake_user, None) is True

    store = RefreshTokenStore()
    store.register_family("fam-1", 42, ttl=3600, metadata={"ip_address": "127.0.0.1"})
    store.register_family("fam-2", 42, ttl=3600)
    store.revoke_family("fam-2", ttl=3600)
    active = store.get_user_families(42)
    assert [s["id"] for s in active] == ["fam-1"]

    me_query = MeQuery()
    info = SimpleNamespace(
        context=SimpleNamespace(
            user=SimpleNamespace(pk=42, is_authenticated=True),
            jwt_payload={"family": "fam-1"},
        )
    )
    with patch("rail_django.extensions.auth.jwt.get_refresh_token_store", return_value=store):
        sessions = me_query.resolve_my_sessions(info)
    assert len(sessions) == 1
    assert sessions[0].id == "fam-1"
    assert sessions[0].is_current is True


@pytest.mark.unit
def test_reporting_export_job_create_uses_protected_media_url():
    from rail_django.extensions.reporting.schema import ReportingExportJobCreate

    fake_job = SimpleNamespace(
        pk=99,
        status="completed",
        error_message="",
        file=SimpleNamespace(name="reports/out.xlsx", url="/media/reports/out.xlsx"),
    )
    info = SimpleNamespace(context=SimpleNamespace(user=SimpleNamespace(pk=1, is_authenticated=True)))

    with (
        patch(
            "rail_django.extensions.reporting.schema.ReportingService.create_report_export",
            return_value=fake_job,
        ),
        patch("django.urls.reverse", return_value="/api/v1/media/reports/out.xlsx") as reverse_mock,
    ):
        payload = ReportingExportJobCreate.mutate(None, info, "r1", "xlsx")

    reverse_mock.assert_called_once_with("schema_api:protected-media", args=["reports/out.xlsx"])
    assert payload.data["fileUrl"] == "/api/v1/media/reports/out.xlsx"
