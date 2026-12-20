"""Integration tests for unified tenant/visibility scoping and prefetch preservation."""

from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.cache import cache
from django.db import connection
from django.test import RequestFactory, TestCase
from django.test.utils import CaptureQueriesContext
from graphql import GraphQLError

from rail_django.config_proxy import clear_runtime_settings, configure_schema_settings
from rail_django.core.meta import get_model_graphql_meta
from rail_django.extensions.optimization.optimizer import get_optimizer
from rail_django.generators.related_access import (
    SCOPED_HINT,
    TENANT_SCOPED_HINT,
    get_visible_queryset,
    load_related,
    related_scope,
    ensure_list_access,
    scoped_prefetch_queryset,
)
from rail_django.testing import build_schema
from test_app.models import Category, Post

User = get_user_model()
SCHEMA = "unified_scoping_prefetch"


class UnifiedScopingAndPrefetchTests(TestCase):
    def setUp(self):
        cache.clear()
        self.factory = RequestFactory()
        self.user = User.objects.create_user("reader", password="x")
        view_perms = Permission.objects.filter(
            codename__in=["view_category", "view_post"],
            content_type__app_label="test_app",
        )
        self.user.user_permissions.set(view_perms)
        self.user = User.objects.get(pk=self.user.pk)

        self.restricted_user = User.objects.create_user("no_post_reader", password="x")
        self.restricted_user.user_permissions.set(
            Permission.objects.filter(
                codename="view_category",
                content_type__app_label="test_app",
            )
        )
        self.restricted_user = User.objects.get(pk=self.restricted_user.pk)

        self.cat1 = Category.objects.create(name="Cat1")
        self.cat2 = Category.objects.create(name="Cat2")
        Post.objects.create(title="visible_1", category=self.cat1)
        Post.objects.create(title="secret_1", category=self.cat1)
        Post.objects.create(title="visible_2", category=self.cat2)
        Post.objects.create(title="secret_2", category=self.cat2)

    def _make_info(self, user):
        req = self.factory.post("/graphql/")
        req.user = user
        req.schema_name = SCHEMA
        return SimpleNamespace(context=req)

    def test_scoped_prefetch_preserves_cache_and_prevents_n_plus_one(self):
        post_meta = get_model_graphql_meta(Post)
        old_queries = dict(post_meta.resolvers.queries or {})
        post_meta.resolvers.queries = {
            **old_queries,
            "list": lambda qs, info, **kw: qs.filter(title__startswith="visible_"),
        }
        try:
            info = self._make_info(self.user)
            configure_schema_settings(
                SCHEMA,
                multitenancy_settings={"enabled": True, "require_tenant": False},
            )
            try:
                with patch(
                    "rail_django.generators.related_access._model_needs_tenant_scope",
                    return_value=True,
                ), patch(
                    "rail_django.extensions.multitenancy.applicator.apply_tenant_queryset",
                    side_effect=lambda qs, *a, **kw: qs.exclude(title="secret_1"),
                ):
                    prefetch_qs = scoped_prefetch_queryset(
                        info, Post, schema_name=SCHEMA
                    )
                    self.assertIsNotNone(prefetch_qs)
                    self.assertTrue(prefetch_qs._hints.get(SCOPED_HINT))
                    self.assertTrue(prefetch_qs._hints.get(TENANT_SCOPED_HINT))

                    from django.db.models import Prefetch

                    cats = list(
                        Category.objects.prefetch_related(
                            Prefetch("posts", queryset=prefetch_qs)
                        ).order_by("id")
                    )

                    scope_fn = related_scope(
                        lambda qs, i, m, operation="read": qs.filter(
                            title__startswith="visible_"
                        ),
                        SCHEMA,
                        SimpleNamespace(query_settings=None),
                    )
                    # Decided once per request, whatever the number of parents.
                    ensure_list_access(info, Post, SCHEMA)
                    with CaptureQueriesContext(connection) as ctx:
                        resolved_titles = []
                        for cat in cats:
                            prefetched = cat._prefetched_objects_cache["posts"]
                            scoped = scope_fn(prefetched, info, Post, operation="read")
                            rows = list(load_related(scoped, Post, SCHEMA))
                            resolved_titles.append([r.title for r in rows])

                    # Zero SQL queries should execute when reading prefetched caches.
                    self.assertEqual(len(ctx), 0)
                    self.assertEqual(resolved_titles, [["visible_1"], ["visible_2"]])
            finally:
                clear_runtime_settings(SCHEMA)
        finally:
            post_meta.resolvers.queries = old_queries

    def test_get_visible_queryset_applies_tenant_and_custom_list_resolver(self):
        post_meta = get_model_graphql_meta(Post)
        old_queries = dict(post_meta.resolvers.queries or {})
        post_meta.resolvers.queries = {
            **old_queries,
            "list": lambda qs, info, **kw: qs.filter(title__endswith="_1"),
        }
        try:
            info = self._make_info(self.user)
            with patch(
                "rail_django.extensions.multitenancy.apply_tenant_queryset",
                side_effect=lambda qs, *a, **kw: qs.filter(title__startswith="visible_"),
            ):
                qs = get_visible_queryset(
                    info, Post, schema_name=SCHEMA, enforce_access=True
                )
                self.assertEqual(list(qs.values_list("title", flat=True)), ["visible_1"])
        finally:
            post_meta.resolvers.queries = old_queries

    def test_related_scope_denies_whatever_was_prefetched(self):
        info = self._make_info(self.restricted_user)
        scope_fn = related_scope(
            lambda qs, i, m, operation="read": qs,
            SCHEMA,
            SimpleNamespace(query_settings=None),
        )
        with self.assertRaises(GraphQLError):
            scope_fn(Post.objects.all(), info, Post, operation="read")

    def test_optimizer_passes_schema_name_and_runs_graphql_in_bounded_queries(self):
        opt = get_optimizer(SCHEMA)
        self.assertEqual(opt.schema_name, SCHEMA)

        schema = build_schema(schema_name=SCHEMA, apps=["test_app", "auth"]).schema
        info_req = self.factory.post("/graphql/")
        info_req.user = self.user
        info_req.schema_name = SCHEMA

        post_meta = get_model_graphql_meta(Post)
        old_queries = dict(post_meta.resolvers.queries or {})
        post_meta.resolvers.queries = {
            **old_queries,
            "list": lambda qs, info, **kw: qs.filter(title__startswith="visible_"),
        }
        try:
            # Warm user permission cache before measuring GraphQL query count.
            self.user.get_all_permissions()
            with CaptureQueriesContext(connection) as ctx_small:
                res_small = schema.execute(
                    "{ categoryList { id name posts { id title } } }",
                    context_value=info_req,
                )
            self.assertIsNone(res_small.errors)

            # Add 6 more categories & posts; query count must stay constant (no N+1).
            for idx in range(3, 9):
                c = Category.objects.create(name=f"Cat{idx}")
                Post.objects.create(title=f"visible_{idx}", category=c)
                Post.objects.create(title=f"secret_{idx}", category=c)

            info_req2 = self.factory.post("/graphql/")
            info_req2.user = self.user
            info_req2.schema_name = SCHEMA
            with CaptureQueriesContext(connection) as ctx_large:
                res_large = schema.execute(
                    "{ categoryList { id name posts { id title } } }",
                    context_value=info_req2,
                )
            self.assertIsNone(res_large.errors)
            self.assertEqual(len(ctx_small), len(ctx_large))
            self.assertLessEqual(len(ctx_large), 2)
            all_titles = [
                p["title"]
                for c in res_small.data["categoryList"]
                for p in c["posts"]
            ]
            self.assertEqual(sorted(all_titles), ["visible_1", "visible_2"])
        finally:
            post_meta.resolvers.queries = old_queries
