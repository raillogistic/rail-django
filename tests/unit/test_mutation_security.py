"""
Tests for mutation security and validation behaviors.
"""

import copy

from types import SimpleNamespace
from decimal import Decimal

import pytest
from django.contrib.auth.models import AnonymousUser, Permission, User
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError as DjangoValidationError
from graphql import GraphQLError
from graphql_relay import to_global_id

from rail_django.core.decorators import business_logic, mutation
from rail_django.core.exceptions import ValidationError as GraphQLValidationError
from rail_django.core.meta import GraphQLMeta as GraphQLMetaConfig
from rail_django.core.middleware import FieldPermissionMiddleware
from rail_django.core.settings import MutationGeneratorSettings
from rail_django.extensions.filters.models import SavedFilter
from rail_django.generators.introspector import ModelIntrospector
from rail_django.generators.mutations import MutationGenerator
from rail_django.generators.types import TypeGenerator
from rail_django.security.field_permissions import (
    FieldAccessLevel,
    FieldVisibility,
    FieldPermissionRule,
    field_permission_manager,
)
from test_app.models import Category, Post, Product, Tag

pytestmark = pytest.mark.unit


def _set_graphql_meta(model, meta_class):
    original = getattr(model, "GraphQLMeta", None)
    if hasattr(model, "_graphql_meta_instance"):
        delattr(model, "_graphql_meta_instance")
    model.GraphQLMeta = meta_class
    return original


def _restore_graphql_meta(model, original):
    if original is None:
        if hasattr(model, "GraphQLMeta"):
            delattr(model, "GraphQLMeta")
    else:
        model.GraphQLMeta = original
    if hasattr(model, "_graphql_meta_instance"):
        delattr(model, "_graphql_meta_instance")


def _info_stub(user, *, model_class, field_name):
    return SimpleNamespace(
        context=SimpleNamespace(user=user),
        field_name=field_name,
        operation=SimpleNamespace(operation=SimpleNamespace(value="mutation")),
        return_type=SimpleNamespace(
            graphene_type=SimpleNamespace(model_class=model_class)
        ),
    )


def test_update_input_id_is_optional():
    type_generator = TypeGenerator()
    update_input = type_generator.generate_input_type(Category, "update", partial=True)
    fields = update_input._meta.fields
    assert "id" in fields
    id_field = fields["id"]
    assert not hasattr(id_field._type, "_of_type")


def test_nested_fields_respect_disable_nested_relations():
    settings = MutationGeneratorSettings(enable_nested_relations=False)
    type_generator = TypeGenerator(mutation_settings=settings)
    create_input = type_generator.generate_input_type(Post, "create")
    fields = create_input._meta.fields
    assert "nested_category" not in fields
    assert "nested_tags" not in fields
    assert "nested_comments" not in fields


def test_create_input_restricted_financial_field_is_optional():
    type_generator = TypeGenerator()
    create_input = type_generator.generate_input_type(Product, "create")
    fields = create_input._meta.fields
    assert "price" in fields
    price_field = fields["price"]
    assert not hasattr(price_field._type, "_of_type")


def test_create_input_raises_for_fully_read_only_model():
    class ReadOnlyMeta(GraphQLMetaConfig):
        fields = GraphQLMetaConfig.Fields(read_only=["id", "name", "description"])

    original_meta = _set_graphql_meta(Category, ReadOnlyMeta)
    try:
        type_generator = TypeGenerator()
        with pytest.raises(ValueError, match="Category has no writable fields"):
            type_generator.generate_input_type(Category, "create")
    finally:
        _restore_graphql_meta(Category, original_meta)


def test_read_only_nested_relation_omits_create_branch():
    class ReadOnlyMeta(GraphQLMetaConfig):
        fields = GraphQLMetaConfig.Fields(read_only=["id", "name", "description"])

    original_meta = _set_graphql_meta(Category, ReadOnlyMeta)
    try:
        type_generator = TypeGenerator()
        create_input = type_generator.generate_input_type(Post, "create")
        relation_input = create_input._meta.fields["category"].type
        relation_input = getattr(relation_input, "of_type", relation_input)
        relation_fields = relation_input._meta.fields

        assert "connect" in relation_fields
        assert "create" not in relation_fields
        assert "update" not in relation_fields
    finally:
        _restore_graphql_meta(Category, original_meta)


