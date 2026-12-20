"""Integration tests for WP-1.2: filter traversal scoping, field perms, ReDoS, _rel/_cond_agg."""

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.cache import cache
from django.test import RequestFactory, TestCase
from graphql import GraphQLError

from rail_django.config_proxy import clear_runtime_settings, configure_schema_settings
from rail_django.core.meta import GraphQLMeta, get_model_graphql_meta
from rail_django.generators.filters.applicator import NestedFilterApplicator
from rail_django.generators.filters.security import FilterSecurityError, validate_regex_pattern
from rail_django.security.field_permissions import (
    FieldAccessLevel,
    FieldPermissionRule,
    FieldVisibility,
    field_permission_manager,
    is_path_readable,
)
from rail_django.testing import build_schema
from test_app.models import Category, Comment, Post, Tag

User = get_user_model()
SCHEMA = "wp12_filter_sec"


class FilterSecurityAndCorrectnessTests(TestCase):
    def setUp(self):
        cache.clear()
        self.factory = RequestFactory()
        self.admin = User.objects.create_superuser("wp12_admin", password="x")

        self.cat_only_user = User.objects.create_user("wp12_cat_only", password="x")
        self.cat_only_user.user_permissions.set(
            Permission.objects.filter(
                codename="view_category", content_type__app_label="test_app"
            )
        )
        self.cat_only_user = User.objects.get(pk=self.cat_only_user.pk)

        self.reader = User.objects.create_user("wp12_reader", password="x")
        self.reader.user_permissions.set(
            Permission.objects.filter(
                codename__in=["view_category", "view_post", "view_tag", "view_comment"],
                content_type__app_label="test_app",
            )
        )
        self.reader = User.objects.get(pk=self.reader.pk)

        self.cat1 = Category.objects.create(name="Alpha", description="secret-alpha")
        self.cat2 = Category.objects.create(name="Beta", description="public-beta")
        self.p1 = Post.objects.create(title="VisiblePost", category=self.cat1)
        self.p2 = Post.objects.create(title="SecretPost", category=self.cat1)
        self.p3 = Post.objects.create(title="VisibleTwo", category=self.cat2)
        self.t1 = Tag.objects.create(name="tagA")
        self.t2 = Tag.objects.create(name="tagB")
        self.p1.tags.add(self.t1, self.t2)
        Comment.objects.create(post=self.p1, content="c1")
        Comment.objects.create(post=self.p2, content="c2")

    def tearDown(self):
        clear_runtime_settings(SCHEMA)

    def _exec(self, user, query):
        schema = build_schema(schema_name=SCHEMA, apps=["test_app", "auth"]).schema
        req = self.factory.post("/graphql/")
        req.user = user
        req.schema_name = SCHEMA
        res = schema.execute(query, context_value=req)
        return res.data, [e.message for e in (res.errors or [])]

    def test_is_path_readable_blocks_traversing_unauthorized_related_model(self):
        self.assertFalse(is_path_readable(self.cat_only_user, Category, "posts__title"))
        self.assertTrue(is_path_readable(self.reader, Category, "posts__title"))

        # Filtering Category via postsSome when lacking view_post must be denied
        data, errors = self._exec(
            self.cat_only_user,
            '{ categoryList(where: {postsSome: {title: {eq: "SecretPost"}}}) { name } }',
        )
        self.assertTrue(errors)
        self.assertIsNone(data["categoryList"])

    def test_filter_subqueries_respect_custom_list_resolver_and_tenant_scope(self):
        post_meta = get_model_graphql_meta(Post)
        old_queries = dict(post_meta.resolvers.queries or {})
        post_meta.resolvers.queries = {
            **old_queries,
            "list": lambda qs, info, **kw: qs.filter(title__startswith="Visible"),
        }
        try:
            # SecretPost is excluded by Post's custom list resolver, so postsSome/postsCount ignore it
            data, errors = self._exec(
                self.reader,
                '{ categoryList(where: {postsSome: {title: {eq: "SecretPost"}}}) { name } }',
            )
            self.assertFalse(errors)
            self.assertEqual(data["categoryList"], [])

            data, errors = self._exec(
                self.reader,
                '{ categoryList(where: {postsCount: {eq: 1}}, orderBy: ["name"]) { name } }',
            )
            self.assertFalse(errors)
            self.assertEqual(
                [row["name"] for row in data["categoryList"]], ["Alpha", "Beta"]
            )
        finally:
            post_meta.resolvers.queries = old_queries

    def test_to_many_rel_filter_does_not_duplicate_parent_rows(self):
        # p1 has 2 tags (t1, t2); filtering via tags_rel must return p1 once, not twice
        applicator = NestedFilterApplicator(SCHEMA)
        qs = applicator.apply_where_filter(
            Post.objects.all(),
            {"tags_rel": {"name": {"starts_with": "tag"}}},
            Post,
        )
        self.assertEqual(list(qs.values_list("title", flat=True)), ["VisiblePost"])
        self.assertEqual(qs.count(), 1)

    def test_multiple_cond_agg_filters_on_same_relation_do_not_collide(self):
        # Two _cond_agg clauses on the same relation (`posts`) with different filters must both hold
        data, errors = self._exec(
            self.admin,
            '{ categoryList(where: {AND: ['
            '{postsCondAgg: {field: "id", filter: "{\\"title\\": {\\"eq\\": \\"VisiblePost\\"}}", count: {eq: 1}}},'
            '{postsCondAgg: {field: "id", filter: "{\\"title\\": {\\"eq\\": \\"SecretPost\\"}}", count: {eq: 1}}}'
            ']}) { name } }',
        )
        self.assertFalse(errors)
        self.assertEqual(data["categoryList"], [{"name": "Alpha"}])

        # Contradictory pair must yield [] (not overwrite the first annotation)
        data, errors = self._exec(
            self.admin,
            '{ categoryList(where: {AND: ['
            '{postsCondAgg: {field: "id", filter: "{\\"title\\": {\\"eq\\": \\"VisiblePost\\"}}", count: {eq: 1}}},'
            '{postsCondAgg: {field: "id", filter: "{\\"title\\": {\\"eq\\": \\"Missing\\"}}", count: {eq: 1}}}'
            ']}) { name } }',
        )
        self.assertFalse(errors)
        self.assertEqual(data["categoryList"], [])

    def test_quick_filter_from_graphql_meta_filters_out_unreadable_fields(self):
        cat_meta = get_model_graphql_meta(Category)
        old_quick = list(cat_meta.filtering.quick or [])
        cat_meta.filtering.quick = ["name", "description"]
        rule = FieldPermissionRule(
            field_name="description",
            model_name="Category",
            access_level=FieldAccessLevel.NONE,
            visibility=FieldVisibility.HIDDEN,
        )
        field_permission_manager.register_field_rule(rule)
        try:
            # Searching for text in hidden `description` must not match Alpha for non-admin
            data, errors = self._exec(
                self.reader,
                '{ categoryList(quick: "secret-alpha") { name } }',
            )
            self.assertFalse(errors)
            self.assertEqual(data["categoryList"], [])

            # Searching readable `name` still works
            data, errors = self._exec(
                self.reader,
                '{ categoryList(quick: "Alpha") { name } }',
            )
            self.assertFalse(errors)
            self.assertEqual(data["categoryList"], [{"name": "Alpha"}])
        finally:
            cat_meta.filtering.quick = old_quick
            field_permission_manager._field_rules.pop("Category.description", None)
            field_permission_manager._rules_version += 1

    def test_excluded_or_disallowed_field_cannot_bypass_via_suffix_handlers(self):
        cat_meta = get_model_graphql_meta(Category)
        old_fields = dict(cat_meta.filtering.fields or {})
        cat_meta.filtering.fields = {"name": GraphQLMeta.FilterField(lookups=["eq"])}
        applicator = NestedFilterApplicator(SCHEMA)
        try:
            # `posts` is not in filtering.fields -> _rel/_some/_count must be rejected by applicator too
            for where in (
                {"posts_rel": {"title": {"eq": "VisiblePost"}}},
                {"posts_some": {"title": {"eq": "VisiblePost"}}},
                {"posts_count": {"eq": 1}},
            ):
                with self.assertRaises(GraphQLError, msg=f"Expected error for {where}"):
                    applicator.apply_where_filter(Category.objects.all(), where, Category)
        finally:
            cat_meta.filtering.fields = old_fields

    def test_structural_redos_validation_rejects_backtracking_patterns(self):
        for bad in (
            "(a+)+",
            "(a|aa)+",
            r"(\w+\s?)+",
            "(.*)+",
            r"(a+)\1",
            "([0-9]+)*",
        ):
            with self.assertRaises(FilterSecurityError, msg=f"Should reject ReDoS {bad}"):
                validate_regex_pattern(bad, check_redos=True)

        for ok in ("^INV-[0-9]{4}$", "^[a-zA-Z0-9_.-]+$", "^(alpha|beta)$", r"\d{2,4}"):
            self.assertEqual(validate_regex_pattern(ok, check_redos=True), ok)
