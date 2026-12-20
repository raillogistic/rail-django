"""Security and caching regression tests for metadata and form extensions."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.test import TestCase, override_settings
from graphql import GraphQLError

from rail_django.extensions.form.extractors.base import FormConfigExtractor
from rail_django.extensions.form.schema.queries import FormQuery
from rail_django.extensions.form.utils.cache import _make_cache_key
from rail_django.extensions.metadata.extractor import ModelSchemaExtractor
from rail_django.extensions.metadata.queries import ModelSchemaQuery
from rail_django.extensions.metadata.utils import (
    DYNAMIC_SCHEMA_KEYS,
    get_cached_schema,
    get_model_version,
    invalidate_metadata_cache,
    set_cached_schema,
)
from rail_django.security.field_permissions import (
    FieldAccessLevel,
    FieldPermissionRule,
    FieldVisibility,
)
from rail_django.security.field_permissions.manager import field_permission_manager


User = get_user_model()


class MetadataCacheAndFormSecurityTests(TestCase):
    """Covers WP-2.2 metadata cache isolation and form/detail access guards."""

    def setUp(self) -> None:
        cache.clear()
        self.admin_user = User.objects.create_user(
            username="meta_admin", password="pw", is_superuser=True, is_staff=True
        )
        self.restricted_user = User.objects.create_user(
            username="meta_viewer", password="pw"
        )
        self.hidden_user = User.objects.create_user(
            username="meta_no_perm", password="pw"
        )
        view_perm = Permission.objects.get(
            content_type__app_label="auth",
            content_type__model="user",
            codename="view_user",
        )
        self.restricted_user.user_permissions.add(view_perm)

    def tearDown(self) -> None:
        cache.clear()

    @override_settings(DEBUG=False)
    def test_metadata_cache_isolates_user_sections_schema_and_tenant(self) -> None:
        self.assertTrue(
            {"fields", "relationships", "filters", "relation_filters", "permissions", "mutations", "templates"}.issubset(
                set(DYNAMIC_SCHEMA_KEYS)
            )
        )
        extractor = ModelSchemaExtractor(schema_name="default")
        viewer_role, _ = Group.objects.get_or_create(name="meta_restricted_email")
        self.restricted_user.groups.add(viewer_role)
        rule = FieldPermissionRule(
            field_name="email",
            model_name="auth.user",
            roles=["meta_restricted_email"],
            access_level=FieldAccessLevel.NONE,
            visibility=FieldVisibility.HIDDEN,
        )
        sig = field_permission_manager._rule_signature(rule)
        field_permission_manager.register_field_rule(rule)
        try:
            admin_schema = extractor.extract("auth", "User", user=self.admin_user)
            viewer_schema = extractor.extract("auth", "User", user=self.restricted_user)

            admin_fields = {f["field_name"] for f in admin_schema["fields"]}
            viewer_fields = {f["field_name"] for f in viewer_schema["fields"]}
            self.assertIn("email", admin_fields)
            self.assertNotIn("email", viewer_fields)
            self.assertTrue(admin_schema["permissions"]["can_create"])
            self.assertFalse(viewer_schema["permissions"]["can_create"])
        finally:
            field_permission_manager._field_rules.get("auth.user.email", [])[:] = [
                r
                for r in field_permission_manager._field_rules.get("auth.user.email", [])
                if r is not rule
            ]
            field_permission_manager._rule_signatures.discard(sig)
            field_permission_manager._rules_version += 1

        # Tenant and schema scoping
        set_cached_schema(
            "auth",
            "User",
            {"app": "auth", "model": "User", "fields": [{"field_name": "a"}], "permissions": {"can_list": True}},
            user_id=str(self.admin_user.pk),
            schema_name="schema_a",
            tenant_id="tenant_1",
        )
        self.assertIsNotNone(
            get_cached_schema(
                "auth",
                "User",
                user_id=str(self.admin_user.pk),
                schema_name="schema_a",
                tenant_id="tenant_1",
            )
        )
        self.assertIsNone(
            get_cached_schema(
                "auth",
                "User",
                user_id=str(self.admin_user.pk),
                schema_name="schema_b",
                tenant_id="tenant_1",
            )
        )
        self.assertIsNone(
            get_cached_schema(
                "auth",
                "User",
                user_id=str(self.admin_user.pk),
                schema_name="schema_a",
                tenant_id="tenant_2",
            )
        )

        # Monotonic rapid invalidation and global invalidation
        v1 = get_model_version("auth", "User")
        invalidate_metadata_cache("auth", "User")
        v2 = get_model_version("auth", "User")
        invalidate_metadata_cache("auth", "User")
        v3 = get_model_version("auth", "User")
        self.assertNotEqual(v1, v2)
        self.assertNotEqual(v2, v3)

        invalidate_metadata_cache()
        v4 = get_model_version("auth", "User")
        self.assertNotEqual(v3, v4)

    def test_field_extractor_passes_instance_and_checks_anonymous(self) -> None:
        extractor = ModelSchemaExtractor(schema_name="default")
        with patch(
            "rail_django.extensions.metadata.field_extractor.field_permission_manager.check_field_permission"
        ) as check_mock:
            check_mock.return_value = SimpleNamespace(
                visibility=FieldVisibility.VISIBLE,
                can_write=False,
            )
            extractor._extract_field(
                User,
                User._meta.get_field("username"),
                user=None,
                instance=self.restricted_user,
            )
            self.assertEqual(check_mock.call_count, 1)
            self.assertIs(check_mock.call_args.kwargs["instance"], self.restricted_user)

    def test_metadata_queries_hide_contract_on_denied_and_unknown_app(self) -> None:
        query = ModelSchemaQuery()
        info = SimpleNamespace(
            context=SimpleNamespace(user=self.hidden_user, schema_name="default")
        )
        denied = query.resolve_modelDetailContract(
            info, input={"app": "auth", "model": "User"}
        )
        self.assertFalse(denied["ok"])
        self.assertIsNone(denied["contract"])

        with patch.object(query, "_resolve_model_class", return_value=User):
            with patch(
                "rail_django.extensions.metadata.queries.DetailContractExtractor.extract",
                return_value={"permissions": {"model_readable": False}, "fields": ["secret"]},
            ):
                denied_readable = query.resolve_modelDetailContract(
                    info, input={"app": "auth", "model": "User"}
                )
        self.assertFalse(denied_readable["ok"])
        self.assertIsNone(denied_readable["contract"])

        with self.assertRaises(GraphQLError):
            query.resolve_appSchemas(info, app="no_such_app_xyz")

    def test_form_queries_enforce_discovery_and_cache_key_scope(self) -> None:
        form_query = FormQuery()
        denied_info = SimpleNamespace(
            context=SimpleNamespace(user=self.hidden_user, schema_name="default")
        )
        with self.assertRaises(GraphQLError):
            form_query.resolve_form_config(denied_info, app="auth", model="User")
        with self.assertRaises(GraphQLError):
            form_query.resolve_form_data(
                denied_info, app="auth", model="User", object_id=str(self.admin_user.pk)
            )
        with self.assertRaises(GraphQLError):
            form_query.resolve_model_form_contract(
                denied_info, app_label="auth", model_name="User"
            )
        with self.assertRaises(GraphQLError):
            form_query.resolve_model_form_submit_contract(
                denied_info, app_label="auth", model_name="User"
            )

        self.assertEqual(
            form_query.resolve_form_configs(
                denied_info, models=[{"app": "auth", "model": "User"}]
            ),
            [],
        )
        type_defs = form_query.resolve_form_type_definitions(
            denied_info, models=[{"app": "auth", "model": "User"}]
        )
        self.assertEqual(type_defs["models"], [])

        key1 = _make_cache_key(
            "auth", "User", user_id="1", schema_name="s1", tenant_id="t1"
        )
        key2 = _make_cache_key(
            "auth", "User", user_id="1", schema_name="s2", tenant_id="t1"
        )
        key3 = _make_cache_key(
            "auth", "User", user_id="1", schema_name="s1", tenant_id="t2"
        )
        self.assertNotEqual(key1, key2)
        self.assertNotEqual(key1, key3)

    def test_form_permission_guard_fails_closed_on_exception(self) -> None:
        extractor = FormConfigExtractor(schema_name="default")
        broken_meta = SimpleNamespace(
            _operation_guards={},
            describe_operation_guard=MagicMock(side_effect=RuntimeError("boom")),
        )
        perms = extractor._extract_permissions(
            User,
            self.admin_user,
            fields=[],
            relations=[],
            graphql_meta=broken_meta,
            mode="CREATE",
        )
        self.assertFalse(perms["can_create"])
        self.assertFalse(perms["can_update"])

    def test_form_to_one_relation_keeps_hidden_id(self) -> None:
        perm_instance = Permission.objects.select_related("content_type").first()
        self.assertIsNotNone(perm_instance)
        extractor = FormConfigExtractor(schema_name="default")
        with patch.object(
            extractor,
            "_visible_related",
            return_value=ContentType.objects.none(),
        ):
            payload = extractor._serialize_related_instance(
                perm_instance,
                depth=0,
                max_depth=1,
                user=self.admin_user,
                info=SimpleNamespace(context=SimpleNamespace(user=self.admin_user)),
            )
        # The form saves this value back; None would erase the link.
        self.assertEqual(payload["contentType"], perm_instance.content_type_id)

    def test_initial_values_keep_ids_of_hidden_related_rows(self) -> None:
        group = Group.objects.create(name="hidden-group")
        self.admin_user.groups.add(group)
        extractor = FormConfigExtractor(schema_name="default")
        info = SimpleNamespace(context=SimpleNamespace(user=self.admin_user))
        with patch.object(extractor, "_visible_related", return_value=None):
            values = extractor.extract_initial_values(
                "auth", "User", object_id=str(self.admin_user.pk), info=info
            )
        self.assertEqual(values["groups"], [group.pk])