def test_generate_all_mutations_skips_create_for_fully_read_only_model():
    class ReadOnlyMeta(GraphQLMetaConfig):
        fields = GraphQLMetaConfig.Fields(read_only=["id", "name", "description"])

    original_meta = _set_graphql_meta(Category, ReadOnlyMeta)
    try:
        generator = MutationGenerator(TypeGenerator())
        mutations = generator.generate_all_mutations(Category)

        assert "createCategory" not in mutations
        assert "updateCategory" not in mutations
        assert "deleteCategory" in mutations
    finally:
        _restore_graphql_meta(Category, original_meta)


@pytest.mark.django_db
def test_bulk_create_inherits_create_guard():
    class GuardedMeta(GraphQLMetaConfig):
        access = GraphQLMetaConfig.AccessControl(
            operations={"create": GraphQLMetaConfig.OperationGuard()}
        )

    original_meta = _set_graphql_meta(Category, GuardedMeta)
    try:
        generator = MutationGenerator(TypeGenerator())
        bulk_mutation = generator.generate_bulk_create_mutation(Category)
        info = SimpleNamespace(context=SimpleNamespace(user=AnonymousUser()))
        result = bulk_mutation.mutate(
            None,
            info,
            inputs=[{"name": "alpha", "description": ""}],
        )
        assert result.ok is False
        assert result.errors
        assert "Authentication required" in result.errors[0].message
    finally:
        _restore_graphql_meta(Category, original_meta)


@pytest.mark.django_db
def test_method_mutation_enforces_operation_guard():
    class GuardedMeta(GraphQLMetaConfig):
        access = GraphQLMetaConfig.AccessControl(
            operations={"update": GraphQLMetaConfig.OperationGuard()}
        )

    @mutation()
    def _activate(self):
        return True

    original_meta = _set_graphql_meta(Category, GuardedMeta)
    original_method = getattr(Category, "activate", None)
    Category.activate = _activate
    if hasattr(Category, "_graphql_meta_instance"):
        delattr(Category, "_graphql_meta_instance")

    try:
        category = Category.objects.create(name="alpha", description="")
        generator = MutationGenerator(TypeGenerator())
        introspector = ModelIntrospector(Category)
        method_info = introspector.get_model_methods()["activate"]
        mutation_class = generator.generate_method_mutation(Category, method_info)
        info = SimpleNamespace(context=SimpleNamespace(user=AnonymousUser()))
        result = mutation_class.mutate(None, info, id=category.id)
        assert result.ok is False
        assert result.errors
        assert "Authentication required" in result.errors[0].message
    finally:
        if original_method is None:
            delattr(Category, "activate")
        else:
            Category.activate = original_method
        _restore_graphql_meta(Category, original_meta)


@pytest.mark.django_db
def test_method_mutation_requires_user_context_for_explicit_permissions():
    @business_logic(requires_permission="test_app.change_category")
    def secure_action(self):
        return True

    original_method = getattr(Category, "secure_action", None)
    Category.secure_action = secure_action
    if hasattr(Category, "_graphql_meta_instance"):
        delattr(Category, "_graphql_meta_instance")

    try:
        category = Category.objects.create(name="alpha", description="")
        generator = MutationGenerator(TypeGenerator())
        method_info = ModelIntrospector(Category).get_model_methods()["secure_action"]
        mutation_class = generator.generate_method_mutation(Category, method_info)
        info = SimpleNamespace(context=SimpleNamespace())

        result = mutation_class.mutate(None, info, id=category.id)

        assert result.ok is False
        assert result.errors
        assert "Authentication required" in result.errors[0].message
    finally:
        if original_method is None:
            delattr(Category, "secure_action")
        else:
            Category.secure_action = original_method
        if hasattr(Category, "_graphql_meta_instance"):
            delattr(Category, "_graphql_meta_instance")
        ModelIntrospector.clear_cache()


