"""Integration tests for WP-1.1: relation access control, grouping, Relay, ordering, SavedFilter."""

import json
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.cache import cache
from django.db import connection, models
from django.test import RequestFactory, TestCase
from django.test.utils import CaptureQueriesContext
from django.test.utils import isolate_apps
from graphql import GraphQLError

from rail_django.config_proxy import clear_runtime_settings, configure_schema_settings
from rail_django.core.meta import GraphQLMeta, get_model_graphql_meta
from rail_django.extensions.filters.models import SavedFilter
from rail_django.generators.queries.ordering import (
    apply_property_ordering,
    get_default_ordering,
    normalize_ordering_specs,
)
from rail_django.testing import build_schema
from test_app.models import Category, Post, Product, Profile, Tag

User = get_user_model()
SCHEMA = "wp11_relation_query_sec"


class RelationAndQuerySecurityTests(TestCase):
    def setUp(self):
        cache.clear()
        self.factory = RequestFactory()
        self.admin = User.objects.create_superuser("wp11_admin", password="x")

        self.post_only_user = User.objects.create_user("wp11_post_only", password="x")
        self.post_only_user.user_permissions.set(
            Permission.objects.filter(
                codename="view_post", content_type__app_label="test_app"
            )
        )
        self.post_only_user = User.objects.get(pk=self.post_only_user.pk)

        self.post_and_cat_user = User.objects.create_user("wp11_post_cat", password="x")
        self.post_and_cat_user.user_permissions.set(
            Permission.objects.filter(
                codename__in=["view_post", "view_category", "view_tag"],
                content_type__app_label="test_app",
            )
        )
        self.post_and_cat_user = User.objects.get(pk=self.post_and_cat_user.pk)

        self.cat_visible = Category.objects.create(name="VisibleCat")
        self.cat_hidden = Category.objects.create(name="HiddenCat")
        self.p1 = Post.objects.create(title="P1", category=self.cat_visible)
        self.p2 = Post.objects.create(title="P2", category=self.cat_hidden)
        self.prod1 = Product.objects.create(name="Prod1", price=10, category=self.cat_visible)
        self.prod2 = Product.objects.create(name="Prod2", price=20, category=self.cat_hidden)
        self.tag1 = Tag.objects.create(name="t1")
        self.p1.tags.add(self.tag1)
        self.profile = Profile.objects.create(user=self.admin, bio="secret-bio")

    def tearDown(self):
        clear_runtime_settings(SCHEMA)

    def _exec(self, user, query):
        schema = build_schema(schema_name=SCHEMA, apps=["test_app", "auth"]).schema
        req = self.factory.post("/graphql/")
        req.user = user
        req.schema_name = SCHEMA
        res = schema.execute(query, context_value=req)
        return res.data, [e.message for e in (res.errors or [])]

    def test_forward_fk_requires_view_permission_and_respects_custom_resolver_and_tenant(self):
        # Missing view_category permission on forward FK `category`
        data, errors = self._exec(
            self.post_only_user,
            "{ postList { title category { name } } }",
        )
        self.assertTrue(errors)
        self.assertIn("view_category", errors[0])
        self.assertTrue(
            data["postList"] is None
            or all(row is None or row.get("category") is None for row in data["postList"])
        )

        prod_and_cat_user = User.objects.create_user("wp11_prod_cat", password="x")
        prod_and_cat_user.user_permissions.set(
            Permission.objects.filter(
                codename__in=["view_product", "view_category"],
                content_type__app_label="test_app",
            )
        )
        prod_and_cat_user = User.objects.get(pk=prod_and_cat_user.pk)

        # Custom list resolver on Category hides HiddenCat on nullable forward FK
        cat_meta = get_model_graphql_meta(Category)
        old_queries = dict(cat_meta.resolvers.queries or {})
        cat_meta.resolvers.queries = {
            **old_queries,
            "list": lambda qs, info, **kw: qs.filter(name="VisibleCat"),
        }
        try:
            data, errors = self._exec(
                prod_and_cat_user,
                '{ productList(orderBy: ["name"]) { name category { name } } }',
            )
            self.assertFalse(errors)
            self.assertEqual(
                data["productList"],
                [
                    {"name": "Prod1", "category": {"name": "VisibleCat"}},
                    {"name": "Prod2", "category": None},
                ],
            )
        finally:
            cat_meta.resolvers.queries = old_queries

        # Tenant denial on nullable forward FK returns None instead of leaking object
        with patch(
            "rail_django.generators.pipeline.tenant_applicator.TenantApplicator.ensure_tenant_access",
            side_effect=GraphQLError("Tenant access denied"),
        ):
            data, errors = self._exec(
                prod_and_cat_user,
                "{ productList { name category { name } } }",
            )
            self.assertFalse(errors)
            self.assertTrue(all(row["category"] is None for row in data["productList"]))

    def test_reverse_o2o_enforces_view_permission_and_operation_guard(self):
        # post_only_user lacks view_profile -> profile on User raises permission error
        user_only = User.objects.create_user("wp11_user_reader", password="x")
        user_only.user_permissions.set(
            Permission.objects.filter(codename="view_user", content_type__app_label="auth")
        )
        user_only = User.objects.get(pk=user_only.pk)

        data, errors = self._exec(
            user_only,
            f'{{ user(id: "{self.admin.pk}") {{ username profile {{ bio }} }} }}',
        )
        self.assertTrue(errors)
        self.assertIn("view_profile", errors[0])
        self.assertIsNone(data["user"]["profile"])

        # OperationGuard retrieve hides profile even for permitted reader
        prof_meta = get_model_graphql_meta(Profile)
        old_guards = dict(prof_meta._operation_guards)
        prof_meta._operation_guards["retrieve"] = GraphQLMeta.OperationGuard(
            condition=lambda **kw: False
        )
        try:
            user_with_prof = User.objects.create_user("wp11_prof_reader", password="x")
            user_with_prof.user_permissions.set(
                Permission.objects.filter(
                    codename__in=["view_user", "view_profile"],
                )
            )
            user_with_prof = User.objects.get(pk=user_with_prof.pk)
            data, errors = self._exec(
                user_with_prof,
                f'{{ user(id: "{self.admin.pk}") {{ profile {{ bio }} }} }}',
            )
            self.assertFalse(errors)
            self.assertIsNone(data["user"]["profile"])
        finally:
            prof_meta._operation_guards = old_guards

    def test_related_filters_json_enforces_field_readability_and_works_with_dataloader(self):
        with patch(
            "rail_django.generators.types.objects.check_paths_readable",
            side_effect=GraphQLError("Field not readable"),
        ):
            data, errors = self._exec(
                self.admin,
                '{ categoryList { posts(filters: "{\\"title\\": \\"P1\\"}") { title } } }',
            )
            self.assertTrue(errors)
            self.assertIn("Field not readable", errors[0])

        configure_schema_settings(
            SCHEMA,
            query_settings={"enable_dataloader": True},
        )
        data, errors = self._exec(
            self.admin,
            '{ categoryList(orderBy: ["name"]) { name posts(filters: "{\\"title\\": \\"P1\\"}") { title } } }',
        )
        self.assertFalse(errors)
        by_name = {c["name"]: c["posts"] for c in data["categoryList"]}
        self.assertEqual(by_name["VisibleCat"], [{"title": "P1"}])
        self.assertEqual(by_name["HiddenCat"], [])

    def test_row_permissions_fails_closed_on_exception(self):
        with patch(
            "rail_django.generators.types.objects._evaluate_row_permissions",
            side_effect=RuntimeError("boom"),
        ):
            data, errors = self._exec(
                self.admin,
                "{ categoryList { rowPermissions { canUpdate canDelete updateReason } } }",
            )
            self.assertFalse(errors)
            for row in data["categoryList"]:
                self.assertFalse(row["rowPermissions"]["canUpdate"])
                self.assertFalse(row["rowPermissions"]["canDelete"])

    def test_grouping_rejects_reverse_relations_and_scopes_fk_labels(self):
        # Reverse relation groupBy returns empty instead of crashing/grouping
        data, errors = self._exec(
            self.admin,
            '{ categoryGroup(groupBy: "posts") { key label count } }',
        )
        self.assertFalse(errors)
        self.assertEqual(data["categoryGroup"], [])

        # post_only_user lacks view_category -> grouping on `category` is blocked cleanly
        data, errors = self._exec(
            self.post_only_user,
            '{ postGroup(groupBy: "category") { key label count } }',
        )
        self.assertTrue(errors)
        self.assertIn("category", errors[0])

        # With view_category, custom `list` resolver hides HiddenCat's label in groupBy
        cat_meta = get_model_graphql_meta(Category)
        old_queries = dict(cat_meta.resolvers.queries or {})
        cat_meta.resolvers.queries = {
            **old_queries,
            "list": lambda qs, info, **kw: qs.filter(name="VisibleCat"),
        }
        try:
            data, errors = self._exec(
                self.post_and_cat_user,
                '{ postGroup(groupBy: "category") { key label count } }',
            )
            self.assertFalse(errors)
            labels = [b["label"] for b in data["postGroup"]]
            self.assertIn(str(self.cat_visible), labels)
            self.assertNotIn(str(self.cat_hidden), labels)
        finally:
            cat_meta.resolvers.queries = old_queries

    def test_ordering_blocks_random_deep_and_to_many_and_supports_custom_pk(self):
        with self.assertRaises(ValueError):
            normalize_ordering_specs(["?"], None, SCHEMA, model=Post)
        with self.assertRaises(ValueError):
            normalize_ordering_specs(["tags__name"], None, SCHEMA, model=Post)
        with self.assertRaises(ValueError):
            normalize_ordering_specs(["a__b__c__d"], None, SCHEMA, model=Post)

        with isolate_apps("tests"):
            class CodeModel(models.Model):
                code = models.CharField(max_length=20, primary_key=True)

                class Meta:
                    app_label = "tests"

            self.assertEqual(get_default_ordering(None, model=CodeModel), ["-code"])

        # Property ordering keeps None last for both asc and desc
        objs = [
            SimpleNamespace(score=None, name="none"),
            SimpleNamespace(score=10, name="ten"),
            SimpleNamespace(score=5, name="five"),
        ]
        asc = apply_property_ordering(list(objs), ["score"])
        self.assertEqual([o.name for o in asc], ["five", "ten", "none"])
        desc = apply_property_ordering(list(objs), ["-score"])
        self.assertEqual([o.name for o in desc], ["ten", "five", "none"])

    def test_saved_filter_skips_usage_write_when_tracking_disabled(self):
        sf = SavedFilter.objects.create(
            name="vis_posts",
            model_name="test_app.post",
            filter_json={"title": {"eq": "P1"}},
            created_by=self.admin,
            is_shared=True,
        )
        configure_schema_settings(
            SCHEMA,
            query_settings={"track_saved_filter_usage": False},
        )
        with CaptureQueriesContext(connection) as ctx:
            data, errors = self._exec(
                self.admin,
                '{ postList(savedFilter: "vis_posts") { title } }',
            )
        self.assertFalse(errors)
        self.assertEqual(data["postList"], [{"title": "P1"}])
        updates = [q for q in ctx if q["sql"].lstrip().upper().startswith("UPDATE")]
        self.assertEqual(updates, [])
        sf.refresh_from_db()
        self.assertEqual(sf.use_count, 0)
