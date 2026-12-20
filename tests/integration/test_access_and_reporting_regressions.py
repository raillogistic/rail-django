"""Access holes and wrong results found by the second December 2026 audit."""

import datetime
import json
import time
from types import SimpleNamespace
from unittest.mock import patch

import pyotp
import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser, Permission
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection, transaction
from django.test import Client as HttpClient
from django.test import RequestFactory, TestCase, override_settings
from django.test.utils import CaptureQueriesContext

from rail_django.core.middleware import get_middleware_stack
from rail_django.extensions.auth.jwt import JWTManager, get_refresh_token_store
from rail_django.extensions.mfa.manager import mfa_manager
from rail_django.extensions.rate_limiting import GraphQLSecurityMiddleware
from rail_django.extensions.reporting import ReportingError
from rail_django.extensions.reporting.models.dataset import ReportingDataset
from rail_django.middleware.auth import GraphQLAuthenticationMiddleware
from rail_django.security.rbac import role_manager
from rail_django.testing import build_schema, override_rail_settings
from test_app.models import Category, Client, Comment, OrderItem, Post, Product

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

SCHEMA = "access_reporting_regressions"
User = get_user_model()


@pytest.fixture(autouse=True)
def _clean_cache():
    cache.clear()


@pytest.fixture
def execute():
    schema = build_schema(schema_name=SCHEMA, apps=["test_app", "auth"]).schema

    def run(user, query, context=None, middleware=(), **variables):
        request = context or RequestFactory().post("/graphql/")
        request.user = user
        request.schema_name = SCHEMA
        result = schema.execute(
            query,
            variable_values=variables,
            context_value=request,
            middleware=[*middleware, *get_middleware_stack(SCHEMA)],
        )
        return result.data, [error.message for error in result.errors or []]

    return run


@pytest.fixture
def admin():
    return User.objects.create_superuser("root", password="x")


def _user(name, *codenames, **fields):
    user = User.objects.create_user(name, password="x", **fields)
    user.user_permissions.set(
        Permission.objects.filter(
            codename__in=codenames, content_type__app_label__in=["test_app", "auth"]
        )
    )
    return User.objects.get(pk=user.pk)


# --- Login, MFA and sessions ------------------------------------------------


def _start_mfa_login(execute, username):
    data, _ = execute(
        AnonymousUser(),
        f'mutation{{login(username:"{username}",password:"x"){{ephemeralToken}}}}',
    )
    return data["login"]["ephemeralToken"]


SETUP_MFA = """mutation($t:String){
  setupMfa(method:"totp",ephemeralToken:$t){ok secret errors}}"""


def test_password_alone_cannot_add_a_second_authenticator(execute):
    victim = _user("victim")
    device, _ = mfa_manager.setup_totp_device(victim, "phone")
    assert mfa_manager.verify_and_activate_totp_device(
        device, pyotp.TOTP(device.get_plain_secret()).now()
    )

    token = _start_mfa_login(execute, "victim")
    data, _ = execute(AnonymousUser(), SETUP_MFA, t=token)

    assert data["setupMfa"]["ok"] is False
    assert data["setupMfa"]["secret"] is None


@override_settings(MFA_REQUIRED_FOR_ALL_USERS=True)
def test_first_authenticator_can_still_be_added_during_login(execute):
    _user("newcomer")
    token = _start_mfa_login(execute, "newcomer")
    setup, _ = execute(AnonymousUser(), SETUP_MFA, t=token)
    secret = setup["setupMfa"]["secret"]
    code = pyotp.TOTP(secret).now()

    verified, _ = execute(
        AnonymousUser(),
        """mutation($t:String,$s:String!,$c:String!){
          verifyMfaSetup(code:$c,secret:$s,ephemeralToken:$t){ok errors}}""",
        t=token,
        s=secret,
        c=code,
    )
    login, _ = execute(
        AnonymousUser(),
        "mutation($t:String!,$c:String!){verifyMfaLogin(code:$c,ephemeralToken:$t){token}}",
        t=token,
        c=code,
    )

    assert verified["verifyMfaSetup"]["ok"] is True
    assert login["verifyMfaLogin"]["token"]


def _authenticated_request(tokens):
    request = RequestFactory().post(
        "/graphql/", HTTP_AUTHORIZATION=f"Bearer {tokens['token']}"
    )
    GraphQLAuthenticationMiddleware(lambda _request: None).process_request(request)
    return request