@pytest.mark.django_db
def test_method_mutation_respects_custom_access_resolver():
    def can_execute(*, instance=None, **_kwargs):
        return bool(instance and instance.name == "alpha")

    @mutation(access_resolver=can_execute)
    def secure_action(self):
        return True

    original_method = getattr(Category, "secure_action", None)
    Category.secure_action = secure_action
    if hasattr(Category, "_graphql_meta_instance"):
        delattr(Category, "_graphql_meta_instance")

    try:
        category = Category.objects.create(name="alpha", description="")
        blocked = Category.objects.create(name="blocked", description="")
        user = User.objects.create_user(
            username="resolver_user",
            password="pass12345",
        )
        generator = MutationGenerator(TypeGenerator())
        method_info = ModelIntrospector(Category).get_model_methods()["secure_action"]
        mutation_class = generator.generate_method_mutation(Category, method_info)

        info = SimpleNamespace(context=SimpleNamespace(user=user))
        allowed_result = mutation_class.mutate(None, info, id=category.id)
        denied_result = mutation_class.mutate(None, info, id=blocked.id)

        assert allowed_result.ok is True
        assert denied_result.ok is False
        assert denied_result.errors
        assert "resolver denied" in denied_result.errors[0].message.lower()
    finally:
        if original_method is None:
            delattr(Category, "secure_action")
        else:
            Category.secure_action = original_method
        if hasattr(Category, "_graphql_meta_instance"):
            delattr(Category, "_graphql_meta_instance")
        ModelIntrospector.clear_cache()


@pytest.mark.django_db
def test_unified_m2m_connect_requires_related_retrieve_permission():
    class GuardedMeta(GraphQLMetaConfig):
        access = GraphQLMetaConfig.AccessControl(
            operations={
                "retrieve": GraphQLMetaConfig.OperationGuard(
                    condition=lambda **_kwargs: False
                )
            }
        )

    category = Category.objects.create(name="cat", description="")
    tag = Tag.objects.create(name="secure-tag")
    user = User.objects.create_user(username="post_creator", password="pass12345")
    original_meta = _set_graphql_meta(Tag, GuardedMeta)

    try:
        for codename, model in (
            ("add_post", Post),
            ("view_category", Category),
        ):
            content_type = ContentType.objects.get_for_model(model)
            permission = Permission.objects.get(
                codename=codename,
                content_type=content_type,
            )
            user.user_permissions.add(permission)

        generator = MutationGenerator(TypeGenerator())
        create_mutation = generator.generate_create_mutation(Post)
        info = SimpleNamespace(context=SimpleNamespace(user=user))

        result = create_mutation.mutate(
            None,
            info,
            input={
                "title": "locked",
                "category": {"connect": str(category.id)},
                "tags": {"connect": [str(tag.id)]},
            },
        )

        assert result.ok is False
        assert result.errors
        assert "not permitted" in result.errors[0].message.lower()
    finally:
        _restore_graphql_meta(Tag, original_meta)


@pytest.mark.django_db
def test_unified_reverse_connect_requires_related_update_permission():
    source = Category.objects.create(name="source", description="")
    target = Category.objects.create(name="target", description="")
    post = Post.objects.create(title="orphan", category=source)
    user = User.objects.create_user(username="category_editor", password="pass12345")

    content_type = ContentType.objects.get_for_model(Category)
    user.user_permissions.add(
        Permission.objects.get(
            codename="change_category",
            content_type=content_type,
        )
    )

    generator = MutationGenerator(TypeGenerator())
    update_mutation = generator.generate_update_mutation(Category)
    info = SimpleNamespace(context=SimpleNamespace(user=user))

    result = update_mutation.mutate(
        None,
        info,
        id=target.id,
        input={"posts": {"connect": [str(post.id)]}},
    )

    assert result.ok is False
    assert result.errors
    assert "test_app.change_post" in result.errors[0].message


@pytest.mark.django_db
def test_unified_m2m_connect_invalid_id_returns_field_error():
    category = Category.objects.create(name="cat", description="")
    user = User.objects.create_user(username="post_creator_2", password="pass12345")

    for codename, model in (
        ("add_post", Post),
        ("view_category", Category),
        ("view_tag", Tag),
    ):
        content_type = ContentType.objects.get_for_model(model)
        permission = Permission.objects.get(
            codename=codename,
            content_type=content_type,
        )
        user.user_permissions.add(permission)

    generator = MutationGenerator(TypeGenerator())
    create_mutation = generator.generate_create_mutation(Post)
    info = SimpleNamespace(context=SimpleNamespace(user=user))

    result = create_mutation.mutate(
        None,
        info,
        input={
            "title": "broken",
            "category": {"connect": str(category.id)},
            "tags": {"connect": ["999999"]},
        },
    )

    assert result.ok is False
    assert result.errors
    assert result.errors[0].field == "tags"


