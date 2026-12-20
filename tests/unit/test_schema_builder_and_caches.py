import json
import tempfile
import warnings
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import graphene
from django.db import models
from django.test import SimpleTestCase, TestCase, override_settings
from graphql import (
    GraphQLField,
    GraphQLObjectType,
    GraphQLSchema,
    GraphQLString,
    parse,
)

from rail_django.core.middleware.stack import DEFAULT_MIDDLEWARE
from rail_django.core.registry import SchemaInfo, SchemaRegistry
from rail_django.core.schema import SchemaBuilder
from rail_django.core.settings import QueryGeneratorSettings, TypeGeneratorSettings
from rail_django.debugging.debug_hooks.hooks import DebugHooks
from rail_django.debugging.error_tracking.tracker import ErrorTracker
from rail_django.debugging.performance_monitor.monitor import (
    PerformanceMonitor as DebugPerformanceMonitor,
)
from rail_django.extensions.optimization.cache import _build_query_cache_key
from rail_django.extensions.optimization.config import QueryOptimizationConfig
from rail_django.extensions.optimization.decorators import optimize_query
from rail_django.extensions.optimization.monitor import PerformanceMonitor
from rail_django.extensions.performance_metrics import PerformanceMetricsCollector
from rail_django.extensions.persisted_queries import (
    PERSISTED_QUERY_NOT_ALLOWED,
    _ALLOWLIST_FILE_CACHE,
    resolve_persisted_query,
)
from rail_django.extensions.query_cache import InMemoryQueryCacheBackend
from rail_django.generators.filters.generator import NestedFilterInputGenerator
from rail_django.generators.types.generator import TypeGenerator
from rail_django.validation.schema_validator import SchemaValidator


class WP4Parent(models.Model):
    title = models.CharField(max_length=50)

    class Meta:
        app_label = "rail_django"
        managed = False


class WP4Target(models.Model):
    code = models.CharField(max_length=20, primary_key=True)
    name = models.CharField(max_length=50)

    class Meta:
        app_label = "rail_django"
        managed = False


class WP4CollidingTarget(models.Model):
    label = models.CharField(max_length=50)

    class Meta:
        app_label = "auth"
        managed = False


WP4CollidingTarget.__name__ = "WP4Target"


