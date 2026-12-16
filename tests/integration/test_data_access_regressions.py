"""Wrong results, data leaks and lost writes found by the December 2026 audit."""

import datetime
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core.cache import cache
from django.db import connection
from django.test import RequestFactory
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from rail_django.core.meta import get_model_graphql_meta
from rail_django.core.middleware import get_middleware_stack
from rail_django.extensions.exporting.exceptions import ExportError
from rail_django.extensions.exporting.exporter import ModelExporter
from rail_django.security.field_permissions import (
    FieldAccessLevel,
    FieldPermissionRule,
    FieldVisibility,
    field_permission_manager,
)
from rail_django.security.rbac import role_manager
from rail_django.testing import build_schema, override_rail_settings
from test_app.models import Category, Client, Comment, Post, Product, Tag

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

SCHEMA = "access_regressions"


@pytest.fixture
def execute():
    schema = build_schema(
        schema_name=SCHEMA,
        apps=["test_app", "auth"],
        settings={
            "mutation_settings": {"generate_bulk": True},
            "query_settings": {"max_nested_list_results": 5},
        },
    ).schema

    def run(user, query):
        request = RequestFactory().post("/graphql/")
        request.user = user
        request.schema_name = SCHEMA
        result = schema.execute(
            query, context_value=request, middleware=get_middleware_stack(SCHEMA)
        )
        return result.data, [error.message for error in result.errors or []]

    return run


@pytest.fixture
def admin():
    return get_user_model().objects.create_superuser("root", password="x")


def _user(name, *codenames):
    user = get_user_model().objects.create_user(name, password="x")
    user.user_permissions.set(
        Permission.objects.filter(
            codename__in=codenames, content_type__app_label__in=["test_app", "auth"]
        )
    )
    return user


@pytest.fixture
def posts():
    category = Category.objects.create(name="A")
    other = Category.objects.create(name="B")
    tags = [Tag.objects.create(name=name) for name in ("x", "y", "xx")]
    rows = [
        Post.objects.create(title=title, category=parent)
        for title, parent in (("p1", category), ("p2", category), ("p3", other))
    ]
    rows[0].tags.set(tags)
    rows[1].tags.set(tags[:1])
    for content in ("c0", "c1"):
        Comment.objects.create(post=rows[0], content=content)
    return SimpleNamespace(category=category, other=other, tags=tags, rows=rows)


# --- filters ---------------------------------------------------------------


@pytest.mark.parametrize(
    "where, expected",
    [
        ('tagsSome: {name: {contains: "x"}}', ["p1", "p2"]),
        ('tagsEvery: {name: {eq: "x"}}', ["p2"]),
        ('tagsNone: {name: {eq: "x"}, id: {eq: "%(y)s"}}', ["p1", "p2", "p3"]),
        ('tags: {in: ["%(x)s", "%(y)s"]}', ["p1", "p2"]),
        ("tagsCount: {eq: 3}, commentsCount: {eq: 2}", ["p1"]),
        ("categoryRel: {postsCount: {gte: 2}}", ["p1", "p2"]),
        ('categoryRel: {postsSome: {title: {eq: "p1"}}}', ["p1", "p2"]),
        ('categoryRel: {postsEvery: {title: {startsWith: "p"}}}', ["p1", "p2", "p3"]),
        ("tagsAgg: {field: \"id\", count: {eq: 3}}, commentsCount: {eq: 2}", ["p1"]),
        (
            'tagsCondAgg: {field: "id", filter: "{\\"name\\": {\\"eq\\": \\"x\\"}}", '
            "count: {eq: 1}}",
            ["p1", "p2"],
        ),
        ("tagsSome: {postsCount: {eq: 1}}", ["p1"]),
        ("NOT: {tagsCount: {eq: 3}}", ["p2", "p3"]),
    ],
)
def test_relation_filters_return_each_matching_row_once(
    execute, admin, posts, where, expected
):
    where = where % {"x": posts.tags[0].pk, "y": posts.tags[1].pk}
    data, errors = execute(
        admin,
        '{ postPage(where: {%s}, orderBy: ["title"]) '
        "{ items { title } pageInfo { totalCount } } }" % where,
    )
    assert not errors
    assert [item["title"] for item in data["postPage"]["items"]] == expected
    assert data["postPage"]["pageInfo"]["totalCount"] == len(expected)