@pytest.mark.django_db
def test_nested_create_enforces_related_guard():
    class GuardedMeta(GraphQLMetaConfig):
        access = GraphQLMetaConfig.AccessControl(
            operations={"create": GraphQLMetaConfig.OperationGuard()}
        )

    original_meta = _set_graphql_meta(Category, GuardedMeta)
    try:
        generator = MutationGenerator(TypeGenerator())
        create_mutation = generator.generate_create_mutation(Post)
        info = SimpleNamespace(context=SimpleNamespace(user=AnonymousUser()))
        result = create_mutation.mutate(
            None,
            info,
            input={
                "title": "hello",
                "nested_category": {"name": "news", "description": ""},
            },
        )
        assert result.ok is False
        assert result.errors
        assert "Authentication required" in result.errors[0].message
    finally:
        _restore_graphql_meta(Category, original_meta)


@pytest.mark.django_db
def test_create_mutation_requires_model_permission():
    generator = MutationGenerator(TypeGenerator())
    create_mutation = generator.generate_create_mutation(Category)
    user = User.objects.create_user(username="perm_user", password="pass12345")
    info = SimpleNamespace(context=SimpleNamespace(user=user))
    result = create_mutation.mutate(
        None,
        info,
        input={"name": "alpha", "description": ""},
    )
    assert result.ok is False
    assert result.errors
    message = result.errors[0].message
    assert "permission" in message.lower()
    assert "test_app.add_category" in message


@pytest.mark.django_db
def test_create_mutation_respects_custom_permission_codename_mapping():
    settings = MutationGeneratorSettings(
        model_permission_codenames={"create": "view"}
    )
    generator = MutationGenerator(TypeGenerator(), settings=settings)
    create_mutation = generator.generate_create_mutation(Category)
    user = User.objects.create_user(username="mapped_perm_user", password="pass12345")
    content_type = ContentType.objects.get_for_model(Category)
    user.user_permissions.add(
        Permission.objects.get(
            codename="view_category",
            content_type=content_type,
        )
    )
    info = SimpleNamespace(context=SimpleNamespace(user=user))

    result = create_mutation.mutate(
        None,
        info,
        input={"name": "mapped", "description": ""},
    )

    assert result.ok is True
    assert result.object is not None
    assert result.object.name == "mapped"


@pytest.mark.django_db
def test_bulk_update_decodes_global_id_and_ignores_nested_id():
    category = Category.objects.create(name="before", description="")
    original_id = category.id
    user = User.objects.create_user(username="bulk_editor", password="pass12345")
    content_type = ContentType.objects.get_for_model(Category)
    user.user_permissions.add(
        Permission.objects.get(
            codename="change_category",
            content_type=content_type,
        )
    )

    generator = MutationGenerator(TypeGenerator())
    bulk_update = generator.generate_bulk_update_mutation(Category)
    info = SimpleNamespace(context=SimpleNamespace(user=user))

    result = bulk_update.mutate(
        None,
        info,
        inputs=[
            {
                "id": to_global_id("Category", str(category.id)),
                "data": {
                    "id": "999999",
                    "name": "after",
                    "description": "updated",
                },
            }
        ],
    )

    category.refresh_from_db()

    assert result.ok is True
    assert result.objects[0].id == original_id
    assert category.id == original_id
    assert category.name == "after"


@pytest.mark.django_db
def test_bulk_delete_decodes_global_ids():
    category = Category.objects.create(name="delete-me", description="")
    user = User.objects.create_user(username="bulk_deleter", password="pass12345")
    content_type = ContentType.objects.get_for_model(Category)
    user.user_permissions.add(
        Permission.objects.get(
            codename="delete_category",
            content_type=content_type,
        )
    )

    generator = MutationGenerator(TypeGenerator())
    bulk_delete = generator.generate_bulk_delete_mutation(Category)
    info = SimpleNamespace(context=SimpleNamespace(user=user))

    result = bulk_delete.mutate(
        None,
        info,
        ids=[to_global_id("Category", str(category.id))],
    )

    assert result.ok is True
    assert not Category.objects.filter(pk=category.id).exists()


