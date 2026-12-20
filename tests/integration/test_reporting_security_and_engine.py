"""Security and engine regression tests for the reporting extension."""

from __future__ import annotations

from io import BytesIO
from types import SimpleNamespace
from unittest.mock import patch

import openpyxl
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core import mail
from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings

from rail_django.extensions.reporting.engine.base import DatasetExecutionEngineBase
from rail_django.extensions.reporting.engine.data_sources.sql_source import (
    SqlDataSourceAdapter,
)
from rail_django.extensions.reporting.engine.postgres_engine import (
    PostgresDatasetExecutionEngine,
)
from rail_django.extensions.reporting.models import (
    ReportingDataset,
    ReportingExportJob,
    ReportingReport,
    ReportingSchedule,
    ReportingVisualization,
    ReportingVisualizationTemplate,
)
from rail_django.extensions.reporting.renderers.csv_renderer import CsvRenderer
from rail_django.extensions.reporting.renderers.pdf_renderer import (
    PdfRenderer,
    _blocked_url_fetcher,
)
from rail_django.extensions.reporting.renderers.xlsx_renderer import XlsxRenderer
from rail_django.extensions.reporting.studio import ReportingStudioService
from rail_django.extensions.reporting.types import (
    MetricSpec,
    ReportingError,
    ReportingExecutionContext,
)


User = get_user_model()


