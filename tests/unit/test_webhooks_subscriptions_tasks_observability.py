import asyncio
import json
import tempfile
import time
import uuid
from datetime import timedelta
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.management import call_command
from django.db import models
from django.http import Http404
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from graphql import GraphQLError

from rail_django.extensions import async_jobs
from rail_django.extensions.audit.graphql import LogFrontendAuditMutation
from rail_django.extensions.audit.models import AuditEventModel
from rail_django.extensions.observability import (
    OpenTelemetryIntegrationPlugin,
    SentryIntegrationPlugin,
)
from rail_django.extensions.subscriptions import broadcaster
from rail_django.extensions.subscriptions.consumer import RailGraphqlWsConsumer
from rail_django.extensions.tasks.executor import _execute_task, cancel_task
from rail_django.extensions.tasks.models import TaskExecution, TaskStatus
from rail_django.extensions.tasks.queries import TaskQuery
from rail_django.extensions.tasks.utils import (
    _filter_queryset_for_user,
    _task_access_allowed,
)
from rail_django.extensions.tasks.views import TaskStatusView
from rail_django.extensions.virus_scanner import ThreatDetected, VirusScanner
from rail_django.generators.filters.security import FilterSecurityError
from rail_django.generators.subscriptions.evaluator import (
    _compare_value,
    _matches_filters,
)
from rail_django.http.views.audit import LogViewerAPIView
from rail_django.models import MediaExportJob, MediaExportJobStatus
from rail_django.plugins.base import BasePlugin, PluginManager
from rail_django.security.events.bus import EventBus, EventRedactor
from rail_django.security.events.sinks.database import DatabaseSink
from rail_django.security.events.sinks.webhook import WebhookSink
from rail_django.security.events.types import EventType, Outcome, SecurityEvent, Severity
from rail_django.utils.network import SSRFError
from rail_django.webhooks import auth as webhook_auth
from rail_django.webhooks import dispatcher as webhook_dispatcher
from rail_django.webhooks import signals as webhook_signals
from rail_django.webhooks.config import WebhookEndpoint, WebhookSettings


class DummyPlugin(BasePlugin):
    def get_name(self) -> str:
        return "dummy"


class FakeSnapshotModel(models.Model):
    name = models.CharField(max_length=64)
    password = models.CharField(max_length=128)
    api_key = models.CharField(max_length=128)

    class Meta:
        app_label = "rail_django"
        managed = False


class WebhookHardeningTests(SimpleTestCase):
    def test_include_models_evaluated_independently(self):
        cfg = WebhookSettings(
            enabled=True,
            include_models=["rail_django.fakesnapshotmodel"],
            endpoints=(),
        )
        ep_specific = WebhookEndpoint(
            name="ep1",
            url="https://example.com/hook",
            include_models=["rail_django.fakesnapshotmodel"],
        )
        ep_other = WebhookEndpoint(
            name="ep2",
            url="https://example.com/hook",
            include_models=["rail_django.othermodel"],
        )
        inst = FakeSnapshotModel(name="x")
        self.assertTrue(
            webhook_dispatcher._endpoint_allows_model(inst, cfg, ep_specific)
        )
        self.assertFalse(
            webhook_dispatcher._endpoint_allows_model(inst, cfg, ep_other)
        )

    def test_oauth_token_cache_reuses_valid_token(self):
        webhook_auth._TOKEN_CACHE.clear()
        endpoint = WebhookEndpoint(
            name="ep-oauth",
            url="https://example.com/hook",
            auth_url="https://auth.example.com/token",
            auth_payload={"client_id": "cid"},
            timeout_seconds=5,
        )
        fake_response = MagicMock(
            ok=True,
            status_code=200,
            content=b'{"access_token": "tok-123", "expires_in": 300}',
        )
        fake_response.json.return_value = {"access_token": "tok-123", "expires_in": 300}
        with patch("rail_django.webhooks.auth.safe_http_request", return_value=fake_response) as mocked:
            tok1 = webhook_auth.fetch_auth_token(endpoint, {}, "{}")
            tok2 = webhook_auth.fetch_auth_token(endpoint, {}, "{}")
        self.assertEqual(tok1, "tok-123")
        self.assertEqual(tok2, "tok-123")
        self.assertEqual(mocked.call_count, 1)

    def test_signals_short_circuit_when_webhooks_disabled(self):
        with patch("rail_django.webhooks.signals.webhooks_enabled", return_value=False):
            with patch("rail_django.webhooks.signals.copy.copy") as mocked_copy:
                webhook_signals._schedule_dispatch(
                    FakeSnapshotModel, FakeSnapshotModel(name="a"), "created"
                )
        mocked_copy.assert_not_called()