@pytest.mark.django_db
def test_method_mutation_decodes_global_id():
    @mutation()
    def activate(self):
        self.name = f"{self.name}-active"
        self.save(update_fields=["name"])
        return True

    original_method = getattr(Category, "activate", None)
    Category.activate = activate
    if hasattr(Category, "_graphql_meta_instance"):
        delattr(Category, "_graphql_meta_instance")

    try:
        category = Category.objects.create(name="alpha", description="")
        user = User.objects.create_user(
            username="method_global_id_user",
            password="pass12345",
        )
        user.user_permissions.add(Permission.objects.get(codename="change_category"))
        generator = MutationGenerator(TypeGenerator())
        method_info = ModelIntrospector(Category).get_model_methods()["activate"]
        mutation_class = generator.generate_method_mutation(Category, method_info)
        info = SimpleNamespace(context=SimpleNamespace(user=user))

        result = mutation_class.mutate(
            None,
            info,
            id=to_global_id("Category", str(category.id)),
        )

        category.refresh_from_db()

        assert result.ok is True
        assert category.name == "alpha-active"
    finally:
        if original_method is None:
            delattr(Category, "activate")
        else:
            Category.activate = original_method
        if hasattr(Category, "_graphql_meta_instance"):
            delattr(Category, "_graphql_meta_instance")
        ModelIntrospector.clear_cache()


@pytest.mark.django_db
def test_update_mutation_can_skip_model_permission_via_pipeline_config():
    class SkipPermissionMeta(GraphQLMetaConfig):
        access = GraphQLMetaConfig.AccessControl(
            operations={
                "update": GraphQLMetaConfig.OperationGuard(
                    condition=lambda **kwargs: True
                )
            }
        )
        pipeline = GraphQLMetaConfig.Pipeline(
            skip_steps=["model_permission", "abac_permission"]
        )

    original_meta = _set_graphql_meta(Category, SkipPermissionMeta)
    try:
        category = Category.objects.create(name="before", description="")
        user = User.objects.create_user(
            username="skip_model_permission_user",
            password="pass12345",
        )
        generator = MutationGenerator(TypeGenerator())
        update_mutation = generator.generate_update_mutation(Category)
        info = SimpleNamespace(context=SimpleNamespace(user=user))

        result = update_mutation.mutate(
            None,
            info,
            id=category.id,
            input={"name": "after", "description": ""},
        )

        assert result.ok is True
        assert result.object is not None
        assert result.object.name == "after"
    finally:
        _restore_graphql_meta(Category, original_meta)


@pytest.mark.django_db
def test_create_mutation_uses_restricted_default_for_missing_price():
    generator = MutationGenerator(TypeGenerator())
    create_mutation = generator.generate_create_mutation(Product)

    user = User.objects.create_user(username="product_creator", password="pass12345")
    content_type = ContentType.objects.get_for_model(Product)
    permission = Permission.objects.get(
        codename="add_product", content_type=content_type
    )
    user.user_permissions.add(permission)

    info = SimpleNamespace(context=SimpleNamespace(user=user))
    result = create_mutation.mutate(
        None,
        info,
        input={"name": "fallback-price-product"},
    )

    assert result.ok is True
    assert result.object is not None
    assert result.object.price == Decimal("0")


@pytest.mark.django_db
def test_create_saved_filter_auto_populates_created_by():
    generator = MutationGenerator(TypeGenerator())
    create_mutation = generator.generate_create_mutation(SavedFilter)

    user = User.objects.create_user(
        username="saved_filter_creator",
        password="pass12345",
    )
    content_type = ContentType.objects.get_for_model(SavedFilter)
    permission = Permission.objects.get(
        codename="add_savedfilter",
        content_type=content_type,
    )
    user.user_permissions.add(permission)

    info = SimpleNamespace(context=SimpleNamespace(user=user))
    result = create_mutation.mutate(
        None,
        info,
        input={
            "name": "My Saved Filter",
            "model_name": "Product",
            "filter_json": {"name": {"eq": "Laptop"}},
            "is_shared": False,
        },
    )

    assert result.ok is True
    assert result.object is not None
    assert result.object.created_by_id == user.id


