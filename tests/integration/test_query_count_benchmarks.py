"""Integration benchmarks for WP-5.1: O(1) query counts and QueryAnalyzer safety."""

from types import SimpleNamespace

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection
from django.test import RequestFactory, TestCase
from django.test.utils import CaptureQueriesContext
from graphql import parse

from rail_django.config_proxy import clear_runtime_settings, configure_schema_settings
from rail_django.extensions.optimization.analyzer import QueryAnalyzer
from rail_django.extensions.optimization.config import QueryOptimizationConfig
from rail_django.generators.types.relation_counts import extract_selected_stats_fields
from rail_django.testing import build_schema
from test_app.models import Category, Product, Post, Tag

User = get_user_model()
SCHEMA = "wp51_query_benchmarks"


class QueryCountBenchmarkTests(TestCase):
    def setUp(self):
        cache.clear()
        self.factory = RequestFactory()
        self.admin = User.objects.create_superuser("wp51_admin", password="x")

        clear_runtime_settings(SCHEMA)
        self.schema = build_schema(
            schema_name=SCHEMA,
            apps=["test_app"],
            settings={
                "query_settings": {
                    "enable_pagination": True,
                    "default_page_size": 50,
                }
            },
        ).schema

    def tearDown(self):
        clear_runtime_settings(SCHEMA)

    def _exec(self, user, query):
        request = self.factory.post("/graphql/")
        request.user = user
        request.schema_name = SCHEMA
        return self.schema.execute(query, context_value=request)

    def _seed_dataset(self, cat_count: int):
        tags = [Tag.objects.create(name=f"t{i}") for i in range(3)]
        for i in range(cat_count):
            cat = Category.objects.create(name=f"Cat{i}")
            for j in range(2):
                post = Post.objects.create(
                    title=f"P-{i}-{j}",
                    category=cat,
                )
                post.tags.set(tags[:2])
                Product.objects.create(name=f"Prod-{i}-{j}", price=10 + j, category=cat)

    def _count_queries(self, query: str) -> int:
        with CaptureQueriesContext(connection) as ctx:
            result = self._exec(self.admin, query)
        self.assertFalse(result.errors, msg=result.errors)
        return len(ctx)

    def test_prefetched_relations_count_stats_and_row_permissions_stay_constant(self):
        queries = [
            "{ categoryPage(perPage: 50) { items { id name posts { id title } } } }",
            "{ postPage(perPage: 50) { items { id title category { name } tags { name } } } }",
            "{ categoryPage(perPage: 50) { items { id postsCount } } }",
            "{ categoryPage(perPage: 50) { items { id productsStats { totalCount priceSum } } } }",
            "{ categoryPage(perPage: 50) { items { id rowPermissions { canUpdate canDelete } } } }",
        ]

        # Measure with 2 parents (warm first so one-time content-type/auth caches settle)
        self._seed_dataset(2)
        for q in queries:
            self._count_queries(q)
        counts_small = [self._count_queries(q) for q in queries]

        # Scale up to 12 parents (6x more parents)
        for i in range(2, 12):
            cat = Category.objects.create(name=f"Cat{i}")
            post = Post.objects.create(
                title=f"P-{i}-0",
                category=cat,
            )
            post.tags.add(Tag.objects.first())
            Product.objects.create(name=f"Prod{i}", price=20 + i, category=cat)
        counts_large = [self._count_queries(q) for q in queries]

        for q, small_n, large_n in zip(queries, counts_small, counts_large):
            self.assertEqual(
                small_n,
                large_n,
                msg=f"Query count grew with N ({small_n} -> {large_n}) for: {q}",
            )

    def test_analyzer_cyclic_fragments_directives_and_only_qualification(self):
        doc = parse(
            """
            query Q($show: Boolean!) {
              postPage {
                ...FragA
                category @include(if: $show) { name }
              }
            }
            fragment FragA on Post { id ...FragB }
            fragment FragB on Post { ...FragA }
            """
        )
        analyzer = QueryAnalyzer(QueryOptimizationConfig())
        info = SimpleNamespace(
            field_nodes=[doc.definitions[0].selection_set.selections[0]],
            fragments={"FragA": doc.definitions[1], "FragB": doc.definitions[2]},
            variable_values={"show": False},
        )
        depth, complexity = analyzer._calculate_depth_and_complexity(info)
        self.assertGreaterEqual(depth, 1)
        self.assertGreaterEqual(complexity, 1)

        only_cols = analyzer._get_only_fields(
            Post,
            {"title", "category__name"},
            model_relative=True,
        )
        self.assertIn("category_id", only_cols)
        self.assertIn("category__name", only_cols)

    def test_selective_stats_field_extraction_and_lazy_core_performance(self):
        from rail_django.core import performance as perf_mod

        self.assertIsNotNone(perf_mod.get_query_optimizer())
        self.assertIsNotNone(perf_mod.get_complexity_analyzer())

        doc = parse("{ orderItemsStats { totalCount quantitySum } }")
        info = SimpleNamespace(
            field_nodes=[doc.definitions[0].selection_set.selections[0]],
            fragments={},
            variable_values={},
        )
        has_filters, selected = extract_selected_stats_fields(info)
        self.assertFalse(has_filters)
        self.assertEqual(selected, {"total_count", "quantity_sum"})