class SubscriptionHardeningTests(SimpleTestCase):
    def test_redos_regex_pattern_rejected(self):
        with self.assertRaises(FilterSecurityError):
            _compare_value("aaaaaaaaaaaaaaaaaaaa!", "regex", "(a+)+$")
        fake_applicator = SimpleNamespace(_get_lookup_for_operator=lambda op: op)
        matched = _matches_filters(
            FakeSnapshotModel(name="aaaaaaaa!"),
            FakeSnapshotModel,
            {"name": {"regex": "(a+)+$"}},
            fake_applicator,
            use_db=False,
        )
        self.assertFalse(matched)

    def test_broadcaster_snapshot_strips_sensitive_fields_and_snapshots_once(self):
        inst = FakeSnapshotModel(name="order-1", password="secret-pw", api_key="secret-key")
        snap = broadcaster._snapshot_instance(inst)
        self.assertEqual(snap.get("name"), "order-1")
        self.assertNotIn("password", snap)
        self.assertNotIn("api_key", snap)

        with patch(
            "rail_django.extensions.subscriptions.registry.iter_subscriptions_for_model",
            side_effect=[
                [("default", SimpleNamespace(group_name="g1", broadcast=lambda **kw: None))],
                [("default", SimpleNamespace(group_name="g2", broadcast=lambda **kw: None))],
            ],
        ):
            with patch.object(
                broadcaster, "_snapshot_instance", wraps=broadcaster._snapshot_instance
            ) as snap_spy:
                broadcaster._handle_post_save(FakeSnapshotModel, inst, created=True)
        self.assertEqual(snap_spy.call_count, 1)

    def test_consumer_guards_missing_channel_layer_and_jwt_expiry(self):
        consumer = RailGraphqlWsConsumer()
        consumer.channel_layer = None
        consumer.channel_name = "chan-1"
        consumer.send_json = MagicMock(side_effect=lambda *a, **kw: asyncio.sleep(0))
        consumer.close = MagicMock(side_effect=lambda *a, **kw: asyncio.sleep(0))
        consumer._subscriptions = {"op1": {"groups": {"g1"}, "params": {"query": ""}}}
        asyncio.run(consumer.unsubscribe("op1"))
        self.assertEqual(consumer._subscriptions, {})

        consumer._token = "expired.jwt.token"
        consumer._jwt_exp = time.time() - 60
        self.assertTrue(consumer._is_jwt_expired())
        asyncio.run(consumer.graphql_subscription_broadcast({"group": "g1", "payload": {}}))
        consumer.close.assert_called_with(code=4401)