@pytest.mark.parametrize(
    "arguments", ['where: {title: {regex: "("}}', 'savedFilter: "missing"']
)
def test_broken_filter_is_an_error_not_every_row(execute, admin, posts, arguments):
    data, errors = execute(admin, "{ postList(%s) { title } }" % arguments)
    assert errors
    assert data["postList"] is None


def test_pages_are_ordered_by_a_unique_column(execute, admin, posts):
    with CaptureQueriesContext(connection) as queries:
        execute(admin, '{ postList(orderBy: ["-title"]) { title } }')
    assert 'ORDER BY "test_app_post"."title" DESC, "test_app_post"."id" DESC' in (
        queries[-1]["sql"]
    )


def test_ordering_by_several_counts_does_not_multiply_them(execute, admin, posts):
    # Joined counts give p2 1*3=3 comments and p1 3*2=6, whatever the real order.
    for index in range(3):
        Comment.objects.create(post=posts.rows[1], content=f"more {index}")
    data, errors = execute(
        admin, '{ postList(orderBy: ["-comments_count", "-tags_count"]) { title } }'
    )
    assert not errors
    assert [row["title"] for row in data["postList"]] == ["p2", "p1", "p3"]


def test_today_is_the_local_day(execute, admin):
    # 00:30 on the 17th in Algiers is still the 16th in UTC.
    now = datetime.datetime(2026, 12, 16, 23, 30, tzinfo=datetime.timezone.utc)
    product = Product.objects.create(name="late", price=1)
    Product.objects.filter(pk=product.pk).update(date_creation=now)
    with timezone.override("Africa/Algiers"), patch(
        "django.utils.timezone.now", return_value=now
    ):
        data, errors = execute(
            admin, "{ productList(where: {dateCreation: {today: true}}) { name } }"
        )
    assert not errors
    assert data["productList"] == [{"name": "late"}]


# --- hidden and masked fields ----------------------------------------------


@pytest.mark.parametrize(
    "query",
    [
        '{ userGroup(groupBy: "password") { key } }',
        '{ userList(where: {password: {startsWith: "pbkdf2"}}) { username } }',
        '{ userList(where: {NOT: {password: {eq: "a"}}}) { username } }',
        '{ userList(orderBy: ["password"]) { username } }',
        '{ productGroup(groupBy: "price") { key } }',
        "{ productList(where: {price: {gt: 98}}) { name } }",
        "{ categoryList(where: {productsSome: {price: {gt: 98}}}) { name } }",
        '{ categoryList(where: {productsAgg: {field: "price", max: {gt: 98}}}) { name } }',
        '{ productList(where: {_compare: {left: "price", operator: GT, right: "cost_price"}}) { name } }',
    ],
)
def test_unreadable_fields_cannot_be_probed(execute, query):
    user = _user("reader", "view_user", "view_product", "view_category")
    _, errors = execute(user, query)
    assert any("Field not available" in error for error in errors), errors


def test_stats_and_quick_search_skip_masked_fields(execute):
    category = Category.objects.create(name="A")
    Product.objects.create(name="pen", price=99, inventory_count=4, category=category)
    user = _user("reader", "view_product", "view_category")
    data, errors = execute(
        user,
        "{ categoryList { productsStats { priceMax inventoryCountMax } } "
        'productList(quick: "99") { name } }',
    )
    assert not errors
    stats = data["categoryList"][0]["productsStats"]
    assert (stats["priceMax"], stats["inventoryCountMax"]) == (None, 4)
    assert data["productList"] == []


