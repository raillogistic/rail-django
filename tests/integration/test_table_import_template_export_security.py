"""Security regression tests for table, importing, templating, excel, and exporting."""

from __future__ import annotations

import io
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
import zipfile

import openpyxl
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core.cache import cache
from django.core.exceptions import PermissionDenied
from django.test import RequestFactory, TestCase, override_settings
from graphql import GraphQLError

from rail_django.extensions.excel.builder.worksheet import render_excel_sheet
from rail_django.extensions.excel.jobs import (
    _build_excel_cache_key,
    generate_excel_async,
)
from rail_django.extensions.exporting.exporter.csv_export import CSVExportMixin
from rail_django.extensions.exporting.exporter.excel_export import ExcelExportMixin
from rail_django.extensions.exporting.exporter.formatters import FieldFormatter
from rail_django.extensions.importing.constants import ImportIssueCode
from rail_django.extensions.importing.models import ImportBatch, ImportIssue
from rail_django.extensions.importing.schema.mutations import (
    DeleteModelImportBatchMutation,
    UpdateModelImportBatchMutation,
)
from rail_django.extensions.importing.schema.queries import ImportQuery
from rail_django.extensions.importing.services.access_control import (
    require_batch_access,
    require_import_access,
)
from rail_django.extensions.importing.services.batch_service import list_import_batches
from rail_django.extensions.importing.services.error_report import generate_error_report
from rail_django.extensions.importing.services.errors import ImportServiceError
from rail_django.extensions.importing.services.file_parser import parse_uploaded_file
from rail_django.extensions.importing.services.row_validator import find_targets
from rail_django.extensions.table.cache.keys import table_rows_key
from rail_django.extensions.table.cache.store import (
    clear_cache_prefix,
    get_cache,
    set_cache,
)
from rail_django.extensions.table.extraction.table_config_extractor import (
    extract_table_config,
)
from rail_django.extensions.table.schema.subscriptions import TableSubscriptions
from rail_django.extensions.table.security.access import (
    _graphql_guard_allows_table_read,
)
from rail_django.extensions.table.services import subscription_manager
from rail_django.extensions.table.services.action_executor import execute_table_action
from rail_django.extensions.table.services.bulk_edit import apply_bulk_edit
from rail_django.extensions.table.services.data_resolver import resolve_table_rows
from rail_django.extensions.templating.config import _build_safe_url_fetcher
from rail_django.extensions.templating.views import PdfTemplateView


User = get_user_model()