def test_logout_ends_the_session_on_the_server(execute):
    user = _user("bob")
    tokens, other = JWTManager.generate_token(user), JWTManager.generate_token(user)
    request = _authenticated_request(tokens)
    assert request.user == user

    execute(user, "mutation{logout{ok}}", context=request)

    assert JWTManager.authenticate(tokens["token"]) is None
    assert JWTManager.refresh_token(tokens["refresh_token"]) is None
    assert JWTManager.authenticate(other["token"]) is not None


def test_revoke_all_ends_every_session_and_allows_a_new_login(execute):
    user = _user("bob")
    sessions = [JWTManager.generate_token(user) for _ in range(2)]

    data, _ = execute(user, "mutation{revokeAllSessions{ok}}")
    time.sleep(0.05)
    fresh = JWTManager.generate_token(user)

    assert data["revokeAllSessions"]["ok"] is True
    for tokens in sessions:
        assert JWTManager.authenticate(tokens["token"]) is None
        assert JWTManager.refresh_token(tokens["refresh_token"]) is None
    assert JWTManager.authenticate(fresh["token"]) is not None
    assert JWTManager.refresh_token(fresh["refresh_token"]) is not None


def test_password_change_and_deactivation_end_sessions():
    user = _user("bob")
    tokens = JWTManager.generate_token(user)
    user.set_password("new")
    user.save()
    assert JWTManager.authenticate(tokens["token"]) is None
    assert JWTManager.refresh_token(tokens["refresh_token"]) is None

    tokens = JWTManager.generate_token(user)
    User.objects.filter(pk=user.pk).update(is_active=False)
    assert _authenticated_request(tokens).user.is_anonymous
    assert JWTManager.refresh_token(tokens["refresh_token"]) is None


def test_expired_token_is_refused_by_a_running_middleware():
    middleware = GraphQLAuthenticationMiddleware(lambda _request: None)
    with override_settings(JWT_ACCESS_TOKEN_LIFETIME=1):
        token = JWTManager.generate_token(_user("eve"))["token"]
    request = RequestFactory().post("/graphql/")
    assert middleware._authenticate_jwt_token(token, request) is not None
    time.sleep(2.1)
    assert middleware._authenticate_jwt_token(token, request) is None


def test_two_tabs_may_refresh_at_once_but_an_old_token_is_theft():
    store = get_refresh_token_store()
    first = JWTManager.generate_token(_user("dan"))["refresh_token"]
    tab_one = JWTManager.refresh_token(first)
    tab_two = JWTManager.refresh_token(first)
    assert tab_one and tab_two
    assert JWTManager.refresh_token(tab_one["refresh_token"])

    with patch.object(store, "grace_seconds", -1):
        assert JWTManager.refresh_token(first) is None
    # The whole session is revoked: the thief may hold the newer token.
    assert JWTManager.refresh_token(tab_two["refresh_token"]) is None


def test_refresh_survives_workers_that_do_not_share_a_cache():
    from rail_django.extensions.auth import jwt

    workers = [jwt.RefreshTokenStore(), jwt.RefreshTokenStore()]
    for worker in workers:
        worker._cache = None
    token = JWTManager.generate_token(_user("carl"))["refresh_token"]
    for index in (1, 0, 1, 0):
        with patch.object(jwt, "get_refresh_token_store", lambda: workers[index]):
            refreshed = JWTManager.refresh_token(token)
        assert refreshed is not None
        token = refreshed["refresh_token"]


def test_permission_change_reaches_other_workers():
    """``default`` is per process; another worker only sees the shared cache."""
    from django.core.cache import caches

    memory = "django.core.cache.backends.locmem.LocMemCache"
    cache_settings = {
        name: {"BACKEND": memory, "LOCATION": name} for name in ("default", "shared")
    }
    with override_settings(CACHES=cache_settings, RAIL_DJANGO_SHARED_CACHE="shared"):
        before = role_manager._get_cache_version(1)
        # What this worker remembers from before the other one changed a role.
        role_manager.bump_user_cache_version(1)
        caches["default"].clear()
        after = role_manager._get_cache_version(1)
        assert after != before
        assert role_manager._get_cache_version(1) == after


def test_each_login_in_a_request_counts_towards_the_limit(execute):
    _user("victim")
    attempts = " ".join(
        f'a{index}:login(username:"victim",password:"no"){{ok}}' for index in range(25)
    )
    data, errors = execute(
        AnonymousUser(),
        f"mutation{{{attempts}}}",
        middleware=[GraphQLSecurityMiddleware()],
    )
    assert sum(1 for value in data.values() if value) == 20
    assert len(errors) == 5