class WP41SchemaAndGeneratorsTests(TestCase):
    def test_relation_input_distinguishes_fk_and_m2m_types(self):
        gen = TypeGenerator()
        fk_type = gen.relation_input_generator.generate_relation_input_type(
            WP4Target, "fk", parent_model=WP4Parent
        )
        m2m_type = gen.relation_input_generator.generate_relation_input_type(
            WP4Target, "m2m", parent_model=WP4Parent
        )
        self.assertNotEqual(fk_type.__name__, m2m_type.__name__)
        self.assertIn("Fk", fk_type.__name__)
        self.assertIn("M2M", m2m_type.__name__)

    def test_nested_where_input_depth_and_app_collision_disambiguation(self):
        gen = NestedFilterInputGenerator(max_nested_depth=2)
        depth0 = gen.generate_where_input(WP4Target, depth=0)
        depth1 = gen.generate_where_input(WP4Target, depth=1)
        self.assertEqual(depth0.__name__, "WP4TargetWhereInput")
        self.assertEqual(depth1.__name__, "WP4TargetWhereInputDepth1")

        colliding = gen.generate_where_input(WP4CollidingTarget, depth=0)
        self.assertEqual(colliding.__name__, "AuthWP4TargetWhereInput")

    def test_type_generator_isolates_field_type_maps_and_merges_meta(self):
        base_map_before = TypeGenerator.FIELD_TYPE_MAP.copy()
        with override_settings(
            RAIL_DJANGO_GRAPHQL_SCHEMAS={
                "custom_iso": {
                    "type_settings": {
                        "custom_field_mappings": {models.TextField: graphene.Int}
                    }
                }
            }
        ):
            g1 = TypeGenerator(
                settings=TypeGeneratorSettings(
                    custom_field_mappings={models.TextField: graphene.Int},
                ),
                schema_name="custom_iso",
            )
            g2 = TypeGenerator(
                settings=TypeGeneratorSettings(),
                schema_name="default",
            )

        self.assertIsNot(g1.FIELD_TYPE_MAP, TypeGenerator.FIELD_TYPE_MAP)
        self.assertEqual(g1.FIELD_TYPE_MAP[models.TextField], graphene.Int)
        self.assertNotEqual(g2.FIELD_TYPE_MAP[models.TextField], graphene.Int)
        self.assertEqual(TypeGenerator.FIELD_TYPE_MAP, base_map_before)

        g2.query_settings = QueryGeneratorSettings(use_relay=False)
        obj_type = g2.generate_object_type(WP4Target)
        self.assertFalse(obj_type._meta.convert_choices_to_enum)
        self.assertEqual(tuple(obj_type._meta.interfaces), ())

        g2.query_settings = QueryGeneratorSettings(use_relay=True)
        g2._type_registry.clear()
        relay_type = g2.generate_object_type(WP4Target)
        self.assertIn(graphene.relay.Node, relay_type._meta.interfaces)

    def test_generate_input_type_handles_non_id_primary_key(self):
        gen = TypeGenerator()
        create_in = gen.generate_input_type(WP4Target, mutation_type="create")
        update_in = gen.generate_input_type(WP4Target, mutation_type="update")
        # Natural non-default PK can be passed on create; optional on update
        self.assertIn("code", create_in._meta.fields)
        self.assertIn("code", update_in._meta.fields)
        self.assertFalse(isinstance(update_in._meta.fields["code"].type, graphene.NonNull))

    def test_registry_preserves_app_label_and_builder_uses_unified_middleware(self):
        registry = SchemaRegistry()
        registry._schemas["scoped"] = SchemaInfo(
            name="scoped",
            apps=["auth", "contenttypes"],
            models=["auth.user"],
            exclude_models=["contenttypes.contenttype"],
        )
        models_list = registry.get_models_for_schema("scoped")
        labels = {m._meta.label_lower for m in models_list}
        self.assertEqual(labels, {"auth.user"})

        builder = SchemaBuilder(schema_name="default")
        builder.invalidate_configuration()
        self.assertNotIn("schema_settings", builder._raw_settings)

        schema = builder.get_schema(model_list=[WP4Target])
        self.assertIsNotNone(schema)
        mw_classes = {type(m) for m in builder.get_middleware()}
        self.assertTrue(set(DEFAULT_MIDDLEWARE).issubset(mw_classes))

    def test_schema_validator_thread_safe_and_detects_cycles(self):
        # Build A <-> B cycle in GraphQLSchema
        a_fields = {}
        b_fields = {}
        TypeA = GraphQLObjectType("NodeA", lambda: a_fields)
        TypeB = GraphQLObjectType("NodeB", lambda: b_fields)
        a_fields["b"] = GraphQLField(TypeB)
        b_fields["a"] = GraphQLField(TypeA)
        Query = GraphQLObjectType("Query", {"root": GraphQLField(TypeA), "ok": GraphQLField(GraphQLString)})
        gql_schema = GraphQLSchema(query=Query)

        validator = SchemaValidator()
        res = validator.validate_schema(name="valid_name", schema=gql_schema)
        self.assertTrue(
            any("NodeA" in w and "NodeB" in w for w in res.warnings),
            msg=res.warnings,
        )

        # Concurrent validation of valid vs invalid schema names should not cross-contaminate
        def run_validate(name: str):
            return validator.validate_schema(name=name, schema=gql_schema).is_valid

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(
                pool.map(
                    run_validate,
                    ["alpha_schema", "1bad", "beta_schema", "admin"] * 4,
                )
            )
        self.assertEqual(results, [True, False, True, False] * 4)