class ReportingSecurityAndEngineTests(TestCase):
    """Covers WP-2.1 reporting security, engine, and studio hardening."""

    def setUp(self) -> None:
        self.author_group, _ = Group.objects.get_or_create(name="reporting_author")
        self.viewer_group, _ = Group.objects.get_or_create(name="reporting_viewer")
        self.admin_group, _ = Group.objects.get_or_create(name="reporting_admin")

        self.author1 = User.objects.create_user(username="rep_author1", password="pw")
        self.author1.groups.add(self.author_group)

        self.author2 = User.objects.create_user(username="rep_author2", password="pw")
        self.author2.groups.add(self.author_group)

        self.admin_user = User.objects.create_user(
            username="rep_admin", password="pw", is_superuser=True, is_staff=True
        )
        self.staff_user = User.objects.create_user(
            username="rep_staff", password="pw", is_staff=True
        )

    def test_pdf_renderer_rejects_css_injection_and_external_urls(self) -> None:
        renderer = PdfRenderer()
        payload = {
            "columns": [{"name": "title", "label": "Title"}],
            "rows": [{"title": "Safe Row"}],
        }
        with self.assertRaises(ValueError):
            renderer.render(
                payload,
                options={"page_size": "A4; } body { background: url(http://evil);"},
            )
        with self.assertRaises(ValueError):
            renderer.render(payload, options={"orientation": "landscape; bad"})
        with self.assertRaises(ValueError):
            _blocked_url_fetcher("http://169.254.169.254/latest/meta-data/")

        pdf_bytes = renderer.render(
            payload, options={"page_size": "letter", "orientation": "portrait"}
        )
        self.assertTrue(pdf_bytes.startswith(b"%PDF"))

    def test_csv_and_xlsx_renderers_sanitize_formulas(self) -> None:
        payload = {
            "columns": [{"name": "expr", "label": "=HYPERLINK(\"http://evil\")"}],
            "rows": [{"expr": "=CMD|'/C calc'!A0"}, {"expr": "+1+2"}],
        }

        csv_bytes = CsvRenderer().render(payload)
        csv_text = csv_bytes.decode("utf-8-sig")
        self.assertIn("'=HYPERLINK", csv_text)
        self.assertIn("'=CMD", csv_text)
        self.assertIn("'+1+2", csv_text)

        xlsx_bytes = XlsxRenderer().render(payload)
        wb = openpyxl.load_workbook(BytesIO(xlsx_bytes))
        ws = wb.active
        # xlsx: plain text cells, never formulas, with no visible apostrophe.
        self.assertEqual(ws["A1"].value, "=HYPERLINK(\"http://evil\")")
        self.assertEqual([ws[c].data_type for c in ("A1", "A2", "A3")], ["s"] * 3)
        self.assertEqual(ws["A3"].value, "+1+2")

    @override_settings(
        DEBUG=False,
        RAIL_DJANGO_REPORTING={"sql_queries": {"ok": "SELECT 1 AS val"}},
    )
    def test_sql_source_requires_superuser_allowlist_readonly_and_bounds(self) -> None:
        adapter = SqlDataSourceAdapter({"sql": "SELECT 1 AS val", "max_rows": 5})

        with self.assertRaises(ReportingError):
            adapter.get_base_queryset(ReportingExecutionContext(user=self.staff_user))

        super_ctx = ReportingExecutionContext(user=self.admin_user)
        rows = adapter.get_base_queryset(super_ctx)
        self.assertEqual(rows, [{"val": 1}])

        unlisted = SqlDataSourceAdapter({"sql": "SELECT 2 AS val"})
        with self.assertRaises(ReportingError):
            unlisted.get_base_queryset(super_ctx)

        with override_settings(
            RAIL_DJANGO_REPORTING={"sql_queries": {"bad": "DELETE FROM auth_user"}}
        ):
            dml_adapter = SqlDataSourceAdapter({"sql": "DELETE FROM auth_user"})
            with self.assertRaises(ReportingError):
                dml_adapter.get_base_queryset(super_ctx)

        with override_settings(
            RAIL_DJANGO_REPORTING={
                "sql_queries": {"broken": "SELECT * FROM nonexistent_table_xyz"}
            },
            DEBUG=False,
        ):
            broken = SqlDataSourceAdapter(
                {"sql": "SELECT * FROM nonexistent_table_xyz"}
            )
            with self.assertRaises(ReportingError) as cm:
                broken.get_base_queryset(super_ctx)
            self.assertNotIn("nonexistent_table_xyz", str(cm.exception))

        with override_settings(
            RAIL_DJANGO_REPORTING={
                "sql_queries": {
                    "two": "SELECT 1 AS n UNION ALL SELECT 2 AS n"
                }
            }
        ):
            capped = SqlDataSourceAdapter(
                {"sql": "SELECT 1 AS n UNION ALL SELECT 2 AS n", "max_rows": 1}
            )
            with self.assertRaises(ReportingError):
                capped.get_base_queryset(super_ctx)

    def test_non_orm_adapter_does_not_load_django_model(self) -> None:
        dataset = ReportingDataset.objects.create(
            code="sql_no_model",
            title="SQL No Model",
            source_kind=ReportingDataset.SourceKind.SQL,
            source_app_label="auth",
            source_model="user",
            metadata={"sql": "SELECT 1 AS id"},
        )
        engine = DatasetExecutionEngineBase(dataset)
        self.assertIsNone(engine.model)

    def test_postgres_engine_delegates_postgres_aggregations(self) -> None:
        dataset = ReportingDataset.objects.create(
            code="pg_agg_ds",
            title="PG Agg",
            source_app_label="auth",
            source_model="user",
            dimensions=[{"name": "username", "field": "username"}],
            metrics=[
                {
                    "name": "names",
                    "field": "username",
                    "aggregation": "string_agg",
                }
            ],
        )
        engine = PostgresDatasetExecutionEngine(dataset)
        with patch.object(
            PostgresDatasetExecutionEngine,
            "_build_postgres_aggregation",
            return_value="DELEGATED",
        ) as mocked:
            annotations = engine._build_annotations(
                [MetricSpec(name="names", field="username", aggregation="string_agg")]
            )
        self.assertEqual(annotations["names"], "DELEGATED")
        mocked.assert_called_once()

    def test_export_job_validation_system_run_and_summary_payload(self) -> None:
        dataset = ReportingDataset.objects.create(
            code="exp_ds",
            title="Export DS",
            source_app_label="auth",
            source_model="user",
            dimensions=[{"name": "username", "field": "username"}],
            metrics=[{"name": "users_count", "field": "id", "aggregation": "count"}],
            metadata={"record_fields": ["username"]},
        )
        bad_job = ReportingExportJob(
            title="Bad Options",
            dataset=dataset,
            format=ReportingExportJob.ExportFormat.CSV,
            render_options={"unknown_option": "x"},
        )
        with self.assertRaises(ValidationError):
            bad_job.clean()

        job = ReportingExportJob.objects.create(
            title="Scheduled Job",
            dataset=dataset,
            format=ReportingExportJob.ExportFormat.CSV,
            render_options={"delimiter": ","},
        )
        with self.assertRaises(ReportingError):
            job.run_export(context=None)

        self.assertTrue(job.run_export(context=None, system_initiated=True))
        job.refresh_from_db()
        self.assertEqual(job.status, ReportingExportJob.ExportStatus.COMPLETED)
        self.assertNotIn("rows", job.payload)
        self.assertIn("row_count", job.payload)
        self.assertGreater(job.file_size, 0)

    def test_schedule_visibility_skipped_alert_export_and_notifications(self) -> None:
        secret_ds = ReportingDataset.objects.create(
            code="sched_secret",
            title="Secret Schedule DS",
            source_app_label="auth",
            source_model="user",
            dimensions=[{"name": "username", "field": "username"}],
            metrics=[{"name": "total", "field": "id", "aggregation": "count"}],
            allowed_roles=["reporting_admin"],
        )
        open_ds = ReportingDataset.objects.create(
            code="sched_open",
            title="Open Schedule DS",
            source_app_label="auth",
            source_model="user",
            dimensions=[{"name": "username", "field": "username"}],
            metrics=[{"name": "total", "field": "id", "aggregation": "count"}],
            allowed_roles=[],
        )
        s_secret = ReportingSchedule.objects.create(
            title="Secret", dataset=secret_ds, cron_expression="0 * * * *"
        )
        s_open = ReportingSchedule.objects.create(
            title="Open", dataset=open_ds, cron_expression="0 * * * *"
        )
        info = SimpleNamespace(context=SimpleNamespace(user=self.author1))
        visible = list(
            ReportingSchedule.resolve_visible_queryset(
                ReportingSchedule.objects.all(), info
            )
        )
        self.assertEqual(visible, [s_open])
        self.assertNotIn(s_secret, visible)

        alert_skip = ReportingSchedule.objects.create(
            title="Alert Skip",
            dataset=open_ds,
            action=ReportingSchedule.ScheduleAction.ALERT,
            cron_expression="0 * * * *",
            query_spec={"dimensions": [], "metrics": ["total"]},
            alert_condition={"metric": "total", "op": ">", "threshold": 999999},
        )
        res_skip = alert_skip.run_now()
        alert_skip.refresh_from_db()
        self.assertTrue(res_skip["success"])
        self.assertFalse(res_skip["triggered"])
        self.assertEqual(alert_skip.last_run_status, ReportingSchedule.RunStatus.SKIPPED)

        export_sched = ReportingSchedule.objects.create(
            title="Nightly CSV",
            dataset=open_ds,
            action=ReportingSchedule.ScheduleAction.EXPORT,
            export_format="csv",
            cron_expression="0 * * * *",
        )
        res_export = export_sched.run_now()
        self.assertTrue(res_export["success"])

        alert_fire = ReportingSchedule.objects.create(
            title="Alert Fire",
            dataset=open_ds,
            action=ReportingSchedule.ScheduleAction.ALERT,
            cron_expression="0 * * * *",
            query_spec={"dimensions": [], "metrics": ["total"]},
            alert_condition={"metric": "total", "op": ">=", "threshold": 1},
            notification_targets=[
                "ops@example.com",
                {"type": "webhook", "url": "http://127.0.0.1/internal-hook"},
            ],
        )
        res_fire = alert_fire.run_now()
        self.assertTrue(res_fire["triggered"])
        self.assertEqual(len(mail.outbox), 1)
        webhook_delivery = [
            d for d in res_fire["deliveries"] if d.get("type") == "webhook"
        ][0]
        self.assertEqual(webhook_delivery["status"], "blocked")

    def test_template_resolution_and_instantiate_guards(self) -> None:
        ds = ReportingDataset.objects.create(
            code="tpl_ds",
            title="Tpl DS",
            source_app_label="auth",
            source_model="user",
            dimensions=[{"name": "username", "field": "username"}],
            metrics=[{"name": "total", "field": "id", "aggregation": "count"}],
            allowed_roles=["reporting_admin"],
        )
        tpl = ReportingVisualizationTemplate.objects.create(
            code="tpl_bar",
            title="Bar Tpl",
            kind="bar",
            config_template={"x_axis": "{{cat}}", "title": "Chart: {{cat}}"},
            dimension_slots=[{"name": "cat", "required": True}],
            metric_slots=[],
        )
        resolved = tpl._resolve_config({"cat": 'x", "injected": true, "a": "b'})
        self.assertEqual(set(resolved.keys()), {"x_axis", "title"})
        self.assertEqual(resolved["x_axis"], 'x", "injected": true, "a": "b')

        denied = tpl.instantiate(
            ds.pk,
            bindings={"cat": "username"},
            context=ReportingExecutionContext(user=self.author1),
        )
        self.assertFalse(denied["success"])

        bad_field = tpl.instantiate(
            ds.pk,
            bindings={"cat": "nonexistent__secret__field"},
            context=ReportingExecutionContext(user=self.admin_user),
        )
        self.assertFalse(bad_field["success"])

        ok = tpl.instantiate(
            ds.pk,
            bindings={"cat": "username"},
            code="tpl_bar_inst",
            context=ReportingExecutionContext(user=self.admin_user),
        )
        self.assertTrue(ok["success"])

    def test_studio_visibility_ownership_memoization_and_single_build(self) -> None:
        secret_ds = ReportingDataset.objects.create(
            code="studio_secret_cat",
            title="Secret Catalog",
            source_app_label="auth",
            source_model="user",
            origin=ReportingDataset.Origin.CATALOG,
            allowed_roles=["reporting_admin"],
        )
        own_studio_ds = ReportingDataset.objects.create(
            code="studio_own",
            title="Own Studio",
            source_app_label="auth",
            source_model="user",
            origin=ReportingDataset.Origin.STUDIO,
            created_by=self.author1,
            allowed_roles=["reporting_author"],
        )
        other_studio_ds = ReportingDataset.objects.create(
            code="studio_other",
            title="Other Studio",
            source_app_label="auth",
            source_model="user",
            origin=ReportingDataset.Origin.STUDIO,
            created_by=self.author2,
            allowed_roles=["reporting_author"],
        )
        secret_viz = ReportingVisualization.objects.create(
            dataset=secret_ds,
            code="secret_viz",
            title="Secret Viz",
            kind="kpi",
        )
        secret_report = ReportingReport.objects.create(
            code="secret_rep",
            title="Secret Rep",
            allowed_roles=["reporting_admin"],
        )

        svc1 = ReportingStudioService(SimpleNamespace(user=self.author1))
        visible_ds_codes = {item["code"] for item in svc1.list_datasets()}
        self.assertIn(own_studio_ds.code, visible_ds_codes)
        self.assertNotIn(secret_ds.code, visible_ds_codes)
        self.assertNotIn(secret_viz.code, {item["code"] for item in svc1.list_visualizations()})
        self.assertNotIn(secret_report.code, {item["code"] for item in svc1.list_reports()})

        with self.assertRaises(ReportingError):
            svc1.delete_dataset(secret_ds.pk)
        with self.assertRaises(ReportingError):
            svc1.delete_dataset(other_studio_ds.pk)
        with self.assertRaises(ReportingError):
            svc1.build_dataset(
                {
                    "id": other_studio_ds.pk,
                    "title": "Hijacked",
                    "source_app_label": "auth",
                    "source_model": "user",
                    "dimensions": [{"name": "username", "field": "username"}],
                }
            )

        with patch(
            "rail_django.extensions.reporting.studio.get_model_schema_for_user",
            return_value={
                "fields": [{"field_name": "username", "readable": True}],
                "relationships": [],
            },
        ) as schema_mock:
            svc1._schema("auth", "user")
            svc1._schema("auth", "USER")
            self.assertEqual(schema_mock.call_count, 1)

        with patch.object(
            svc1, "build_dataset", wraps=svc1.build_dataset
        ) as build_spy:
            with patch.object(
                svc1, "_preview_built_dataset", return_value={"rows": []}
            ):
                svc1.save_dataset(
                    {
                        "title": "My Valid Studio DS",
                        "source_app_label": "auth",
                        "source_model": "user",
                        "dimensions": [{"name": "username", "field": "username"}],
                        "metrics": [],
                        "record_fields": ["username"],
                    }
                )
            self.assertEqual(build_spy.call_count, 1)
