"""Security and behavior regression tests for WP-3.1 HTTP/GraphQL endpoints."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase, override_settings
from graphql import GraphQLError

from rail_django.extensions.health.checker import HealthChecker
from rail_django.extensions.health.queries import HealthQuery, PerformanceQuery
from rail_django.extensions.importing.models import ImportBatch
from rail_django.extensions.performance_metrics import (
    PerformanceMetricsCollector,
    _sanitize_query_text,
)
from rail_django.http.api.views.protected_media import ProtectedMediaAPIView
from rail_django.http.api.views.schema_detail import SchemaDetailAPIView
from rail_django.http.api.views.schema_list import SchemaListAPIView
from rail_django.http.api.views.schema_management import SchemaDiscoveryAPIView
from rail_django.http.api.views.schema_ops import SchemaHistoryAPIView
from rail_django.http.views.control_center import _list_media_top_level_entries
from rail_django.http.views.health import HealthAPIView, health_check_endpoint
from rail_django.management.commands.health_monitor import HealthMonitor
from rail_django.middleware.performance.views import GraphQLPerformanceView


User = get_user_model()


class EndpointsSecurityTests(TestCase):
    """Covers WP-3.1 health, performance, schema REST, media, and control-center security."""

    def setUp(self) -> None:
        self.factory = RequestFactory()
        self.anon_user = SimpleNamespace(is_authenticated=False, is_staff=False, is_superuser=False)
        self.regular_user = User.objects.create_user(username="wp31_user", password="pw")
        self.other_user = User.objects.create_user(username="wp31_other", password="pw")
        self.staff_user = User.objects.create_user(
            username="wp31_staff", password="pw", is_staff=True
        )
        self.super_user = User.objects.create_user(
            username="wp31_super", password="pw", is_superuser=True, is_staff=True
        )

    def test_health_and_performance_queries_require_staff_and_sanitize_literals(self) -> None:
        perf_query = PerformanceQuery()
        health_query = HealthQuery()

        for unauthorized in (self.anon_user, self.regular_user):
            info = SimpleNamespace(context=SimpleNamespace(user=unauthorized))
            with self.assertRaises(GraphQLError):
                perf_query.resolve_execution_time_distribution(info)
            with self.assertRaises(GraphQLError):
                perf_query.resolve_most_frequent_queries(info)
            with self.assertRaises(GraphQLError):
                perf_query.resolve_slowest_queries(info)
            with self.assertRaises(GraphQLError):
                perf_query.resolve_recent_slow_queries(info)
            with self.assertRaises(GraphQLError):
                perf_query.resolve_complexity_stats(info)
            with self.assertRaises(GraphQLError):
                health_query.resolve_health_status(info)

        # Literal sanitization in PerformanceMetricsCollector
        sanitized = _sanitize_query_text(
            'mutation { login(username: "alice", password: "SuperSecretPassword123", pin: 987654) { ok } }'
        )
        self.assertNotIn("SuperSecretPassword123", sanitized)
        self.assertNotIn("987654", sanitized)
        collector = PerformanceMetricsCollector()
        collector.record_query_execution(
            'query { user(secret: "secret_token_val") { id } }', 0.01
        )
        self.assertNotIn("secret_token_val", collector.execution_history[0].query_text)

        # Staff user can call PerformanceQuery and limit is capped at 500
        staff_info = SimpleNamespace(context=SimpleNamespace(user=self.staff_user))
        with patch(
            "rail_django.extensions.health.queries.performance_collector.get_most_frequent_queries",
            return_value=[],
        ) as mocked_freq:
            perf_query.resolve_most_frequent_queries(staff_info, limit=99999)
        mocked_freq.assert_called_once_with(500)

    def test_performance_http_view_requires_staff_and_validates_limit(self) -> None:
        view = GraphQLPerformanceView.as_view()

        req_anon = self.factory.get("/perf/")
        req_anon.user = self.anon_user
        self.assertEqual(view(req_anon).status_code, 401)

        req_regular = self.factory.get("/perf/")
        req_regular.user = self.regular_user
        self.assertEqual(view(req_regular).status_code, 403)

        req_bad_limit = self.factory.get("/perf/", {"action": "alerts", "limit": "abc"})
        req_bad_limit.user = self.staff_user
        self.assertEqual(view(req_bad_limit).status_code, 400)

        req_huge_limit = self.factory.get("/perf/", {"action": "alerts", "limit": "5000"})
        req_huge_limit.user = self.staff_user
        self.assertEqual(view(req_huge_limit).status_code, 200)

    def test_health_checker_and_health_views_behavior(self) -> None:
        checker = HealthChecker()
        cache_statuses = checker.check_cache_health()
        self.assertEqual(len(cache_statuses), 1)
        self.assertEqual(cache_statuses[0].status, "healthy")

        readiness = checker.check_readiness()
        self.assertEqual(readiness.status, "healthy")

        metrics = checker.get_system_metrics(use_cache=False)
        self.assertGreaterEqual(metrics.disk_usage_percent, 0.0)

        # Monitor bounds alert_history and ignores unavailable cache telemetry
        monitor = HealthMonitor()
        monitor._check_performance_alerts({"system_metrics": {"cache_hit_rate": 0.0}})
        self.assertEqual(len(monitor.alert_history), 0)

        # Unauthenticated readiness endpoint uses lightweight check, not full report
        with patch.object(
            HealthChecker,
            "get_comprehensive_health_report",
            side_effect=AssertionError("Readiness should not run full health report"),
        ):
            res = health_check_endpoint(self.factory.get("/health/ready/"))
            self.assertEqual(res.status_code, 200)

        # HealthAPIView.post parses GraphQL AST cleanly and rejects malformed syntax
        api_view = HealthAPIView()
        bad_req = self.factory.post(
            "/health/api/",
            data=json.dumps({"query": "{ broken("}),
            content_type="application/json",
        )
        bad_req.user = self.staff_user
        self.assertEqual(api_view.post(bad_req).status_code, 400)

        good_req = self.factory.post(
            "/health/api/",
            data=json.dumps({"query": "query { systemMetrics { cpuUsagePercent } }"}),
            content_type="application/json",
        )
        good_req.user = self.staff_user
        ok_res = api_view.post(good_req)
        self.assertEqual(ok_res.status_code, 200)
        self.assertIn("systemMetrics", json.loads(ok_res.content)["data"])

    @override_settings(DEBUG=False, GRAPHQL_SCHEMA_API_AUTH_REQUIRED=True)
    def test_schema_rest_views_enforce_admin_and_mask_errors(self) -> None:
        for view_cls, url in (
            (SchemaDetailAPIView, "/api/schemas/default/"),
            (SchemaListAPIView, "/api/schemas/?format=detailed"),
            (SchemaDiscoveryAPIView, "/api/schemas/discovery/"),
        ):
            req = self.factory.get(url)
            req.user = self.regular_user
            kwargs = {"schema_name": "default"} if view_cls is SchemaDetailAPIView else {}
            res = view_cls.as_view()(req, **kwargs)
            self.assertEqual(res.status_code, 403, f"Expected 403 for {view_cls.__name__}")

        req_hist = self.factory.get("/api/schemas/default/history/", {"limit": "bad"})
        req_hist.user = self.super_user
        with patch(
            "rail_django.http.api.views.schema_ops.get_setting",
            return_value=True,
        ):
            self.assertEqual(
                SchemaHistoryAPIView.as_view()(req_hist, schema_name="default").status_code, 400
            )

        with patch(
            "rail_django.http.api.views.schema_detail.schema_registry.get_schema",
            side_effect=RuntimeError("SECRET_INTERNAL_TRACE"),
        ):
            req_err = self.factory.get("/api/schemas/default/")
            req_err.user = self.super_user
            res_err = SchemaDetailAPIView.as_view()(req_err, schema_name="default")
            self.assertEqual(res_err.status_code, 500)
            self.assertNotIn(b"SECRET_INTERNAL_TRACE", res_err.content)

    @override_settings(GRAPHQL_SCHEMA_API_AUTH_REQUIRED=False)
    def test_protected_media_decoupled_auth_disposition_and_batch_owner(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            media_path = Path(tmp)
            target = media_path / "doc.txt"
            target.write_text("secret", encoding="utf-8")

            with override_settings(MEDIA_ROOT=tmp):
                # Still requires auth even when GRAPHQL_SCHEMA_API_AUTH_REQUIRED=False
                req_anon = self.factory.get("/api/protected-media/doc.txt")
                req_anon.user = self.anon_user
                res_anon = ProtectedMediaAPIView.as_view()(req_anon, file_path="doc.txt")
                self.assertEqual(res_anon.status_code, 401)

                # Cross-user import error report blocked
                batch = ImportBatch.objects.create(
                    app_label="auth",
                    model_name="User",
                    template_id="auth.User",
                    template_version="1",
                    uploaded_by_user_id=str(self.staff_user.pk),
                    file_name="f.csv",
                    file_format="CSV",
                )
                report_name = f"import-errors-{batch.id}.csv"
                self.assertFalse(
                    ProtectedMediaAPIView._can_open_import_report(self.other_user, report_name)
                )

                # Control center directory listing does not walk subdirectories synchronously
                sub = media_path / "nested_folder"
                sub.mkdir()
                (sub / "huge.bin").write_bytes(b"abc")
                with patch(
                    "rail_django.http.views.control_center._calculate_uncompressed_size",
                    side_effect=AssertionError("Must not walk tree synchronously"),
                ):
                    entries, _ = _list_media_top_level_entries()
                self.assertEqual(len(entries), 2)