class TasksAsyncJobsAndAuditTests(TestCase):
    def setUp(self):
        cache.clear()
        User = get_user_model()
        self.user = User.objects.create_user(username="task_owner", password="pw")
        self.other = User.objects.create_user(username="other_owner", password="pw")
        self.inactive = User.objects.create_user(
            username="inactive_owner", password="pw", is_active=False
        )

    def test_task_tenant_isolation_uuid_validation_and_uniform_404(self):
        task = TaskExecution.objects.create(
            name="demo",
            status=TaskStatus.PENDING,
            owner_id=str(self.user.id),
            metadata={"schema_name": "default", "tenant_id": "tenant-a"},
        )
        ctx_same = SimpleNamespace(user=self.user, tenant_id="tenant-a")
        ctx_wrong_tenant = SimpleNamespace(user=self.user, tenant_id="tenant-b")
        self.assertTrue(_task_access_allowed(ctx_same, task, "default"))
        self.assertFalse(_task_access_allowed(ctx_wrong_tenant, task, "default"))

        qs_wrong = _filter_queryset_for_user(
            ctx_wrong_tenant, TaskExecution.objects.all(), "default"
        )
        self.assertFalse(qs_wrong.filter(pk=task.pk).exists())

        rf = RequestFactory()
        req = rf.get(f"/tasks/{task.id}/")
        req.user = self.user
        req.tenant_id = "tenant-b"
        with override_settings(
            RAIL_DJANGO_GRAPHQL={"task_settings": {"enabled": True}}
        ):
            with self.assertRaisesMessage(GraphQLError, "Task not found."):
                TaskQuery().resolve_task(SimpleNamespace(context=ctx_same), "not-a-uuid")
            with self.assertRaises(Http404):
                TaskStatusView().get(req, str(task.id))

    def test_async_jobs_inactive_user_and_tenant_check(self):
        req = async_jobs.build_job_request(self.inactive.id)
        self.assertFalse(req.user.is_authenticated)

        job = {"owner_id": str(self.user.id), "tenant_id": "t1"}
        self.assertTrue(
            async_jobs.job_access_allowed(
                SimpleNamespace(user=self.user, tenant_id="t1"), job
            )
        )
        self.assertFalse(
            async_jobs.job_access_allowed(
                SimpleNamespace(user=self.user, tenant_id="t2"), job
            )
        )

    def test_task_executor_track_in_database_false_and_cancel(self):
        seen = []

        def sample_task(info, x=1):
            seen.append((x, info.context.task.is_canceled()))
            return {"ok": True}

        tid = str(uuid.uuid4())
        _execute_task(
            tid,
            sample_task,
            None,
            {"x": 42},
            {"schema_name": "default", "track_in_database": False, "call_mode": "info"},
        )
        self.assertEqual(seen, [(42, False)])
        self.assertFalse(TaskExecution.objects.filter(pk=tid).exists())

        task = TaskExecution.objects.create(name="cancellable", status=TaskStatus.PENDING)
        self.assertTrue(cancel_task(str(task.id)))
        task.refresh_from_db()
        self.assertEqual(task.status, TaskStatus.CANCELED)

    def test_cleanup_expired_jobs_command(self):
        past = timezone.now() - timedelta(hours=2)
        future = timezone.now() + timedelta(hours=2)
        expired_t = TaskExecution.objects.create(name="old", expires_at=past)
        live_t = TaskExecution.objects.create(name="new", expires_at=future)
        expired_m = MediaExportJob.objects.create(
            status=MediaExportJobStatus.SUCCESS,
            expires_at=past,
            selected_paths=[],
        )
        live_m = MediaExportJob.objects.create(
            status=MediaExportJobStatus.SUCCESS,
            expires_at=future,
            selected_paths=[],
        )

        out = StringIO()
        call_command("cleanup_expired_jobs", "--dry-run", stdout=out)
        self.assertIn("DRY RUN", out.getvalue())
        self.assertTrue(TaskExecution.objects.filter(pk=expired_t.pk).exists())
        self.assertTrue(MediaExportJob.objects.filter(pk=expired_m.pk).exists())

        call_command("cleanup_expired_jobs", stdout=out)
        self.assertFalse(TaskExecution.objects.filter(pk=expired_t.pk).exists())
        self.assertTrue(TaskExecution.objects.filter(pk=live_t.pk).exists())
        self.assertFalse(MediaExportJob.objects.filter(pk=expired_m.pk).exists())
        self.assertTrue(MediaExportJob.objects.filter(pk=live_m.pk).exists())

    def test_audit_uuid_user_id_and_database_sink_batching_and_redactor(self):
        uid = str(uuid.uuid4())
        sink = DatabaseSink(batch_size=2)
        ev1 = SecurityEvent(
            event_type=EventType.UI_ACTION,
            correlation_id="corr-1",
            severity=Severity.INFO,
            user_id=uid,
            username=self.user.username,
            outcome=Outcome.SUCCESS,
        )
        ev2 = SecurityEvent(
            event_type=EventType.UI_ACTION,
            correlation_id="corr-2",
            severity=Severity.WARNING,
            user_id=uid,
            username=self.user.username,
            outcome=Outcome.SUCCESS,
        )
        sink.write(ev1)
        self.assertEqual(AuditEventModel.objects.filter(user_id=uid).count(), 0)
        sink.write(ev2)
        self.assertEqual(AuditEventModel.objects.filter(user_id=uid).count(), 2)

        redactor = EventRedactor()
        redacted = redactor.redact(
            SecurityEvent(
                event_type=EventType.UI_ACTION,
                correlation_id="corr-3",
                context={"user_password": "secret", "nested": {"access_token": "tok"}},
            )
        )
        self.assertEqual(redacted.context["user_password"], "***REDACTED***")
        self.assertEqual(redacted.context["nested"]["access_token"], "***REDACTED***")

    def test_frontend_audit_mutation_hardening_and_log_viewer_no_path_leak(self):
        rf = RequestFactory()
        req = rf.post("/graphql/")
        req.user = self.user
        info = SimpleNamespace(context=req)

        captured = {}
        with patch("rail_django.extensions.audit.graphql.security.emit") as emit_mock:
            res = LogFrontendAuditMutation.mutate(
                None,
                info,
                {
                    "app_name": "sales",
                    "model_name": "Order",
                    "operation": "click",
                    "component": "Btn",
                    "severity": "critical",
                    "roles": ["superadmin_spoof"],
                    "metadata": {"ok": True},
                },
            )
            captured["kwargs"] = emit_mock.call_args.kwargs
        self.assertTrue(res.ok)
        self.assertEqual(captured["kwargs"]["severity"], Severity.WARNING)
        self.assertNotIn("superadmin_spoof", captured["kwargs"]["context"]["roles"])

        with self.assertRaises(GraphQLError):
            LogFrontendAuditMutation.mutate(
                None,
                info,
                {
                    "app_name": "sales",
                    "model_name": "Order",
                    "operation": "click",
                    "component": "Btn",
                    "metadata": {"blob": "x" * 9000},
                },
            )

        with tempfile.TemporaryDirectory() as tmpdir:
            staff = get_user_model().objects.create_user(
                username="audit_staff", password="pw", is_staff=True
            )
            get_req = rf.get("/audit/logs/api/?file=django.log")
            get_req.user = staff
            with override_settings(LOGGING_DIR=tmpdir):
                resp = LogViewerAPIView().get(get_req)
            self.assertEqual(resp.status_code, 404)
            body = json.loads(resp.content)
            self.assertNotIn("path", body)

    def test_webhook_sink_blocks_ssrf_without_raising(self):
        sink = WebhookSink(url="http://169.254.169.254/latest/meta-data/")
        ev = SecurityEvent(
            event_type=EventType.UI_ACTION,
            correlation_id="corr-4",
            severity=Severity.WARNING,
        )
        # WebhookSink logs SSRFError warning cleanly without crashing caller
        with self.assertLogs("rail_django.security.events.sinks.webhook", level="WARNING") as cm:
            sink.write(ev)
        self.assertTrue(any("Failed to send event to webhook" in m for m in cm.output))


