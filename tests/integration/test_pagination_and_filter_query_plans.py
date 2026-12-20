"""Integration tests for WP-5.2 and WP-5.3 query plans & batching."""

from types import SimpleNamespace

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection, models
from django.test import RequestFactory, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from graphql import GraphQLError

from unittest.mock import patch

from rail_django.config_proxy import clear_runtime_settings, configure_schema_settings
from rail_django.extensions.excel.builder.styles import _apply_cell_style, _cached_font
from rail_django.extensions.exporting.exporter.base import ModelExporterBase
from rail_django.extensions.importing.models import ImportBatch, ImportBatchStatus, ImportRow
from rail_django.extensions.importing.services.batch_service import (
    get_import_batch,
    patch_import_rows,
)
from rail_django.extensions.table.services.bulk_edit import apply_bulk_edit
from rail_django.generators.filters import NestedFilterApplicator
from rail_django.generators.filters.mixins.quick_filter import QuickFilterMixin
from rail_django.generators.nested.handler import NestedOperationHandler
from rail_django.generators.queries.generator import QueryGenerator
from rail_django.generators.queries.pagination import EmptyPaginatedResult
from rail_django.testing import build_schema
from test_app.models import Category, Post, Tag

User = get_user_model()
SCHEMA = "wp52_pagination_batch"


