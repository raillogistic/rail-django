"""
Regression tests for WP-1.4: FieldPermissions, Multitenancy, ABAC & RBAC hardening.
"""

from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import ImproperlyConfigured
from django.test import TestCase
from django.test.client import RequestFactory
from graphql import GraphQLError, OperationType

from rail_django.core.middleware.auth import (
    AuthenticationMiddleware,
    FieldPermissionMiddleware,
)
from rail_django.extensions.multitenancy.applicator import (
    apply_tenant_queryset,
    apply_tenant_to_input,
    filter_result_for_tenant,
)
from rail_django.extensions.multitenancy.middleware import TenantContextMiddleware
from rail_django.security.abac import abac_engine, abac_manager
from rail_django.security.abac.types import ConditionOperator, MatchCondition
from rail_django.security.field_permissions import (
    FieldAccessLevel,
    FieldContext,
    FieldPermissionRule,
    FieldVisibility,
    field_permission_manager,
)
from rail_django.security.field_permissions.defaults import setup_default_rules
from rail_django.security.field_permissions.manager import FieldPermissionManager
from rail_django.security.policies import AccessPolicy, PolicyEffect, policy_manager
from rail_django.security.rbac import PermissionContext, role_manager
from rail_django.testing import override_rail_settings
from test_app.models import Category, Comment, Post, Product
from tests.models import TenantOrganization, TenantProject

User = get_user_model()


class FieldPermABACRBACTenantSecurityTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="wp14_user", email="secret@example.com", password="pw"
        )
        self.other = User.objects.create_user(
            username="wp14_other", email="other@example.com", password="pw"
        )
        self.org1 = TenantOrganization.objects.create(name="Org 1")
        self.org2 = TenantOrganization.objects.create(name="Org 2")
        self.proj1 = TenantProject.objects.create(name="P1", organization=self.org1)
        self.proj2 = TenantProject.objects.create(name="P2", organization=self.org2)
        self.cat = Category.objects.create(name="Cat1", description="Desc")
        self.post = Post.objects.create(title="Post1", category=self.cat)
        self.prod = Product.objects.create(name="Prod1", price="10.00", category=self.cat)

    def tearDown(self):
        for model in (Comment, Post, Category, Product, TenantProject, TenantOrganization):
            if "_graphql_meta_instance" in model.__dict__:
                delattr(model, "_graphql_meta_instance")

    def test_auth_middleware_authenticates_when_user_is_anonymous(self):
        req = RequestFactory().post("/graphql/")
        req.user = AnonymousUser()
        info = SimpleNamespace(context=req)
        mw = AuthenticationMiddleware()
        with patch.object(mw.auth_manager, "authenticate_user", return_value=self.user) as mock_auth:
            with patch(
                "rail_django.core.middleware.auth.get_anomaly_detector",
                return_value=SimpleNamespace(is_ip_blocked=lambda ip: False),
            ):
                mw.resolve(lambda r, i: "ok", None, info)
        self.assertTrue(mock_auth.called)
        self.assertEqual(req.user, self.user)

    def test_field_permission_middleware_strip_writes_back_nested_and_tracks_subop(self):
        seen_ops = []

        def fake_access(ctx):
            seen_ops.append((ctx.model_class.__name__, ctx.field_name, ctx.operation_type))
            if ctx.field_name in ("cost_price", "description"):
                return FieldAccessLevel.READ
            return FieldAccessLevel.WRITE

        with override_rail_settings(
            global_settings={"security_settings": {"field_permission_input_mode": "strip"}}
        ):
            mw = FieldPermissionMiddleware()
        req = RequestFactory().post("/graphql/")
        req.user = self.user
        info = SimpleNamespace(
            context=req,
            field_name="createProduct",
            operation=SimpleNamespace(operation=OperationType.MUTATION),
            return_type=SimpleNamespace(graphene_type=SimpleNamespace(model_class=Product)),
        )
        kwargs = {
            "input": {
                "name": "Ok",
                "cost_price": "99",
                "category": {
                    "update": {"id": self.cat.pk, "name": "NewCat", "description": "no"}
                },
            }
        }
        with patch.object(field_permission_manager, "get_field_access_level", side_effect=fake_access):
            updated = mw._enforce_input_permissions(self.user, info, kwargs)

        self.assertNotIn("cost_price", updated["input"])
        self.assertNotIn("description", updated["input"]["category"]["update"])
        self.assertEqual(updated["input"]["category"]["update"]["name"], "NewCat")
        self.assertIn(("Product", "cost_price", "create"), seen_ops)
        self.assertIn(("Category", "description", "update"), seen_ops)

    def test_field_permission_middleware_bulk_strip_and_masked_relation_denial(self):
        # Data-wrapped strip writes back
        with override_rail_settings(
            global_settings={"security_settings": {"field_permission_input_mode": "strip"}}
        ):
            mw = FieldPermissionMiddleware()
        req = RequestFactory().post("/graphql/")
        req.user = self.user
        info = SimpleNamespace(
            context=req,
            field_name="bulkUpdateProduct",
            operation=SimpleNamespace(operation=OperationType.MUTATION),
            return_type=SimpleNamespace(graphene_type=SimpleNamespace(model_class=Product)),
        )
        kwargs = {
            "inputs": [
                {"id": self.prod.pk, "data": {"name": "N", "cost_price": "50"}}
            ]
        }
        with patch.object(
            field_permission_manager,
            "get_field_access_level",
            side_effect=lambda ctx: FieldAccessLevel.READ
            if ctx.field_name == "cost_price"
            else FieldAccessLevel.WRITE,
        ):
            res = mw._enforce_input_permissions(self.user, info, kwargs)
        self.assertNotIn("cost_price", res["inputs"][0]["data"])
        self.assertEqual(res["inputs"][0]["data"]["name"], "N")

        # Masked non-null relation raises GraphQLError; masked nullable relation -> None
        with self.assertRaises(GraphQLError):
            mw._coerce_masked_output_value(Post, "category", self.cat, "***")
        self.assertIsNone(
            mw._coerce_masked_output_value(Product, "category", self.cat, "***")
        )

        # Tenant-scoped _resolve_instance excludes other-tenant objects
        mt_settings = {
            "multitenancy_settings": {
                "enabled": True,
                "isolation_mode": "row",
                "default_tenant_field": "organization",
                "tenant_header": "X-Tenant-ID",
                "tenant_authorizer": lambda r, t, **kw: True,
                "require_tenant": True,
            }
        }
        with override_rail_settings(global_settings=mt_settings):
            req_t = RequestFactory().post("/graphql/", HTTP_X_TENANT_ID=str(self.org1.id))
            req_t.user = self.user
            t_info = SimpleNamespace(context=req_t)
            self.assertEqual(
                mw._resolve_instance(TenantProject, self.proj1.pk, info=t_info),
                self.proj1,
            )
            self.assertIsNone(
                mw._resolve_instance(TenantProject, self.proj2.pk, info=t_info)
            )

    def test_defaults_and_manager_context_cache_and_apply_field_filtering(self):
        mgr = FieldPermissionManager()
        setup_default_rules(mgr)
        non_owner_ctx = FieldContext(
            user=self.other,
            instance=self.user,
            field_name="email",
            operation_type="read",
            model_class=User,
        )
        owner_ctx = FieldContext(
            user=self.user,
            instance=self.user,
            field_name="email",
            operation_type="read",
            model_class=User,
        )
        self.assertEqual(
            mgr.get_field_visibility(non_owner_ctx)[0], FieldVisibility.MASKED
        )
        self.assertEqual(
            mgr.get_field_visibility(owner_ctx)[0], FieldVisibility.VISIBLE
        )

        # Cache key separates read vs write operation_type and passes request_context
        read_ctx = FieldContext(
            user=self.user,
            field_name="description",
            operation_type="read",
            model_class=Category,
            request_context={"k": "v"},
        )
        write_ctx = FieldContext(
            user=self.user,
            field_name="description",
            operation_type="update",
            model_class=Category,
            request_context={"k": "v"},
        )
        with patch.object(
            mgr,
            "_resolve_field_visibility",
            side_effect=lambda c: (
                (FieldVisibility.HIDDEN, None)
                if c.operation_type == "read"
                else (FieldVisibility.VISIBLE, None)
            ),
        ):
            self.assertEqual(mgr.get_field_visibility(read_ctx)[0], FieldVisibility.HIDDEN)
            self.assertEqual(mgr.get_field_visibility(write_ctx)[0], FieldVisibility.VISIBLE)

        seen_additional = []
        with patch(
            "rail_django.security.rbac.role_manager.has_permission",
            side_effect=lambda u, p, ctx: seen_additional.append(ctx.additional_context)
            or True,
        ):
            mgr._safe_has_contextual_permission(read_ctx, "test_app.view_category")
        self.assertEqual(seen_additional, [{"k": "v"}])

        # apply_field_filtering defers HIDDEN concrete scalar fields
        mgr.register_field_rule(
            FieldPermissionRule(
                field_name="description",
                model_name="Category",
                access_level=FieldAccessLevel.NONE,
                visibility=FieldVisibility.HIDDEN,
            )
        )
        qs = mgr.apply_field_filtering(Category.objects.all(), self.user)
        deferred, _ = qs.query.deferred_loading
        self.assertIn("description", deferred)

    def test_multitenancy_non_row_fails_closed_attname_indirect_and_heterogeneous_list(self):
        with override_rail_settings(
            global_settings={"multitenancy_settings": {"enabled": True, "isolation_mode": "schema"}}
        ):
            req = RequestFactory().post("/graphql/")
            info = SimpleNamespace(context=req, path=SimpleNamespace(prev=None))
            with self.assertRaises(ImproperlyConfigured):
                apply_tenant_queryset(TenantProject.objects.all(), info, TenantProject)
            with self.assertRaises(ImproperlyConfigured):
                TenantContextMiddleware().resolve(lambda r, i: [], None, info)

        mt_cfg = {
            "enabled": True,
            "isolation_mode": "row",
            "default_tenant_field": "organization",
            "tenant_header": "X-Tenant-ID",
            "tenant_authorizer": lambda r, t, **kw: True,
            "require_tenant": True,
            "reject_mismatched_tenant_input": True,
        }
        with override_rail_settings(global_settings={"multitenancy_settings": mt_cfg}):
            req = RequestFactory().post("/graphql/", HTTP_X_TENANT_ID=str(self.org1.id))
            req.user = self.user
            info = SimpleNamespace(context=req)

            # *_id mismatch rejected on create; popped on update
            with self.assertRaises(GraphQLError):
                apply_tenant_to_input(
                    {"name": "X", "organization_id": self.org2.id},
                    info,
                    TenantProject,
                    operation="create",
                )
            upd = apply_tenant_to_input(
                {"name": "X", "organization_id": self.org1.id},
                info,
                TenantProject,
                operation="update",
            )
            self.assertNotIn("organization_id", upd)

            # Indirect tenant path via Comment.GraphQLMeta.tenant_field = "post__category"
            class FakeMeta:
                tenant_field = "post__category"

            Comment.GraphQLMeta = FakeMeta
            if "_graphql_meta_instance" in Comment.__dict__:
                delattr(Comment, "_graphql_meta_instance")
            try:
                other_cat = Category.objects.create(name="Cat2")
                other_post = Post.objects.create(title="P2", category=other_cat)
                cat_req = RequestFactory().post(
                    "/graphql/", HTTP_X_TENANT_ID=str(self.cat.pk)
                )
                cat_req.user = self.user
                cat_info = SimpleNamespace(context=cat_req)
                with self.assertRaises(GraphQLError):
                    apply_tenant_to_input(
                        {"content": "c", "post_id": other_post.pk},
                        cat_info,
                        Comment,
                        operation="create",
                    )
            finally:
                delattr(Comment, "GraphQLMeta")

            # Heterogeneous list uses per-item class config (Category has no tenant field)
            mixed = filter_result_for_tenant([self.cat, self.proj1, self.proj2], info)
            self.assertEqual(mixed, [self.cat, self.proj1])

    def test_abac_model_binding_negate_fail_closed_and_rbac_cache_and_zero_query_owner(self):
        # ABAC policy registered for Category must not match Post
        old_policies = list(abac_engine._policies)
        try:
            abac_manager.register_graphql_meta_policies(
                "test_app.Category",
                [{"name": "allow_cat", "effect": "allow", "subject_conditions": {"authenticated": True}}],
            )
            post_decision = abac_manager.check_access(
                user=self.user, model_class=Post, operation="read"
            )
            self.assertFalse(post_decision.allowed)
            self.assertEqual(post_decision.reason, "no_matching_policy")
            cat_decision = abac_manager.check_access(
                user=self.user, model_class=Category, operation="read"
            )
            self.assertTrue(cat_decision and cat_decision.allowed)
        finally:
            abac_engine._policies = old_policies

        # Exception inside negated ABAC condition fails closed -> False
        def boom(_a, _b):
            raise RuntimeError("boom")

        bad_cond = MatchCondition(
            operator=ConditionOperator.EQ, value="x", custom_func=boom, negate=True
        )
        self.assertFalse(abac_engine._evaluate_condition(bad_cond, "x", "x"))

        # RBAC cache key includes org/dept/proj/tenant and bypasses when policies exist
        ctx1 = PermissionContext(user=self.user, organization_id=1)
        ctx2 = PermissionContext(
            user=self.user,
            organization_id=2,
            additional_context={"tenant_id": "t2"},
        )
        old_policies_map = dict(policy_manager._policies)
        policy_manager._policies.clear()
        try:
            with override_rail_settings(
                global_settings={
                    "security_settings": {
                        "enable_abac": False,
                        "enable_permission_cache": True,
                    }
                }
            ):
                k1 = role_manager._build_permission_cache_key(self.user.pk, "p", ctx1)
                k2 = role_manager._build_permission_cache_key(self.user.pk, "p", ctx2)
                self.assertIsNotNone(k1)
                self.assertNotEqual(k1, k2)

                policy_manager.register_policy(
                    AccessPolicy(name="p1", effect=PolicyEffect.ALLOW)
                )
                self.assertIsNone(
                    role_manager._build_permission_cache_key(self.user.pk, "p", ctx1)
                )
        finally:
            policy_manager._policies = old_policies_map

        # _is_object_owner / _is_object_assigned avoid FK queries using *_id
        dummy = SimpleNamespace(owner_id=self.user.pk, assigned_to_id=self.user.pk)
        with self.assertNumQueries(0):
            self.assertTrue(
                role_manager._is_object_owner(
                    PermissionContext(user=self.user, object_instance=dummy)
                )
            )
            self.assertTrue(
                role_manager._is_object_assigned(
                    PermissionContext(user=self.user, object_instance=dummy)
                )
            )