# --- Forms ------------------------------------------------------------------


FORM_DATA = """query($app:String!,$model:String!,$id:ID!){
  formData(app:$app,model:$model,objectId:$id){initialValues}}"""


def test_form_data_follows_the_read_permission(execute):
    customer = Client.objects.create(name="Acme", email="acme@example.com")
    target = {"app": "test_app", "model": "Client", "id": customer.pk}

    for user in (AnonymousUser(), _user("nobody")):
        data, errors = execute(user, FORM_DATA, **target)
        assert data["formData"] is None
        assert errors
    data, errors = execute(_user("reader", "view_client"), FORM_DATA, **target)
    assert errors == []
    assert json.loads(data["formData"]["initialValues"])["name"] == "Acme"


def test_form_data_never_returns_password_hashes(execute):
    victim = _user("victim")
    data, _ = execute(
        _user("reader", "view_user"), FORM_DATA, app="auth", model="User", id=victim.pk
    )
    values = json.loads(data["formData"]["initialValues"])
    assert values["username"] == "victim"
    assert "password" not in values


# --- Imports ----------------------------------------------------------------


CREATE_BATCH = """mutation($i:CreateModelImportBatchInput!){
  createModelImportBatch(input:$i){ok batch{id invalidRows} issues{message fieldPath}}}"""
UPDATE_BATCH = """mutation($i:UpdateModelImportBatchInput!){
  updateModelImportBatch(input:$i){ok issues{message}}}"""


def _upload(execute, user, label, content):
    app_label, model_name = label.split(".")
    data, errors = execute(
        user,
        CREATE_BATCH,
        i={
            "appLabel": app_label,
            "modelName": model_name,
            "templateId": label,
            "templateVersion": "v1",
            "file": SimpleUploadedFile("rows.csv", content.encode()),
            "fileFormat": "CSV",
        },
    )
    return (data or {}).get("createModelImportBatch"), errors


def _run(execute, user, batch_id, *actions, **extra):
    for action in actions:
        data, errors = execute(
            user, UPDATE_BATCH, i={"batchId": batch_id, "action": action, **extra}
        )
        result = (data or {}).get("updateModelImportBatch")
    return result, errors


def _import(execute, user, label, content):
    batch, errors = _upload(execute, user, label, content)
    assert batch and batch["batch"]["invalidRows"] == 0, (batch, errors)
    batch_id = batch["batch"]["id"]
    return (*_run(execute, user, batch_id, "VALIDATE", "SIMULATE", "COMMIT"), batch_id)


def test_viewing_or_being_staff_does_not_allow_importing(execute):
    rows = "username,is_superuser,password\nhacker,true,x\n"
    for user in (_user("viewer", "view_user"), _user("staff", is_staff=True)):
        batch, errors = _upload(execute, user, "auth.User", rows)
        assert batch is None
        assert "not allowed to import" in errors[0]


def test_import_checks_create_and_update_separately(execute):
    existing = Category.objects.create(name="Old", description="")
    editor = _user("editor", "change_category", "view_category")

    result, _, _ = _import(
        execute, editor, "test_app.Category", "name,description\nNew,x\n"
    )
    assert result["ok"] is False
    assert "add_category" in result["issues"][0]["message"]
    assert not Category.objects.filter(name="New").exists()

    result, _, _ = _import(
        execute,
        editor,
        "test_app.Category",
        f"id,name,description\n{existing.pk},Renamed,x\n",
    )
    assert result["ok"] is True
    existing.refresh_from_db()
    assert existing.name == "Renamed"


def test_import_refuses_columns_the_user_may_not_write(execute):
    user = _user("buyer", "add_product")
    batch, _ = _upload(
        execute, user, "test_app.Product", "name,price,inventory_count\nA,5,1\n"
    )
    assert batch["batch"]["invalidRows"] == 1
    assert [issue["fieldPath"] for issue in batch["issues"]] == ["price"]


@pytest.mark.parametrize(
    "label, content, column",
    [
        ("test_app.Client", "name,email\nA,not-an-email\n", "email"),
        ("test_app.Client", f"name,email\n{'n' * 300},a@b.fr\n", "name"),
        ("test_app.ImportChoiceSample", "name,status\nA,bogus\n", "status"),
        (
            "auth.User",
            "username,password,is_active\nbob,x,peut-etre\n",
            "is_active",
        ),
        ("test_app.Post", "title,category\nA,999\n", "category"),
    ],
)
def test_import_reports_values_the_model_refuses(
    execute, admin, label, content, column
):
    batch, _ = _upload(execute, admin, label, content)
    assert batch["batch"]["invalidRows"] == 1
    assert column in [issue["fieldPath"] for issue in batch["issues"]]