def test_field_rule_applies_to_nested_camel_case_field(execute):
    category = Category.objects.create(name="A")
    Product.objects.create(name="pen", price=1, cost_price=50, category=category)
    rule = FieldPermissionRule(
        field_name="cost_price",
        model_name="test_app.product",
        access_level=FieldAccessLevel.READ,
        visibility=FieldVisibility.MASKED,
        mask_value="***",
    )
    manager = field_permission_manager
    manager.register_field_rule(rule)
    try:
        user = _user("reader", "view_product", "view_category")
        data, _ = execute(user, "{ categoryList { products { costPrice } } }")
    finally:
        manager._field_rules.pop("test_app.product.cost_price")
        manager._rule_signatures.discard(manager._rule_signature(rule))
        manager._rules_version += 1
    assert data["categoryList"][0]["products"] == [{"costPrice": "0"}]


# --- related rows ----------------------------------------------------------


def test_nested_lists_require_the_view_permission(execute, posts):
    data, errors = execute(
        _user("reader", "view_category"), "{ categoryList { posts { title } postsCount } }"
    )
    assert "Permission required: test_app.view_post" in errors
    assert all(
        row == {"posts": None, "postsCount": None} for row in data["categoryList"]
    )


def test_list_resolver_limits_groups_counts_and_nested_rows(
    execute, posts, monkeypatch
):
    monkeypatch.setattr(
        get_model_graphql_meta(Post).resolvers,
        "queries",
        {"list": lambda queryset, info, **kwargs: queryset.filter(title="p1")},
    )
    user = _user("reader", "view_category", "view_post", "view_tag")
    with CaptureQueriesContext(connection) as queries:
        data, errors = execute(
            user, '{ categoryList(orderBy: ["name"]) { posts { title } } }'
        )
    assert not errors
    assert data["categoryList"] == [{"posts": [{"title": "p1"}]}, {"posts": []}]
    selects = [q for q in queries if 'FROM "test_app_post"' in q["sql"]]
    assert len(selects) == 1, "the visible rows must be prefetched, not read per parent"

    data, errors = execute(
        user,
        '{ categoryList(orderBy: ["name"]) { postsCount postsStats { totalCount } } '
        'postGroup(groupBy: "title") { key count } '
        'tagList(orderBy: ["name"]) { posts { title } } }',
    )
    assert not errors
    assert [row["postsCount"] for row in data["categoryList"]] == [1, 0]
    assert data["categoryList"][0]["postsStats"] == {"totalCount": 1}
    assert data["postGroup"] == [{"key": "p1", "count": 1}]
    assert all(row["posts"] == [{"title": "p1"}] for row in data["tagList"])


def test_oversized_nested_list_is_refused(execute, admin):
    category = Category.objects.create(name="A")
    Post.objects.bulk_create(
        [Post(title=str(index), category=category) for index in range(6)]
    )
    data, errors = execute(admin, "{ categoryList { posts { title } } }")
    assert "Too many related Post rows" in errors[0]
    assert data["categoryList"][0]["posts"] is None


# --- mutations -------------------------------------------------------------


def test_failed_bulk_operations_save_nothing(execute, admin):
    data, _ = execute(
        admin,
        'mutation { bulkCreateClient(inputs: [{name: "1", email: "a@x.io"}, '
        '{name: "2", email: "a@x.io"}]) { ok } }',
    )
    assert data["bulkCreateClient"]["ok"] is False
    assert not Client.objects.exists()

    client = Client.objects.create(name="before", email="b@x.io")
    data, _ = execute(
        admin,
        'mutation { bulkUpdateClient(inputs: [{id: "%s", data: {name: "after"}}, '
        '{id: "999999", data: {name: "z"}}]) { ok } }' % client.pk,
    )
    assert data["bulkUpdateClient"]["ok"] is False
    client.refresh_from_db()
    assert client.name == "before"