@pytest.mark.django_db
def test_field_permission_middleware_checks_nested_fields():
    user = User.objects.create_user(username="nested_user", password="pass12345")
    content_type = ContentType.objects.get_for_model(Post)
    perm = Permission.objects.get(codename="change_post", content_type=content_type)
    user.user_permissions.add(perm)

    snapshot = {
        "field_rules": copy.deepcopy(field_permission_manager._field_rules),
        "pattern_rules": copy.deepcopy(field_permission_manager._pattern_rules),
        "global_rules": list(field_permission_manager._global_rules),
        "rule_signatures": set(field_permission_manager._rule_signatures),
    }
    try:
        field_permission_manager.register_field_rule(
            FieldPermissionRule(
                field_name="name",
                model_name="test_app.category",
                access_level=FieldAccessLevel.READ,
                visibility=FieldVisibility.VISIBLE,
            )
        )

        middleware = FieldPermissionMiddleware()
        middleware.input_mode = "reject"
        middleware.enable_field_permissions = True

        info = _info_stub(user, model_class=Post, field_name="update_post")
        with pytest.raises(GraphQLError):
            middleware._enforce_input_permissions(
                user,
                info,
                {"input": {"nested_category": {"name": "blocked"}}},
            )
    finally:
        field_permission_manager._field_rules = snapshot["field_rules"]
        field_permission_manager._pattern_rules = snapshot["pattern_rules"]
        field_permission_manager._global_rules = snapshot["global_rules"]
        field_permission_manager._rule_signatures = snapshot["rule_signatures"]


@pytest.mark.django_db
def test_full_clean_runs_for_create_mutation():
    def _clean(self):
        if self.name == "invalid":
            raise DjangoValidationError({"name": "invalid name"})

    original_clean = getattr(Category, "clean", None)
    Category.clean = _clean
    try:
        generator = MutationGenerator(TypeGenerator())
        create_mutation = generator.generate_create_mutation(Category)
        info = SimpleNamespace(context=SimpleNamespace(user=User(is_superuser=True)))
        result = create_mutation.mutate(
            None,
            info,
            input={"name": "invalid", "description": ""},
        )
        assert result.ok is False
        assert result.errors
        assert "invalid name" in result.errors[0].message
    finally:
        if original_clean is None:
            delattr(Category, "clean")
        else:
            Category.clean = original_clean


@pytest.mark.django_db
def test_input_validator_errors_surface_in_mutations():
    class _StubValidator:
        def validate_and_sanitize(self, model_name, input_data):
            raise GraphQLValidationError("invalid input", field="name")

    generator = MutationGenerator(TypeGenerator())
    generator.input_validator = _StubValidator()
    create_mutation = generator.generate_create_mutation(Category)
    info = SimpleNamespace(context=SimpleNamespace(user=User(is_superuser=True)))
    result = create_mutation.mutate(
        None,
        info,
        input={"name": "alpha", "description": ""},
    )
    assert result.ok is False
    assert result.errors
    assert result.errors[0].field == "name"


@pytest.mark.django_db
def test_field_permission_middleware_masks_decimal_output_as_null():
    user = User.objects.create_user(
        username="masked_decimal_user", password="pass12345"
    )
    category = Category.objects.create(name="masked-cat", description="")
    product = Product.objects.create(
        name="masked-product", price=10.50, category=category
    )

    snapshot = {
        "field_rules": copy.deepcopy(field_permission_manager._field_rules),
        "pattern_rules": copy.deepcopy(field_permission_manager._pattern_rules),
        "global_rules": list(field_permission_manager._global_rules),
        "rule_signatures": set(field_permission_manager._rule_signatures),
    }
    try:
        field_permission_manager.register_field_rule(
            FieldPermissionRule(
                field_name="price",
                model_name="test_app.product",
                access_level=FieldAccessLevel.READ,
                visibility=FieldVisibility.MASKED,
                mask_value="***CONFIDENTIAL***",
            )
        )

        middleware = FieldPermissionMiddleware()
        info = SimpleNamespace(
            context=SimpleNamespace(user=user),
            field_name="price",
            operation=SimpleNamespace(operation=SimpleNamespace(value="query")),
            parent_type=None,
        )
        masked = middleware._apply_output_permissions(
            user,
            info,
            product,
            product.price,
        )
        assert masked == Decimal("0")
    finally:
        field_permission_manager._field_rules = snapshot["field_rules"]
        field_permission_manager._pattern_rules = snapshot["pattern_rules"]
        field_permission_manager._global_rules = snapshot["global_rules"]
        field_permission_manager._rule_signatures = snapshot["rule_signatures"]