def test_import_reads_french_files(execute, admin):
    result, _, _ = _import(
        execute,
        admin,
        "auth.User",
        "username;password;is_active\nmarie;secret;oui\npaul;secret;non\n",
    )
    assert result["ok"] is True
    marie = User.objects.get(username="marie")
    assert marie.is_active is True
    assert marie.check_password("secret")
    assert User.objects.get(username="paul").is_active is False


def test_committed_batch_cannot_be_committed_again(execute, admin):
    result, _, batch_id = _import(
        execute, admin, "test_app.Category", "name,description\nOnce,x\n"
    )
    assert result["ok"] is True
    patches = [{"rowNumber": 2, "editedValues": json.dumps({"name": "Once"})}]
    result, _ = _run(execute, admin, batch_id, "PATCH_ROWS", patches=patches)
    assert result["ok"] is False
    result, _ = _run(execute, admin, batch_id, "SIMULATE", "COMMIT")
    assert result["ok"] is False
    assert Category.objects.filter(name="Once").count() == 1


def test_correcting_a_row_clears_its_first_errors(execute, admin):
    batch, _ = _upload(execute, admin, "test_app.Client", "name,email\nA,bad\n")
    patches = [
        {
            "rowNumber": 2,
            "editedValues": json.dumps({"name": "A", "email": "a@example.com"}),
        }
    ]
    batch_id = batch["batch"]["id"]
    _run(execute, admin, batch_id, "PATCH_ROWS", patches=patches)
    result, _ = _run(execute, admin, batch_id, "VALIDATE", "SIMULATE", "COMMIT")
    assert result["ok"] is True
    assert Client.objects.filter(email="a@example.com").exists()


def test_users_list_only_batches_they_may_import(execute, admin):
    importer = _user("importer", "add_category")
    _upload(execute, admin, "test_app.Category", "name,description\nA,x\n")
    _upload(execute, importer, "test_app.Category", "name,description\nB,x\n")
    query = "{modelImportBatchPages{total}}"
    # Like opening one batch: only your own, and only for models you may import.
    for user, total in (
        (_user("nobody"), 0),
        (_user("other", "add_client"), 0),
        (importer, 1),
        (admin, 2),
    ):
        data, _ = execute(user, query)
        assert data["modelImportBatchPages"]["total"] == total


def test_import_query_count_does_not_grow_with_the_file(execute, admin):
    counts = []
    for size in (5, 100):
        rows = "".join(f"n{size}-{index},x\n" for index in range(size))
        with CaptureQueriesContext(connection) as queries:
            batch, _ = _upload(
                execute, admin, "test_app.Category", "name,description\n" + rows
            )
            _run(execute, admin, batch["batch"]["id"], "VALIDATE")
        counts.append(len(queries))
    assert counts[1] <= counts[0] + 2


# --- Reporting --------------------------------------------------------------


@pytest.fixture
def products():
    hardware = Category.objects.create(name="Hardware")
    return [
        Product.objects.create(
            name=f"p{stock}", price=price, inventory_count=stock, category=hardware
        )
        for stock, price in ((1, 10), (0, 100), (3, 1000))
    ]


def _dataset(code="sales", model="Product", **fields):
    return ReportingDataset.objects.create(
        code=code, title=code, source_app_label="test_app", source_model=model, **fields
    )


TOTAL = {"name": "total", "field": "price", "aggregation": "sum"}
BY_CATEGORY = [{"name": "category_name", "field": "category__name"}]
IN_STOCK = [{"field": "inventory_count", "lookup": "gt", "value": 0}]


def test_dataset_filters_apply_to_any_field(admin, products):
    context = SimpleNamespace(user=admin)
    dataset = _dataset(
        dimensions=BY_CATEGORY,
        metrics=[TOTAL, {**TOTAL, "name": "cheap", "filter": [
            {"field": "name", "lookup": "exact", "value": "p1"}]}],
        default_filters=IN_STOCK,
    )
    for result in (dataset.run_query(context=context), dataset.preview(context=context)):
        assert float(result["rows"][0]["total"]) == 1010
        assert float(result["rows"][0]["cheap"]) == 10

    dataset.default_filters = [{"field": "missing", "lookup": "exact", "value": 1}]
    with pytest.raises(ReportingError, match="missing"):
        dataset.run_query(context=context)