def test_relations_connect_from_both_sides_and_in_bulk(execute, admin, posts):
    tag, post = posts.tags[1], posts.rows[2]
    data, errors = execute(
        admin,
        'mutation { updateTag(id: "%s", input: {posts: {connect: ["%s"]}}) '
        "{ ok errors { message } } "
        'bulkCreatePost(inputs: [{title: "bulk", category: {connect: "%s"}, '
        'tags: {connect: ["%s"]}}]) { ok errors { message } } }'
        % (tag.pk, post.pk, posts.category.pk, tag.pk),
    )
    assert not errors
    assert data["updateTag"]["ok"] and data["bulkCreatePost"]["ok"], data
    assert list(post.tags.all()) == [tag]
    assert list(Post.objects.get(title="bulk").tags.all()) == [tag]

    execute(
        admin,
        'mutation { updateTag(id: "%s", input: {posts: {disconnect: ["%s"]}}) { ok } }'
        % (tag.pk, post.pk),
    )
    assert not post.tags.exists()


def test_read_only_fields_stay_read_only_in_nested_and_bulk_writes(
    execute, admin, monkeypatch
):
    monkeypatch.setattr(
        get_model_graphql_meta(Product).field_config, "read_only", ["inventory_count"]
    )
    category = Category.objects.create(name="A")
    product = Product.objects.create(
        name="pen", price=1, inventory_count=5, category=category
    )
    data, errors = execute(
        admin,
        'mutation { updateCategory(id: "%s", input: {products: {update: '
        '[{id: "%s", name: "nested", inventoryCount: 9}]}}) { ok } '
        'bulkUpdateProduct(inputs: [{id: "%s", data: {inventoryCount: 9}}]) { ok } }'
        % (category.pk, product.pk, product.pk),
    )
    assert not errors and data["updateCategory"]["ok"] and data["bulkUpdateProduct"]["ok"]
    product.refresh_from_db()
    assert (product.name, product.inventory_count) == ("nested", 5)


def test_only_own_children_can_be_disconnected(execute, admin):
    mine, other = (Category.objects.create(name=name) for name in "AB")
    product = Product.objects.create(name="pen", price=1, category=other)
    data, _ = execute(
        admin,
        'mutation { updateCategory(id: "%s", input: {products: {disconnect: ["%s"]}}) '
        "{ ok } }" % (mine.pk, product.pk),
    )
    assert data["updateCategory"]["ok"] is False
    product.refresh_from_db()
    assert product.category == other


def test_forgotten_price_is_reported_to_users_who_may_set_it(execute, admin):
    data, _ = execute(
        admin,
        'mutation { createProduct(input: {name: "pen"}) { ok errors { field } } }',
    )
    assert data["createProduct"] == {"ok": False, "errors": [{"field": "price"}]}
    data, _ = execute(
        _user("clerk", "add_product", "view_product"),
        'mutation { createProduct(input: {name: "pen"}) { ok } }',
    )
    assert data["createProduct"] == {"ok": True}


def test_ordinary_text_can_be_saved(execute, admin):
    data, errors = execute(
        admin,
        'mutation { createCategory(input: {name: "Union Transport -- update"}) { ok } }',
    )
    assert not errors
    assert data["createCategory"] == {"ok": True}


# --- roles -----------------------------------------------------------------


def test_role_sync_keeps_permissions_added_by_an_administrator():
    role_manager.register_default_model_roles(Post)
    role_manager.sync_roles_to_groups()
    group = Group.objects.get(name="test_app_post_viewer")
    group.permissions.add(Permission.objects.get(codename="delete_post"))

    role_manager.sync_roles_to_groups()

    assert set(group.permissions.values_list("codename", flat=True)) == {
        "view_post",
        "delete_post",
    }


@pytest.mark.parametrize(
    "revoke",
    [
        lambda user, group: user.groups.remove(group),
        lambda user, group: group.user_set.remove(user),
        lambda user, group: group.user_set.clear(),
        lambda user, group: group.permissions.clear(),
        lambda user, group: group.permissions.first().group_set.remove(group),
        lambda user, group: group.delete(),
    ],
)
@pytest.mark.parametrize("version_expired", [False, True])
def test_revoked_access_is_not_served_from_the_cache(revoke, version_expired):
    permission = Permission.objects.get(codename="view_post")
    Group.objects.create(name="shift ids so a group and its user differ")
    group = Group.objects.create(name="readers")
    group.permissions.add(permission)
    user = get_user_model().objects.create_user("reader")
    user.groups.add(group)

    def allowed():
        fresh = get_user_model().objects.get(pk=user.pk)
        return role_manager.has_permission(fresh, "test_app.view_post")

    with override_rail_settings(
        global_settings={"security_settings": {"enable_abac": False}}
    ):
        cache.clear()
        assert allowed() is True
        if version_expired:
            cache.delete(f"rail:rbac:ver:{user.pk}")
        revoke(user, group)
        assert allowed() is False