class ObservabilityScannerAndPluginTests(SimpleTestCase):
    def test_observability_plugins_and_quarantine_traversal_guard(self):
        self.assertEqual(SentryIntegrationPlugin({"enabled": False}).get_name(), "sentry")
        self.assertEqual(
            OpenTelemetryIntegrationPlugin({"enabled": False}).get_name(),
            "opentelemetry",
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            scanner = VirusScanner(
                SimpleNamespace(
                    VIRUS_SCANNING_ENABLED=True,
                    VIRUS_SCANNER_TYPE="mock",
                    QUARANTINE_PATH=tmpdir,
                    MOCK_SCANNER_SIMULATE_THREATS=True,
                    MOCK_SCANNER_THREAT_PATTERNS=["evil"],
                )
            )
            self.assertFalse(scanner.delete_quarantine_file("../../outside.txt"))

            mock_file = SimpleNamespace(
                name="../evil?.txt",
                size=7,
                content_type="text/plain",
                read=lambda *a: b"payload",
            )
            mock_file.chunks = lambda: [b"payload"]
            mock_file.seek = lambda pos: None
            with self.assertRaises(ThreatDetected):
                scanner.scan_uploaded_file(mock_file)
            quarantined = [p for p in Path(tmpdir).iterdir() if p.suffix != ".metadata"]
            self.assertEqual(len(quarantined), 1)
            self.assertTrue(quarantined[0].name.endswith("_evil.txt"))

    def test_plugin_manager_uses_importlib_and_lock(self):
        manager = PluginManager()
        with override_settings(
            GRAPHQL_SCHEMA_PLUGINS={
                f"{DummyPlugin.__module__}.{DummyPlugin.__qualname__}": {"enabled": True}
            }
        ):
            manager.load_plugins()
        self.assertIn("dummy", manager._plugins)


class WP33DefaultsAndManagementTests(SimpleTestCase):
    def test_backup_manager_enforces_path_containment_and_zip_slip_guard(self):
        import zipfile
        from rail_django.management.backup_manager import BackupManager, SchemaBackup

        with tempfile.TemporaryDirectory() as tmpdir:
            mgr = BackupManager(Path(tmpdir))
            backup = mgr.create_backup("default", version="v1")
            self.assertIsNotNone(backup.file_path)
            self.assertTrue(backup.file_path.exists())
            self.assertTrue(mgr.restore_backup(backup))

            outside_backup = SchemaBackup(
                schema_name="default",
                version="evil",
                file_path=Path(tmpdir).parent / "outside.bak",
            )
            with self.assertRaises(ValueError):
                mgr.restore_backup(outside_backup)

            zip_slip_path = Path(tmpdir) / "slip.bak"
            with zipfile.ZipFile(zip_slip_path, "w") as zf:
                zf.writestr("../escape.txt", "bad")
            with self.assertRaises(ValueError):
                mgr.restore_backup(
                    SchemaBackup(schema_name="default", version="zip", file_path=zip_slip_path)
                )

    def test_health_monitor_command_discoverable_and_security_check_middleware(self):
        from django.core.management import get_commands
        from rail_django.management.commands.security_check import Command as SecurityCheckCmd

        commands = get_commands()
        self.assertIn("health_monitor", commands)
        self.assertIn("cleanup_expired_jobs", commands)

        cmd = SecurityCheckCmd()
        with override_settings(
            MIDDLEWARE=[
                "django.middleware.security.SecurityMiddleware",
                "django.contrib.sessions.middleware.SessionMiddleware",
                "django.middleware.common.CommonMiddleware",
                "django.middleware.csrf.CsrfViewMiddleware",
                "django.contrib.auth.middleware.AuthenticationMiddleware",
                "rail_django.middleware.auth.GraphQLAuthenticationMiddleware",
                "rail_django.middleware.auth.GraphQLRateLimitMiddleware",
            ]
        ):
            res = cmd._check_middleware_configuration()
        self.assertEqual(res["critical_issues"], [])
        self.assertEqual(res["warnings"], [])

    def test_framework_settings_enforces_production_defaults_and_fail_fast(self):
        import os
        import subprocess
        import sys

        repo_root = str(Path(__file__).resolve().parents[2])
        env_bad = dict(os.environ)
        env_bad.pop("DJANGO_SECRET_KEY", None)
        env_bad["ENVIRONMENT"] = "production"
        env_bad["DJANGO_DEBUG"] = "False"
        env_bad["PYTHONPATH"] = repo_root
        bad = subprocess.run(
            [sys.executable, "-c", "import rail_django.config.framework_settings"],
            env=env_bad,
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("DJANGO_SECRET_KEY", bad.stderr)

        env_good = dict(os.environ)
        env_good["ENVIRONMENT"] = "production"
        env_good["DJANGO_DEBUG"] = "False"
        env_good["DJANGO_SECRET_KEY"] = "test-strong-production-secret-key-0123456789"
        env_good["PYTHONPATH"] = repo_root
        good = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import json, rail_django.config.framework_settings as fs; "
                    "print(json.dumps(fs.RAIL_DJANGO_GRAPHQL['schema_settings']))"
                ),
            ],
            env=env_good,
            capture_output=True,
            text=True,
            check=True,
        )
        schema_settings = json.loads(good.stdout.strip().splitlines()[-1])
        self.assertFalse(schema_settings["enable_introspection"])
        self.assertFalse(schema_settings["enable_graphiql"])