def test_query_cannot_rename_a_column_to_read_another_field(admin, products):
    dataset = _dataset(dimensions=BY_CATEGORY, metrics=[TOTAL])
    result = dataset.run_query(
        context=SimpleNamespace(user=admin),
        spec={
            "dimensions": [{"name": "category_name", "field": "name"}],
            "metrics": [{"name": "total", "field": "cost_price", "aggregation": "max"}],
        },
    )
    assert "refusee" in " ".join(result["warnings"])
    assert not any("p1" in str(row) for row in result["rows"])


def test_formula_problems_only_empty_one_cell(admin, products):
    dataset = _dataset(
        dimensions=[{"name": "name", "field": "name"}],
        metrics=[TOTAL, {"name": "qty", "field": "inventory_count", "aggregation": "sum"}],
        computed_fields=[
            {"name": "unit", "formula": "total / qty"},
            {"name": "half", "formula": "qty / 2", "stage": "query"},
            {"name": "ratio", "formula": "total / qty", "stage": "query"},
            {"name": "huge", "formula": "9 ** 9 ** 9"},
        ],
    )
    rows = {
        row["name"]: row
        for row in dataset.run_query(context=SimpleNamespace(user=admin))["rows"]
    }
    assert rows["p0"]["unit"] is None
    assert rows["p0"]["ratio"] is None
    assert float(rows["p1"]["unit"]) == 10
    assert rows["p1"]["half"] == 0.5
    assert rows["p1"]["huge"] is None


def test_metrics_on_different_relations_do_not_multiply(admin, products):
    for quantity in (1, 2, 3):
        OrderItem.objects.create(product=products[0], quantity=quantity, unit_price=1)
    hardware = products[0].category
    for title in ("a", "b"):
        post = Post.objects.create(title=title, category=hardware)
        Comment.objects.create(post=post, content="x")
    context = SimpleNamespace(user=admin)

    result = _dataset(
        dimensions=BY_CATEGORY,
        metrics=[
            TOTAL,
            {"name": "lines", "field": "order_items__id", "aggregation": "count"},
            {"name": "orders", "field": "order_items__id", "aggregation": "distinct_count"},
            {"name": "units", "field": "order_items__quantity", "aggregation": "avg"},
        ],
    ).run_query(context=context)
    row = result["rows"][0]
    assert (float(row["total"]), row["lines"], row["orders"]) == (1110, 3, 3)
    assert float(row["units"]) == 2
    assert result["warnings"] == []

    row = _dataset(
        code="categories",
        model="Category",
        dimensions=[{"name": "name", "field": "name"}],
        metrics=[
            {"name": "posts", "field": "posts__id", "aggregation": "count"},
            {"name": "value", "field": "products__price", "aggregation": "sum"},
        ],
        metadata={"allowed_fields": ["products__inventory_count"]},
    ).run_query(
        context=context,
        spec={"filters": [
            {"field": "products__inventory_count", "lookup": "gt", "value": 0}]},
    )["rows"][0]
    assert (row["posts"], float(row["value"])) == (2, 1010)


def test_python_source_runs_only_listed_functions(admin):
    dataset = _dataset(
        source_kind="python", metadata={"callable": "test_app.models.sample_rows"}
    )
    context = SimpleNamespace(user=admin)
    with pytest.raises(ReportingError, match="non autorise"):
        dataset.run_query(context=context)

    path = "rail_django.extensions.reporting.utils._to_filter_list"
    dataset.metadata = {"callable": path, "callable_kwargs": {"raw_filters": []}}
    with override_settings(RAIL_DJANGO_REPORTING={"python_callables": [path]}):
        assert dataset.run_query(context=context)["rows"] == []


def test_report_roles_inherit_upwards():
    from rail_django.extensions.reporting.security import _reporting_roles

    roles = _reporting_roles()
    with patch.object(role_manager, "_roles_cache", dict(roles)), patch.object(
        role_manager,
        "_role_hierarchy",
        {name: role.parent_roles for name, role in roles.items()},
    ):
        inherited = {
            name: set(role.permissions) | role_manager._get_inherited_permissions(name)
            for name, role in roles.items()
        }
    assert inherited["reporting_viewer"] < inherited["reporting_author"]
    assert inherited["reporting_author"] < inherited["reporting_admin"]
    assert "rail_django.delete_reportingdataset" not in inherited["reporting_author"]