class PaginationAndFilterQueryPlanTests(TestCase):
    def setUp(self):
        cache.clear()
        self.factory = RequestFactory()
        self.admin = User.objects.create_superuser("wp52_admin", password="x")
        for i in range(6):
            Category.objects.create(name=f"Cat-{i}")

        clear_runtime_settings(SCHEMA)
        self.schema = build_schema(
            schema_name=SCHEMA,
            apps=["test_app"],
            settings={
                "query_settings": {
                    "enable_pagination": True,
                    "default_page_size": 2,
                }
            },
        ).schema

    def tearDown(self):
        clear_runtime_settings(SCHEMA)

    def _exec(self, query):
        request = self.factory.post("/graphql/")
        request.user = self.admin
        request.schema_name = SCHEMA
        return self.schema.execute(query, context_value=request)

    def test_pagination_omits_count_query_when_total_count_not_selected(self):
        query_no_count = (
            "{ categoryPage(page: 1, perPage: 2) { items { id name } pageInfo { hasNextPage } } }"
        )
        with CaptureQueriesContext(connection) as ctx:
            res = self._exec(query_no_count)
        self.assertFalse(res.errors, msg=res.errors)
        sqls = [q["sql"].upper() for q in ctx]
        self.assertFalse(
            any("COUNT(*)" in s for s in sqls),
            msg=f"Unexpected COUNT(*) executed: {sqls}",
        )
        self.assertTrue(res.data["categoryPage"]["pageInfo"]["hasNextPage"])

        empty = EmptyPaginatedResult(per_page=10)
        self.assertFalse(empty.page_info.count_is_estimated)

        # Stale estimated total_count=1 must not clamp tail page=3 requests
        query_estimated_tail = (
            '{ categoryPage(page: 3, perPage: 2, orderBy: ["name"]) '
            "{ items { id name } pageInfo { totalCount countIsEstimated currentPage } } }"
        )
        with patch(
            "rail_django.generators.queries.pagination._resolve_total_count",
            return_value=(1, True),
        ):
            tail_res = self._exec(query_estimated_tail)
        self.assertFalse(tail_res.errors, msg=tail_res.errors)
        tail_page = tail_res.data["categoryPage"]
        self.assertEqual(len(tail_page["items"]), 2)
        self.assertTrue(tail_page["pageInfo"]["countIsEstimated"])
        self.assertEqual(tail_page["pageInfo"]["currentPage"], 3)

    def test_distinct_on_failure_raises_graphql_error_and_quick_fields_include_text(self):
        class RichTextModel(models.Model):
            slug = models.CharField(max_length=32, db_index=True)
            title = models.CharField(max_length=120)
            body = models.TextField()

            class Meta:
                app_label = "test_app"
                managed = False

        mixin = QuickFilterMixin()
        defaults = mixin.get_default_quick_filter_fields(RichTextModel)
        # Text fields stay searchable: dropping them silently hides results.
        self.assertEqual(defaults, ["slug", "title", "body"])

        # Broken window expression should raise GraphQLError instead of returning unfiltered rows
        from rail_django.generators.types import TypeGenerator

        qgen = QueryGenerator(TypeGenerator(schema_name=SCHEMA), schema_name=SCHEMA)
        with self.assertRaises(GraphQLError):
            qgen._apply_distinct_on(
                Category.objects.all(),
                distinct_on=["nonexistent_col_xyz"],
                order_by=["id"],
            )

    def test_db_where_runs_before_property_filters(self):
        class PropCategory(Category):
            class Meta:
                proxy = True
                app_label = "test_app"

            @property
            def expensive_flag(self):
                return self.name == "Cat-0"

        applicator = NestedFilterApplicator(schema_name=SCHEMA)
        qs = applicator.apply_where_filter(
            PropCategory.objects.all(),
            {"name": {"eq": "Cat-0"}, "expensive_flag": {"eq": True}},
            model=PropCategory,
        )
        self.assertEqual([c.name for c in qs], ["Cat-0"])

    def test_wp53_nested_excel_import_table_and_export_batching(self):
        # 1. Nested M2M batched add/remove
        cat = Category.objects.first()
        post = Post.objects.create(title="NestedBatch", category=cat)
        tags = [Tag.objects.create(name=f"bt{i}") for i in range(4)]
        handler = NestedOperationHandler()
        info = SimpleNamespace(context=SimpleNamespace(user=self.admin, schema_name=SCHEMA))

        with CaptureQueriesContext(connection) as ctx_conn:
            handler.handle_connect(post, "tags", [t.pk for t in tags], info, is_m2m=True, is_reverse=False)
        self.assertEqual(post.tags.count(), 4)
        self.assertLessEqual(len(ctx_conn), 4)

        handler.handle_disconnect(post, "tags", [t.pk for t in tags[:2]], info, is_m2m=True, is_reverse=False)
        self.assertEqual(post.tags.count(), 2)

        # 2. Excel cached style reuse across cells
        try:
            import openpyxl

            wb = openpyxl.Workbook()
            ws = wb.active
            c1, c2 = ws.cell(row=2, column=1, value="a"), ws.cell(row=3, column=1, value="b")
            _apply_cell_style(c1, {"font_size": 10}, row_idx=0)
            _apply_cell_style(c2, {"font_size": 10}, row_idx=0)
            self.assertIs(_cached_font(False, 10, None), _cached_font(False, 10, None))
            self.assertEqual(c1.font.size, 10)
            self.assertEqual(c2.font.size, 10)
        except ImportError:
            pass

        # 3. Importing: lazy relations & batched patch_import_rows
        batch = ImportBatch.objects.create(
            app_label="test_app",
            model_name="Category",
            template_id="tpl",
            template_version="1",
            uploaded_by_user_id=str(self.admin.id),
            file_name="cats.csv",
            file_format="csv",
            status=ImportBatchStatus.UPLOADED,
        )
        for idx in range(1, 5):
            ImportRow.objects.create(batch=batch, row_number=idx, source_values={}, edited_values={"name": f"A{idx}"})

        loaded = get_import_batch(str(batch.id))
        self.assertNotIn("rows", getattr(loaded, "_prefetched_objects_cache", {}))
        patched = patch_import_rows(
            batch,
            [{"row_number": idx, "edited_values": {"name": f"B{idx}"}} for idx in range(1, 5)],
        )
        self.assertEqual(len(patched), 4)

        # 4. Table bulk_edit uses bulk_update when model has default save & no signals
        cat_ids = [str(c.pk) for c in Category.objects.all()[:3]]
        with override_settings(TABLE_V3_ENABLE_MUTATIONS=True):
            res = apply_bulk_edit(
                "test_app",
                "Category",
                cat_ids,
                {"name": "BulkUpdated"},
                user=self.admin,
                info=info,
            )
        self.assertTrue(res["ok"], msg=res)
        self.assertEqual(res["affectedCount"], 3)

        # 5. Exporter _visible_or_none does not materialize entire table into a set
        req = self.factory.get("/export/")
        req.user = self.admin
        exporter = ModelExporterBase(
            app_name="test_app", model_name="Category", request=req
        )
        self.assertIs(exporter._visible_or_none(cat), cat)
