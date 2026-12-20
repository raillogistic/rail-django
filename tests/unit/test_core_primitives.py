"""Unit tests for Phase 0 core primitives: GraphQLMeta, config_proxy, sanitization, packaging."""

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import tempfile
from unittest.mock import patch

from django.core.management import call_command
from django.db import models
from django.test import SimpleTestCase, override_settings
from django.test.utils import isolate_apps

from rail_django.config_proxy import (
    clear_runtime_settings,
    configure_schema_settings,
    get_setting,
)
from rail_django.core.meta import GraphQLMeta, get_model_graphql_meta
from rail_django.extensions.exporting.exporter.formatters import FieldFormatter
from rail_django.utils.sanitization import sanitize_spreadsheet_value


class GraphQLMetaThreadAndMROTests(SimpleTestCase):
    @isolate_apps("tests")
    def test_subclass_does_not_inherit_parent_graphql_meta_instance(self):
        class BaseRecord(models.Model):
            name = models.CharField(max_length=50)

            class GraphQLMeta(GraphQLMeta):
                fields = GraphQLMeta.Fields(exclude=["name"])

            class Meta:
                app_label = "tests"

        class ChildRecord(BaseRecord):
            extra = models.CharField(max_length=50)

            class GraphQLMeta(GraphQLMeta):
                fields = GraphQLMeta.Fields(include=["extra"])

            class Meta:
                app_label = "tests"

        parent_meta = get_model_graphql_meta(BaseRecord)
        child_meta = get_model_graphql_meta(ChildRecord)

        self.assertIsNot(parent_meta, child_meta)
        self.assertIs(parent_meta.model_class, BaseRecord)
        self.assertIs(child_meta.model_class, ChildRecord)
        self.assertEqual(child_meta.field_config.include, ["extra"])

    @isolate_apps("tests")
    def test_get_model_graphql_meta_is_thread_safe(self):
        class ConcurrentModel(models.Model):
            title = models.CharField(max_length=50)

            class Meta:
                app_label = "tests"

        init_calls = []
        original_init = GraphQLMeta.__init__

        def wrapped_init(self_meta, *args, **kwargs):
            init_calls.append(1)
            return original_init(self_meta, *args, **kwargs)

        with patch.object(GraphQLMeta, "__init__", wrapped_init):
            with ThreadPoolExecutor(max_workers=8) as pool:
                results = list(
                    pool.map(lambda _: get_model_graphql_meta(ConcurrentModel), range(16))
                )

        self.assertEqual(len(init_calls), 1)
        self.assertTrue(all(meta is results[0] for meta in results))


class ConfigProxySafetyTests(SimpleTestCase):
    def tearDown(self):
        clear_runtime_settings()

    def test_explicit_none_schema_override_wins_over_global_and_defaults(self):
        with override_settings(
            RAIL_DJANGO_GRAPHQL={"custom": {"flag": "global_val"}},
            RAIL_DJANGO_GRAPHQL_SCHEMAS={"s_none": {"custom": {"flag": None}}},
        ):
            self.assertIsNone(get_setting("custom.flag", "fallback", "s_none"))

    def test_mutating_returned_containers_does_not_corrupt_cache_or_defaults(self):
        first = get_setting("performance_settings")
        self.assertIsInstance(first, dict)
        original_depth = first["max_query_depth"]
        first["max_query_depth"] = 999999

        second = get_setting("performance_settings")
        self.assertEqual(second["max_query_depth"], original_depth)

        origins_a = get_setting("security_settings.allowed_origins", [])
        if isinstance(origins_a, list):
            origins_a.append("https://evil.example")
            origins_b = get_setting("security_settings.allowed_origins", [])
            self.assertNotIn("https://evil.example", origins_b)

    def test_section_dict_deep_merges_across_tiers(self):
        with override_settings(
            RAIL_DJANGO_GRAPHQL={"performance_settings": {"max_query_depth": 17}},
            RAIL_DJANGO_GRAPHQL_SCHEMAS={
                "s_merge": {"performance_settings": {"max_query_complexity": 420}}
            },
        ):
            section = get_setting("performance_settings", {}, "s_merge")
            self.assertEqual(section["max_query_depth"], 17)
            self.assertEqual(section["max_query_complexity"], 420)
            self.assertIn("enable_query_optimization", section)

    def test_concurrent_reads_and_runtime_updates(self):
        def worker(i: int):
            if i % 4 == 0:
                configure_schema_settings("s_conc", custom={"n": i})
            return get_setting("custom.n", -1, "s_conc")

        with ThreadPoolExecutor(max_workers=8) as pool:
            values = list(pool.map(worker, range(32)))
        self.assertEqual(len(values), 32)


class SpreadsheetSanitizationTests(SimpleTestCase):
    def test_sanitize_spreadsheet_value_escapes_formula_and_control_prefixes(self):
        for dangerous in ("=CMD|'/C calc'!A0", "  =1+1", "+1", "-1", "@SUM(A1)", "\tfoo", "\rfoo", "\nfoo"):
            sanitized = sanitize_spreadsheet_value(dangerous)
            self.assertTrue(sanitized.startswith("'"), f"Expected prefix for {dangerous!r}")

        self.assertEqual(sanitize_spreadsheet_value("=1+1", strategy="tab"), "\t=1+1")
        self.assertEqual(sanitize_spreadsheet_value("normal text"), "normal text")
        self.assertEqual(sanitize_spreadsheet_value(""), "")
        self.assertEqual(sanitize_spreadsheet_value(42), 42)
        self.assertIsNone(sanitize_spreadsheet_value(None))

        formatter = FieldFormatter()
        self.assertEqual(formatter.sanitize_formula_value("=1+1"), "'=1+1")


class ScaffoldingTemplateTests(SimpleTestCase):
    def test_app_template_uses_tpl_and_renders_cleanly(self):
        import rail_django

        template_dir = Path(rail_django.__file__).resolve().parent / "scaffolding" / "app_template"
        self.assertFalse((template_dir / "apps.py").exists())
        self.assertTrue((template_dir / "apps.py-tpl").exists())

        with tempfile.TemporaryDirectory() as tmpdir:
            target = os.path.join(tmpdir, "sample_app")
            os.makedirs(target, exist_ok=True)
            call_command("startapp", "sample_app", target, template=os.fspath(template_dir))
            rendered = Path(target, "apps.py").read_text(encoding="utf-8")
            self.assertIn("class SampleAppConfig(AppConfig):", rendered)
            self.assertIn('name = "sample_app"', rendered)