# --- Files, webhooks, tables, queries and tasks -----------------------------


@override_settings(ROOT_URLCONF="rail_django.urls")
def test_media_without_a_readable_record_is_refused(tmp_path, admin):
    (tmp_path / "rail_exports").mkdir()
    (tmp_path / "rail_exports" / "salaries.csv").write_text("secret")
    (tmp_path / "page.html").write_text("<script>1</script>")
    client = HttpClient()
    with override_settings(MEDIA_ROOT=str(tmp_path)):
        client.force_login(_user("nobody"))
        assert client.get("/api/v1/media/rail_exports/salaries.csv").status_code == 404
        client.force_login(admin)
        response = client.get("/api/v1/media/page.html")
    assert response.status_code == 200
    assert response["Content-Disposition"].startswith("attachment")
    assert response["X-Content-Type-Options"] == "nosniff"
    response.close()


def test_webhooks_describe_the_record_at_the_time_of_the_event():
    from rail_django.webhooks import signals

    sent = []

    def record(instance, event, update_fields=None):
        sent.append((event, instance.pk, instance.name))

    with patch.object(signals, "dispatch_model_event", record), patch.object(
        signals, "webhooks_enabled", return_value=True
    ):
        with TestCase.captureOnCommitCallbacks(execute=True), transaction.atomic():
            category = Category(name="one")
            category.save()
            signals._handle_post_save(Category, category, created=True)
            pk = category.pk
            category.name = "two"
            signals._handle_post_save(Category, category, created=False)
            signals._handle_post_delete(Category, category)
            category.delete()

    events = [entry for entry in sent if entry[1] == pk]
    assert ("created", pk, "one") in events
    assert ("updated", pk, "two") in events
    assert ("deleted", pk, "two") in events
    assert all(entry[1] is not None for entry in sent)


def test_allowlist_blocks_queries_sent_without_a_hash():
    from rail_django.extensions.persisted_queries import (
        _hash_query,
        resolve_persisted_query,
    )

    allowed = "{ ping }"
    with override_rail_settings(
        global_settings={
            "persisted_query_settings": {
                "enabled": True,
                "enforce_allowlist": True,
                "allowlist": {_hash_query(allowed, "sha256"): allowed},
            }
        }
    ):
        assert resolve_persisted_query({"query": "{ other }"}).has_error()
        assert resolve_persisted_query({"query": allowed}).query == allowed


def test_table_filters_keep_their_text_and_skip_masked_fields(admin):
    from rail_django.extensions.table.services.data_resolver import resolve_table_rows

    Product.objects.create(name="A < B", price=5)
    Product.objects.create(name="C", price=50)
    info = SimpleNamespace(
        context=SimpleNamespace(user=_user("reader", "view_product"), schema_name=SCHEMA)
    )
    table = {"app": "test_app", "model": "Product"}
    rows = resolve_table_rows({**table, "where": {"name": "A < B"}}, info=info)
    assert [row["name"] for row in rows["items"]] == ["A < B"]
    guess = resolve_table_rows({**table, "where": {"price__gt": 10}}, info=info)
    assert len(guess["items"]) == 2


@override_settings(TABLE_V3_ENABLE_MUTATIONS=True)
def test_table_bulk_edit_is_all_or_nothing(admin):
    from rail_django.extensions.table.services.bulk_edit import apply_bulk_edit

    clients = [
        Client.objects.create(name=name, email=f"{name}@example.com") for name in "ab"
    ]
    result = apply_bulk_edit(
        "test_app",
        "Client",
        [client.pk for client in clients],
        {"email": "same@example.com"},
        user=admin,
    )
    assert result["ok"] is False
    assert not Client.objects.filter(email="same@example.com").exists()


def test_background_tasks_do_not_store_login_tokens():
    from rail_django.extensions.tasks.utils import _snapshot_context

    context = SimpleNamespace(
        user=None, headers={"Authorization": "Bearer x", "Cookie": "y", "X-Tenant": "1"}
    )
    snapshot = _snapshot_context(SimpleNamespace(context=context), SCHEMA, True)
    assert snapshot["headers"] == {"X-Tenant": "1"}


def test_spreadsheet_dates_can_be_stored():
    from rail_django.extensions.importing.services.file_parser import _plain_cell

    assert _plain_cell(datetime.datetime(2026, 1, 31)) == "2026-01-31"
    assert _plain_cell(datetime.datetime(2026, 1, 31, 8, 5)) == "2026-01-31T08:05:00"
    assert _plain_cell(12.5) == 12.5
