"""
Integration regression tests for WP-1.3:
- Method mutation permission + ABAC enforcement & @action_form role guards
- ModelPermissionStep skipping Django codename when GraphQLMeta guard exists
- UpdatedByStep in update pipeline, sanitize_input_data preserving "", and tenant-scoped LookupStep
- Nested mutation ownership / re-parenting / non-field / attname / require_permission / limits
- Bulk mutation size limits, nested limits, duplicate IDs in bulkDelete, ABAC, audit import, and @register_schema
"""

from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import models
from django.test import TestCase
from django.test.client import RequestFactory
from graphql import GraphQLError

from rail_django.core.decorators import action_form, register_schema
from rail_django.core.meta import GraphQLMeta as RailGraphQLMeta
from rail_django.core.meta.config import FieldRelationConfig, RelationOperationConfig
from rail_django.core.meta.graphql_meta import get_model_graphql_meta
from rail_django.core.settings import MutationGeneratorSettings
from rail_django.generators.introspector import ModelIntrospector
from rail_django.generators.mutations import MutationGenerator
from rail_django.generators.mutations.exceptions import BulkSizeError
from rail_django.generators.mutations.limits import (
    _get_nested_validation_limits,
    _validate_nested_limits,
)
from rail_django.generators.mutations.utils import wrap_with_audit
from rail_django.generators.nested import NestedOperationHandler
from rail_django.generators.pipeline.builder import PipelineBuilder
from rail_django.generators.pipeline.steps.lookup import InstanceLookupStep
from rail_django.generators.pipeline.steps.permissions import ModelPermissionStep
from rail_django.generators.pipeline.steps.updated_by import UpdatedByStep
from rail_django.generators.pipeline.utils import sanitize_input_data
from rail_django.generators.types import TypeGenerator
from test_app.models import Category, Comment, Post, Product, Tag

User = get_user_model()


def _make_info(user, schema_name="default"):
    request = RequestFactory().post("/graphql/")
    request.user = user
    request.schema_name = schema_name
    return SimpleNamespace(context=request, field_name="testMutation")


class MutationSecurityRegressionsTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="mut_user", password="pw")
        self.staff = User.objects.create_user(
            username="mut_staff", password="pw", is_staff=True
        )
        self.cat_a = Category.objects.create(name="Cat A", description="A")
        self.cat_b = Category.objects.create(name="Cat B", description="B")
        self.tag_attached = Tag.objects.create(name="Attached")
        self.tag_other = Tag.objects.create(name="Other")
        self.post_a = Post.objects.create(title="Post A", category=self.cat_a)
        self.post_a.tags.add(self.tag_attached)
        self.post_b = Post.objects.create(title="Post B", category=self.cat_b)
        self.comment_b = Comment.objects.create(post=self.post_b, content="Child B")
        self.prod_a = Product.objects.create(name="Prod A", price="10.00", category=self.cat_a)
        self.prod_b = Product.objects.create(name="Prod B", price="20.00", category=self.cat_b)

    def tearDown(self):
        for model in (Category, Post, Product, Tag, Comment):
            if "_graphql_meta_instance" in model.__dict__:
                delattr(model, "_graphql_meta_instance")

    def test_sanitize_input_preserves_double_quotes_and_update_pipeline_has_updated_by(self):
        data = {"name": 'hello "" world', "nested": {"json": '""empty""'}}
        cleaned = sanitize_input_data(data)
        self.assertEqual(cleaned["name"], 'hello "" world')
        self.assertEqual(cleaned["nested"]["json"], '""empty""')

        pipeline = PipelineBuilder().build_update_pipeline(Post)
        step_types = [type(step) for step in pipeline.steps]
        self.assertIn(UpdatedByStep, step_types)

    def test_action_form_roles_and_method_mutation_permission_guards(self):
        class DummyMethodModel:
            @action_form(roles=["staff_only"], match="any")
            def approve(self):
                return True

        from rail_django.core.mutation_permissions import get_mutation_access_config

        access_cfg = get_mutation_access_config(DummyMethodModel.approve)
        self.assertEqual(getattr(DummyMethodModel.approve, "_action_kind", None), "form")
        self.assertIn("staff_only", access_cfg.get("roles", []))
        self.assertEqual(access_cfg.get("match"), "any")

        # Test method mutation permission enforcement in both paths
        def _custom_action(instance):
            return True

        _custom_action._is_mutation = True
        Category._wp13_custom_action = _custom_action
        mg = MutationGenerator(TypeGenerator())
        old_require = mg.settings.require_model_permissions
        mg.settings.require_model_permissions = True
        try:
            mut_cls = mg.convert_method_to_mutation(Category, "_wp13_custom_action")
            res = mut_cls.mutate(None, _make_info(self.user), id=str(self.cat_a.pk))
            self.assertFalse(res.ok)
            self.assertTrue(res.errors)
        finally:
            if hasattr(Category, "_wp13_custom_action"):
                delattr(Category, "_wp13_custom_action")
            mg.settings.require_model_permissions = old_require

    def test_model_permission_step_skips_codename_when_operation_guard_defined(self):
        cat_meta = get_model_graphql_meta(Category)
        old_guards = dict(cat_meta._operation_guards)
        cat_meta._operation_guards["create"] = SimpleNamespace(name="create")
        try:
            ctx = SimpleNamespace(
                operation="create",
                model=Category,
                graphql_meta=cat_meta,
                user=self.user,
                errors=[],
                should_abort=False,
                get_permission_codename=lambda: "add_category",
            )
            step = ModelPermissionStep(require_model_permissions=True)
            result_ctx = step.execute(ctx)
            self.assertFalse(result_ctx.errors)
        finally:
            cat_meta._operation_guards = old_guards

    def test_lookup_step_locks_inside_tenant_scoped_queryset(self):
        ctx = SimpleNamespace(
            operation="update",
            model=Category,
            model_name="Category",
            instance_id=str(self.cat_a.pk),
            info=_make_info(self.user),
            extra={},
            errors=[],
            instance=None,
            should_abort=False,
        )
        ctx.add_error = lambda msg, field_name=None, code=None: ctx.errors.append(
            (msg, field_name, code)
        )
        step = InstanceLookupStep(
            tenant_applicator=SimpleNamespace(
                apply_tenant_scope=lambda qs, *a, **kw: Category.objects.filter(
                    pk=self.cat_b.pk
                )
            )
        )
        res = step.execute(ctx)
        self.assertIsNone(res.instance)
        self.assertTrue(res.errors)

    def test_nested_update_blocks_unattached_m2m_reverse_and_singular_fk_idor(self):
        handler = NestedOperationHandler()
        handler.mutation_settings.require_model_permissions = False

        # M2M unattached tag update blocked
        with self.assertRaises(PermissionDenied):
            handler.handle_update(
                self.post_a,
                "tags",
                {"id": self.tag_other.pk, "name": "Hacked"},
                _make_info(self.user),
                is_m2m=True,
                is_reverse=False,
            )

        # Reverse FK child belonging to another parent blocked
        with self.assertRaises(PermissionDenied):
            handler.handle_update(
                self.post_a,
                "comments",
                {"id": self.comment_b.pk, "content": "Hacked"},
                _make_info(self.user),
                is_m2m=False,
                is_reverse=True,
            )

        # Singular FK pointing to unrelated object blocked in handle_update and _handle_update_foreign_keys
        with self.assertRaises(PermissionDenied):
            handler.handle_update(
                self.post_a,
                "category",
                {"id": self.cat_b.pk, "name": "Hacked"},
                _make_info(self.user),
                is_m2m=False,
                is_reverse=False,
            )
        with self.assertRaises(PermissionDenied):
            handler.handle_nested_update(
                Post,
                {"category": {"update": {"id": self.cat_b.pk, "name": "Hacked"}}},
                self.post_a,
                info=_make_info(self.user),
            )

    def test_nested_connect_blocks_reparent_and_create_does_not_mutate_input(self):
        handler = NestedOperationHandler()
        handler.mutation_settings.require_model_permissions = False

        # prod_b belongs to cat_b: without the right to update it, cat_a cannot take it
        handler.mutation_settings.require_model_permissions = True
        with self.assertRaises(GraphQLError):
            handler.handle_connect(
                self.cat_a,
                "products",
                [self.prod_b.pk],
                _make_info(User.objects.create_user("connect_stranger")),
                is_m2m=False,
                is_reverse=True,
            )
        handler.mutation_settings.require_model_permissions = False

        # ...and the relation can refuse it for everybody
        locked = FieldRelationConfig(connect=RelationOperationConfig(allow_reparent=False))
        with self.assertRaises(PermissionDenied), patch.dict(
            get_model_graphql_meta(Category).relations_config, {"products": locked}
        ):
            handler.handle_connect(
                self.cat_a,
                "products",
                [self.prod_b.pk],
                _make_info(self.user),
                is_m2m=False,
                is_reverse=True,
            )

        # Creating reverse child with connect disabled on child's FK still works without mutating payload
        prod_meta = get_model_graphql_meta(Product)
        old_rel = dict(prod_meta.relations_config)
        prod_meta.relations_config["category"] = FieldRelationConfig(
            connect=RelationOperationConfig(enabled=False)
        )
        try:
            payload = {"name": "New Child Prod", "price": "15.00"}
            handler.handle_create(
                self.cat_a,
                "products",
                payload,
                _make_info(self.user),
                is_m2m=False,
                is_reverse=True,
            )
            self.assertNotIn("category", payload)
            created = Product.objects.get(name="New Child Prod")
            self.assertEqual(created.category_id, self.cat_a.pk)
        finally:
            prod_meta.relations_config = old_rel

    def test_nested_rejects_property_assignment_and_routes_attname_and_require_permission(self):
        class PropertyDummy:
            pass

        # Real model property test via Category monkeypatch attribute
        Category._temp_prop = property(lambda self: "x", lambda self, v: None)
        cat_meta = get_model_graphql_meta(Category)
        post_meta = get_model_graphql_meta(Post)
        old_post_rel = dict(post_meta.relations_config)
        post_meta.relations_config["category"] = FieldRelationConfig(
            connect=RelationOperationConfig(
                enabled=True, require_permission="test_app.can_link_category"
            )
        )
        try:
            handler = NestedOperationHandler()
            handler.mutation_settings.require_model_permissions = False

            with self.assertRaises(ValidationError):
                handler.handle_nested_create(
                    Category,
                    {"name": "Valid", "_temp_prop": "evil"},
                    info=_make_info(self.user),
                )

            # *_id attname must still go through relation connect & require_permission
            with self.assertRaises(PermissionDenied):
                handler.handle_nested_create(
                    Post,
                    {"title": "Via attname", "category_id": self.cat_a.pk},
                    info=_make_info(self.user),
                )
        finally:
            if hasattr(Category, "_temp_prop"):
                delattr(Category, "_temp_prop")
            post_meta.relations_config = old_post_rel

    def test_nested_limits_reads_handler_settings_and_bulk_enforces_limits_and_dedup(self):
        settings = MutationGeneratorSettings()
        settings.max_nested_depth = 2
        settings.max_nested_list_items = 1
        settings.max_nested_nodes = 3
        settings.bulk_batch_size = 1
        handler = NestedOperationHandler(mutation_settings=settings)
        info = _make_info(self.user)
        limits = _get_nested_validation_limits(info, handler)
        self.assertEqual(limits.max_depth, 2)
        self.assertEqual(limits.max_list_items, 1)
        self.assertEqual(limits.max_total_nodes, 3)

        errors = _validate_nested_limits({"items": [1, 2]}, limits)
        self.assertTrue(errors)

        mg = MutationGenerator(TypeGenerator(), settings=settings)
        mg.settings.require_model_permissions = False
        bulk_create_cls = mg.generate_bulk_create_mutation(Category)
        res = bulk_create_cls.mutate(
            None, info, inputs=[{"name": "One"}, {"name": "Two"}]
        )
        self.assertFalse(res.ok)
        self.assertTrue(any("exceeds" in e.message.lower() for e in res.errors))

        # BulkDelete enforces ABAC when enabled and deduplicates IDs when allowed
        bulk_del_cls = mg.generate_bulk_delete_mutation(Tag)
        mg.settings.bulk_batch_size = 10
        abac_denied = bulk_del_cls.mutate(
            None, info, ids=[str(self.tag_other.pk), str(self.tag_other.pk)]
        )
        self.assertFalse(abac_denied.ok)
        self.assertTrue(any("abac" in e.message.lower() for e in abac_denied.errors))

        superuser = User.objects.create_superuser(username="mut_su", password="pw")
        del_res = bulk_del_cls.mutate(
            None,
            _make_info(superuser),
            ids=[str(self.tag_other.pk), str(self.tag_other.pk)],
        )
        self.assertTrue(del_res.ok, del_res.errors)
        self.assertFalse(Tag.objects.filter(pk=self.tag_other.pk).exists())

    def test_wrap_with_audit_imports_and_register_schema_forwards_fields(self):
        called = []

        def _op(info, instance):
            called.append(instance.pk)
            return instance

        with patch("rail_django.security.audit_logging.audit_data_modification") as mock_audit:
            wrapped = wrap_with_audit(Category, "create", _op)
            wrapped(_make_info(self.user), self.cat_a)
            self.assertEqual(called, [self.cat_a.pk])
            self.assertTrue(mock_audit.called)

        with patch("rail_django.core.registry.schema_registry.register_schema") as mock_reg:
            @register_schema(
                name="wp13_test_schema",
                description="desc",
                version="2.1.0",
                auto_discovery=False,
            )
            class DummySchema:
                pass

            self.assertTrue(mock_reg.called)
            _, kwargs = mock_reg.call_args
            self.assertEqual(kwargs["version"], "2.1.0")
            self.assertFalse(kwargs["auto_discover"])
            self.assertIs(kwargs["schema_class"], DummySchema)