class TableImportTemplateExportSecurityTests(TestCase):
    """Covers WP-2.3 security, cache scoping, upload guards, SSRF, and formulas."""

    def setUp(self) -> None:
        cache.clear()
        self.factory = RequestFactory()
        self.admin_user = User.objects.create_user(
            username="wp23_admin", password="pw", is_superuser=True, is_staff=True
        )
        self.user_a = User.objects.create_user(username="wp23_a", password="pw")
        self.user_b = User.objects.create_user(username="wp23_b", password="pw")
        add_group = Permission.objects.get(
            content_type__app_label="auth",
            content_type__model="group",
            codename="add_group",
        )
        view_group = Permission.objects.get(
            content_type__app_label="auth",
            content_type__model="group",
            codename="view_group",
        )
        change_group = Permission.objects.get(
            content_type__app_label="auth",
            content_type__model="group",
            codename="change_group",
        )
        delete_group = Permission.objects.get(
            content_type__app_label="auth",
            content_type__model="group",
            codename="delete_group",
        )
        self.user_a.user_permissions.add(add_group, view_group, change_group, delete_group)
        self.user_b.user_permissions.add(add_group, view_group, change_group, delete_group)

    def tearDown(self) -> None:
        cache.clear()

    def test_table_cache_tenant_keys_empty_visible_fields_and_guard_fail_closed(self) -> None:
        cfg = extract_table_config(Group, visible_fields=[])
        self.assertEqual(cfg["columns"], [])
        self.assertEqual(cfg["quickSearchFields"], [])

        k_t1 = table_rows_key(
            "auth", "Group", user_scope="u1", payload={"p": 1}, tenant_id="t1"
        )
        k_t2 = table_rows_key(
            "auth", "Group", user_scope="u1", payload={"p": 1}, tenant_id="t2"
        )
        self.assertNotEqual(k_t1, k_t2)

        set_cache(k_t1, {"items": ["a"]}, ttl_seconds=60)
        self.assertEqual(get_cache(k_t1), {"items": ["a"]})
        clear_cache_prefix("table:rows:auth:Group")
        self.assertIsNone(get_cache(k_t1))
        k_t1_after = table_rows_key(
            "auth", "Group", user_scope="u1", payload={"p": 1}, tenant_id="t1"
        )
        self.assertNotEqual(k_t1, k_t1_after)

        with patch(
            "rail_django.extensions.table.security.access.get_model_graphql_meta",
            return_value=SimpleNamespace(
                describe_operation_guard=MagicMock(side_effect=RuntimeError("boom"))
            ),
        ):
            self.assertFalse(
                _graphql_guard_allows_table_read(self.admin_user, Group, operation="list")
            )

    def test_table_subscriptions_bulk_edit_and_data_resolver_scoping(self) -> None:
        subs = TableSubscriptions()
        anon_info = SimpleNamespace(context=SimpleNamespace(user=None, schema_name="default"))
        with self.assertRaises(GraphQLError):
            subs.resolve_tableRowsChanged(anon_info, app="auth", model="Group")

        bad_model_info = SimpleNamespace(
            context=SimpleNamespace(user=self.admin_user, schema_name="default")
        )
        with self.assertRaises(GraphQLError):
            subs.resolve_tableUserPresence(bad_model_info, app="auth", model="DoesNotExist")

        valid_info = SimpleNamespace(
            context=SimpleNamespace(user=self.user_a, schema_name="default")
        )
        presence = subs.resolve_tableUserPresence(valid_info, app="auth", model="Group")
        self.assertEqual(presence["userId"], str(self.user_a.pk))

        # Bounded capacity eviction on presence/subscriptions
        subscription_manager._subscriptions.clear()
        for idx in range(subscription_manager._MAX_USERS_PER_TABLE + 5):
            subscription_manager.subscribe("auth", "Group", f"u-{idx}")
        self.assertEqual(
            len(subscription_manager._subscriptions["auth.Group"]),
            subscription_manager._MAX_USERS_PER_TABLE,
        )

        # Row cap & get_visible_queryset enforcement
        res_cap = apply_bulk_edit(
            "auth",
            "Group",
            list(range(205)),
            {"name": "x"},
            user=self.admin_user,
            info=bad_model_info,
        )
        self.assertFalse(res_cap["ok"])

        g1 = Group.objects.create(name="wp23_g1")
        with patch(
            "rail_django.extensions.table.services.data_resolver.get_visible_queryset",
            return_value=Group.objects.none(),
        ) as vis_mock:
            data = resolve_table_rows({"app": "auth", "model": "Group"}, info=valid_info)
        vis_mock.assert_called_once()
        self.assertEqual(data["items"], [])

        with patch(
            "rail_django.extensions.table.services.action_executor.get_visible_queryset",
            return_value=Group.objects.none(),
        ):
            act_res = execute_table_action(
                {
                    "app": "auth",
                    "model": "Group",
                    "actionId": "delete",
                    "rowIds": [str(g1.pk)],
                },
                user=self.admin_user,
                info=bad_model_info,
            )
        self.assertEqual(act_res["affectedIds"], [])
        self.assertTrue(Group.objects.filter(pk=g1.pk).exists())

    def test_importing_batch_ownership_guards_and_error_report_sanitization(self) -> None:
        batch_a = ImportBatch.objects.create(
            app_label="auth",
            model_name="Group",
            template_id="auth.Group",
            template_version="v1",
            uploaded_by_user_id=str(self.user_a.pk),
            file_name="groups.csv",
            file_format="CSV",
        )
        require_batch_access(self.user_a, batch_a)
        with self.assertRaises(PermissionDenied):
            require_batch_access(self.user_b, batch_a)

        total, results = list_import_batches(user=self.user_b)
        self.assertEqual(total, 0)
        self.assertEqual(results, [])

        imp_query = ImportQuery()
        info_b = SimpleNamespace(context=SimpleNamespace(user=self.user_b, schema_name="default"))
        with self.assertRaises(PermissionDenied):
            imp_query.resolve_model_import_batch(info_b, str(batch_a.id))
        with self.assertRaises(PermissionDenied):
            UpdateModelImportBatchMutation().mutate(
                info_b,
                {"batch_id": str(batch_a.id), "action": "VALIDATE"},
            )
        with self.assertRaises(PermissionDenied):
            DeleteModelImportBatchMutation().mutate(
                info_b,
                {"batch_id": str(batch_a.id)},
            )

        with patch(
            "rail_django.extensions.importing.services.access_control.get_model_graphql_meta",
            return_value=SimpleNamespace(
                describe_operation_guard=MagicMock(
                    return_value={"guarded": True, "allowed": False}
                )
            ),
        ):
            with self.assertRaises(PermissionDenied):
                require_import_access(self.user_a, "auth", "Group")

        ImportIssue.objects.create(
            batch=batch_a,
            row_number=1,
            field_path="=name",
            code="ERR",
            severity="ERROR",
            stage="PARSE",
            message="=CMD|'/C calc'!A0",
        )
        report_path = generate_error_report(batch_a)
        with open(report_path, "r", encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn("'=name", text)
        self.assertIn("'=CMD", text)

        g1 = Group.objects.create(name="wp23_target")
        with patch(
            "rail_django.extensions.importing.services.row_validator.get_visible_queryset",
            return_value=Group.objects.none(),
        ):
            targets = find_targets(Group, ["name"], [{"name": "wp23_target"}], info=info_b)
        self.assertEqual(targets[0][1], "CREATE")

    def test_importing_file_parser_upload_bounds_zip_bomb_and_xxe(self) -> None:
        class _OversizedDeclaredUpload:
            size = 5000

            def read(self, n=-1):
                raise AssertionError("Should not read when size exceeds limit")

        with self.assertRaises(ImportServiceError) as cm:
            parse_uploaded_file(
                _OversizedDeclaredUpload(),
                file_format="CSV",
                max_rows=10,
                max_file_size_bytes=100,
            )
        self.assertEqual(cm.exception.code, ImportIssueCode.FILE_TOO_LARGE)

        # XXE / DOCTYPE rejection in XLSX XML entry
        xxe_buf = io.BytesIO()
        with zipfile.ZipFile(xxe_buf, "w") as zf:
            zf.writestr(
                "xl/workbook.xml",
                '<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><workbook/>',
            )
        with self.assertRaises(ImportServiceError) as cm_xxe:
            parse_uploaded_file(
                xxe_buf.getvalue(),
                file_format="XLSX",
                max_rows=10,
                max_file_size_bytes=1024 * 1024,
            )
        self.assertEqual(cm_xxe.exception.code, ImportIssueCode.INVALID_FILE_FORMAT)

        # Excessive ZIP entry count
        many_buf = io.BytesIO()
        with zipfile.ZipFile(many_buf, "w") as zf:
            for idx in range(205):
                zf.writestr(f"entry_{idx}.txt", "x")
        with self.assertRaises(ImportServiceError) as cm_many:
            parse_uploaded_file(
                many_buf.getvalue(),
                file_format="XLSX",
                max_rows=10,
                max_file_size_bytes=1024 * 1024,
            )
        self.assertEqual(cm_many.exception.code, ImportIssueCode.FILE_TOO_LARGE)

    def test_templating_ssrf_merge_cap_excel_cache_and_exporting_formulas(self) -> None:
        with override_settings(
            RAIL_DJANGO_TEMPLATING={"url_fetcher_allowlist": {"allow_remote": True, "schemes": ["http", "https"]}}
        ):
            fetcher = _build_safe_url_fetcher(None)
            self.assertIsNotNone(fetcher)
            with self.assertRaises(ValueError):
                fetcher("http://127.0.0.1/latest/meta-data/")

        view = PdfTemplateView()
        req = self.factory.get("/api/templates/x/1/", {"merge_pks": ",".join(str(i) for i in range(60))})
        with self.assertRaises(ValueError):
            view._parse_merge_pks(req, "1")

        # Excel cache keys vary by tenant_id & client_data and async payload captures both
        tpl_def = SimpleNamespace(
            url_path="auth/group/exp",
            title="Groups",
        )
        cfg = {"enable": True, "vary_on_user": True, "vary_on_client_data": True}
        k1 = _build_excel_cache_key(
            tpl_def, pk="1", user=self.admin_user, cache_settings=cfg, client_data={"a": 1}, tenant_id="t1"
        )
        k2 = _build_excel_cache_key(
            tpl_def, pk="1", user=self.admin_user, cache_settings=cfg, client_data={"a": 2}, tenant_id="t1"
        )
        k3 = _build_excel_cache_key(
            tpl_def, pk="1", user=self.admin_user, cache_settings=cfg, client_data={"a": 1}, tenant_id="t2"
        )
        self.assertNotEqual(k1, k2)
        self.assertNotEqual(k1, k3)

        async_req = self.factory.get("/api/excel/auth/group/exp/")
        async_req.user = self.admin_user
        async_req.tenant_id = "t_async"
        with patch("rail_django.extensions.excel.jobs.threading.Thread") as thread_cls:
            job_res = generate_excel_async(
                request=async_req,
                template_def=tpl_def,
                pk="1",
                client_data={"note": "v"},
            )
            thread_cls.assert_called_once()
        from rail_django.extensions.excel.jobs import _EXCEL_JOB_CACHE

        saved_payload = _EXCEL_JOB_CACHE.get_payload(job_res["job_id"])
        self.assertEqual(saved_payload["tenant_id"], "t_async")
        self.assertEqual(saved_payload["client_data"], {"note": "v"})

        # Excel worksheet formula neutralization
        wb = openpyxl.Workbook()
        ws = wb.active
        render_excel_sheet(ws, [["=Header", "Name"], ["=SUM(1,2)", "Safe"]], {})
        # xlsx: kept as plain text cells, never formulas, with no visible apostrophe.
        self.assertEqual((ws["A1"].value, ws["A1"].data_type), ("=Header", "s"))
        self.assertEqual((ws["A2"].value, ws["A2"].data_type), ("=SUM(1,2)", "s"))

        # Exporting CSV & Excel formula neutralization
        g_evil = Group.objects.create(name="=HYPERLINK(\"http://evil\")")

        class _DummyCsvExporter(CSVExportMixin):
            export_settings = {}
            model_name = "Group"

            def validate_fields(self, fields, export_settings=None):
                return [{"accessor": "name", "title": "=FormulaTitle"}]

            def get_queryset(self, *args, **kwargs):
                return Group.objects.filter(pk=g_evil.pk)

            _formatter = FieldFormatter()

            def get_field_value(self, instance, accessor):
                return self._formatter.format_value(getattr(instance, accessor))

        csv_out = _DummyCsvExporter().export_to_csv(["name"])
        self.assertIn("'=FormulaTitle", csv_out)
        self.assertIn("'=HYPERLINK", csv_out)

        class _DummyExcelExporter(ExcelExportMixin):
            export_settings = {}
            model_name = "Group"

            def validate_group_by(self, group_by, export_settings=None):
                return None

            def validate_fields(self, fields, export_settings=None):
                return [{"accessor": "name", "title": "=FormulaTitle"}]

            def get_queryset(self, *args, **kwargs):
                return Group.objects.filter(pk=g_evil.pk)

            _formatter = FieldFormatter()

            def get_field_value(self, instance, accessor):
                return self._formatter.format_value(getattr(instance, accessor))

        xls_bytes = _DummyExcelExporter().export_to_excel(["name"])
        wb_out = openpyxl.load_workbook(io.BytesIO(xls_bytes))
        ws_out = wb_out.active
        self.assertEqual(
            (ws_out["B1"].value, ws_out["B1"].data_type), ("=FormulaTitle", "s")
        )
        self.assertEqual(
            (ws_out["B2"].value, ws_out["B2"].data_type), (g_evil.name, "s")
        )