# --- exports ---------------------------------------------------------------

EXPORT = {
    "export_fields": {"test_app.product": ["name", "price", "inventory_count"]},
    "require_export_fields": True,
}


def _exporter(user=None):
    request = None if user is None else SimpleNamespace(user=user, META={})
    return ModelExporter("test_app", "Product", export_settings=EXPORT, request=request)


def test_export_refuses_masked_columns_filters_and_ordering():
    user = _user("reader", "view_product")
    exporter = _exporter(user)
    with pytest.raises(ExportError, match="price"):
        exporter.validate_fields(["name", "price"], user=user)
    with pytest.raises(ExportError, match="price"):
        exporter.get_queryset({"where": {"price": {"gt": 1}}})
    with pytest.raises(ExportError, match="price"):
        exporter.get_queryset(ordering=["-price"])


def test_export_applies_presets_without_other_filters():
    Product.objects.create(name="cheap", price=1)
    Product.objects.create(name="dear", price=99)
    assert [row.name for row in _exporter().get_queryset(presets=["expensive"])] == [
        "dear"
    ]


def test_async_export_keeps_presets(settings, tmp_path):
    from rail_django.extensions.exporting.jobs import get_export_job, run_export_job
    from rail_django.extensions.exporting.views.helpers import enqueue_export_job

    settings.RAIL_DJANGO_EXPORT = {
        **EXPORT,
        "async_jobs": {"enable": True, "storage_dir": str(tmp_path)},
    }
    Product.objects.create(name="cheap", price=1)
    Product.objects.create(name="dear", price=99)
    admin = get_user_model().objects.create_superuser("root")
    request = RequestFactory().post("/export/")
    request.user = admin
    exporter = _exporter(admin)
    with patch(
        "rail_django.extensions.exporting.views.helpers.start_export_job_thread"
    ):
        response = enqueue_export_job(
            request=request,
            exporter=exporter,
            parsed_fields=exporter.validate_fields(["name"]),
            variables={},
            ordering=None,
            max_rows=None,
            filename="products",
            file_extension="csv",
            group_by=None,
            export_settings=settings.RAIL_DJANGO_EXPORT,
            presets=["expensive"],
        )
    job_id = json.loads(response.content)["job_id"]
    run_export_job(job_id)
    assert get_export_job(job_id)["status"] == "completed"
    content = (tmp_path / f"{job_id}.csv").read_text(encoding="utf-8")
    assert content.split() == ["Name", "dear"]


def test_export_keeps_numbers_as_numbers():
    format_value = _exporter()._formatter.format_value
    assert format_value(-5) == -5
    assert format_value(7) == 7
    assert format_value(True) != 1
    assert format_value(1234567890123456789) == "1234567890123456789"
    assert format_value("-5") == "'-5"


@pytest.mark.django_db(transaction=True)
def test_update_reads_the_row_it_saves_under_a_lock(execute):
    if not connection.features.has_select_for_update:
        pytest.skip("SQLite has no row locks")
    admin = get_user_model().objects.create_superuser("root")
    product = Product.objects.create(name="old", price=1)
    with CaptureQueriesContext(connection) as queries:
        execute(
            admin,
            'mutation { updateProduct(id: "%s", input: {name: "new"}) { ok } }'
            % product.pk,
        )
    statements = [q["sql"] for q in queries if '"test_app_product"' in q["sql"]]
    locked = next(i for i, sql in enumerate(statements) if "FOR NO KEY UPDATE" in sql)
    # The copy that gets saved is read once the lock is held.
    assert statements[locked + 1].startswith("SELECT")
    assert any(sql.startswith("UPDATE") for sql in statements[locked + 2 :])