class WP42CachesPersistedAndDebuggingTests(TestCase):
    def test_query_cache_key_uses_ast_fragments_and_tenant(self):
        doc1 = parse("query Q { ...F } fragment F on User { id }")
        doc2 = parse("query Q { ...F } fragment F on User { id email }")
        op1 = doc1.definitions[0]
        frag1 = {"F": doc1.definitions[1]}
        op2 = doc2.definitions[0]
        frag2 = {"F": doc2.definitions[1]}

        info1 = SimpleNamespace(
            operation=op1,
            fragments=frag1,
            field_name="user",
            variable_values={},
            context=SimpleNamespace(tenant_id="t1"),
        )
        info2 = SimpleNamespace(
            operation=op2,
            fragments=frag2,
            field_name="user",
            variable_values={},
            context=SimpleNamespace(tenant_id="t1"),
        )
        info3 = SimpleNamespace(
            operation=op1,
            fragments=frag1,
            field_name="user",
            variable_values={},
            context=SimpleNamespace(tenant_id="t2"),
        )
        k1 = _build_query_cache_key(info1, schema_name="default", versions=["v1"], user_id="1", cache_buster=None)
        k2 = _build_query_cache_key(info2, schema_name="default", versions=["v1"], user_id="1", cache_buster=None)
        k3 = _build_query_cache_key(info3, schema_name="default", versions=["v1"], user_id="1", cache_buster=None)
        self.assertNotEqual(k1, k2)
        self.assertNotEqual(k1, k3)

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")

            @optimize_query(enable_caching=True)
            def _fn(root, info):
                return "ok"

            self.assertTrue(
                any(issubclass(w.category, DeprecationWarning) for w in caught)
            )

    def test_optimization_monitor_counts_queries_with_debug_false_and_caps_lru(self):
        cfg = QueryOptimizationConfig(enable_performance_monitoring=True, log_slow_queries=False)
        monitor = PerformanceMonitor(cfg, max_tracked_queries=2, max_entries_per_query=2)
        from django.contrib.auth import get_user_model

        with override_settings(DEBUG=False):
            with monitor.monitor_query("q1"):
                _ = get_user_model().objects.exists()
            self.assertGreaterEqual(
                monitor.get_performance_stats("q1")["avg_query_count"], 1
            )
            with monitor.monitor_query("q2"):
                pass
            with monitor.monitor_query("q3"):
                pass
        self.assertNotIn("q1", monitor.metrics)
        self.assertEqual(set(monitor.metrics.keys()), {"q2", "q3"})

    def test_in_memory_cache_and_persisted_queries_security_and_bounds(self):
        backend = InMemoryQueryCacheBackend(max_entries=2, max_versions=2)
        backend.set("k1", 1)
        backend.set("k2", 2)
        self.assertEqual(backend.get("k1"), 1)  # touch k1
        backend.set("k3", 3)
        self.assertIsNone(backend.get("k2"))  # LRU evicted k2
        self.assertEqual(backend.get("k1"), 1)

        with tempfile.TemporaryDirectory() as tmpdir:
            allow_file = Path(tmpdir) / "allowlist.json"
            from hashlib import sha256

            q_ok = "{ __typename }"
            q_new = "{ hello }"
            sha_ok = sha256(q_ok.encode("utf-8")).hexdigest()
            sha_new = sha256(q_new.encode("utf-8")).hexdigest()
            allow_file.write_text(json.dumps({sha_ok: q_ok}), encoding="utf-8")

            _ALLOWLIST_FILE_CACHE.clear()
            with override_settings(
                RAIL_DJANGO_GRAPHQL={
                    "persisted_query_settings": {
                        "enabled": True,
                        "allow_unregistered": False,
                        "enforce_allowlist": False,
                        "allowlist_path": str(allow_file),
                    }
                }
            ):
                res_bad = resolve_persisted_query(
                    {"query": q_new, "extensions": {"persistedQuery": {"sha256Hash": sha_new}}}
                )
                self.assertEqual(res_bad.error_code, PERSISTED_QUERY_NOT_ALLOWED)

                res_ok = resolve_persisted_query(
                    {"extensions": {"persistedQuery": {"sha256Hash": sha_ok}}}
                )
                self.assertEqual(res_ok.query, q_ok)
                # Calling twice hits mtime-cached allowlist
                res_ok_2 = resolve_persisted_query(
                    {"extensions": {"persistedQuery": {"sha256Hash": sha_ok}}}
                )
                self.assertEqual(res_ok_2.query, q_ok)

            with override_settings(
                RAIL_DJANGO_GRAPHQL={
                    "persisted_query_settings": {
                        "enabled": True,
                        "allow_unregistered": False,
                        "enforce_allowlist": False,
                    }
                }
            ):
                res_empty_reject = resolve_persisted_query(
                    {"query": q_new, "extensions": {"persistedQuery": {"sha256Hash": sha_new}}}
                )
                self.assertEqual(res_empty_reject.error_code, PERSISTED_QUERY_NOT_ALLOWED)

    def test_metrics_collector_and_debugging_bounds_and_redaction(self):
        collector = PerformanceMetricsCollector(max_history_size=5, max_unique_queries=2)
        collector.record_query_execution("query Q1 { a }", 0.01)
        collector.record_query_execution("query Q2 { b }", 0.02)
        collector.record_query_execution("query Q3 { c }", 0.03)
        self.assertEqual(len(collector.query_frequency), 2)
        dist = collector.get_execution_time_distribution()
        self.assertEqual(dist.total_requests, 3)

        hooks = DebugHooks(max_sessions=2)
        hooks.create_session("s1")
        hooks.create_session("s2")
        hooks.create_session("s3")
        self.assertIsNone(hooks.get_session("s1"))
        sanitized = hooks._sanitize_variables(
            {
                "input": {"password": "pw", "nestedList": [{"api_secret": "sec", "ok": "v"}]},
                "ok": "plain",
            }
        )
        self.assertEqual(sanitized["input"]["password"], "[REDACTED]")
        self.assertEqual(sanitized["input"]["nestedList"][0]["api_secret"], "[REDACTED]")
        self.assertEqual(sanitized["input"]["nestedList"][0]["ok"], "v")

        tracker = ErrorTracker()
        tracker.track_error(RuntimeError("boom"))
        trends = tracker.get_error_trends(hours_back=24, time_buckets=4)
        self.assertTrue(len(trends) >= 1)

        dbg_monitor = DebugPerformanceMonitor()
        self.assertFalse(dbg_monitor.enable_system_monitoring)
        self.assertFalse(dbg_monitor._system_monitor_running)
