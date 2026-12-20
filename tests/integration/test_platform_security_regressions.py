"""Security holes and features that did not work, found by the third December 2026 audit."""

import csv
import io
import json
import os
import re
import time
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser, Permission
from django.core.cache import cache
from django.test import Client as HttpClient
from django.test import RequestFactory
from django.utils import timezone

import rail_django.security.events.bus as event_bus
from rail_django.core.middleware import get_middleware_stack
from rail_django.core.registry import schema_registry
from rail_django.extensions.audit.models import get_audit_event_model
from rail_django.testing import build_schema, override_rail_settings
from test_app.models import Category, Product

pytestmark = [pytest.mark.django_db, pytest.mark.integration]

User = get_user_model()
SCHEMA = "platform_security"
MARKUP = "</script><script>alert(1)</script>"


@pytest.fixture(autouse=True)
def stored_events(settings, db):
    """Write audit events to the database before the request returns."""
    settings.SECURITY_EVENT_ASYNC = False
    settings.AUDIT_STORE_IN_DATABASE = True
    settings.ALLOWED_HOSTS = ["*"]
    # Same order as achat: the session exists when the event is built.
    settings.MIDDLEWARE = [
        *(m for m in settings.MIDDLEWARE if "SecurityContext" not in m),
        "rail_django.middleware.GraphQLAuthenticationMiddleware",
    ]
    previous, event_bus._event_bus = event_bus._event_bus, None
    cache.clear()
    # Other tests' events can still be written by the background worker.
    get_audit_event_model().objects.all().delete()
    yield
    event_bus._event_bus = previous


def _user(name, *codenames, **fields):
    user = User.objects.create_user(name, password="x", **fields)
    user.user_permissions.set(Permission.objects.filter(codename__in=codenames))
    return User.objects.get(pk=user.pk)


def _client(user):
    client = HttpClient()
    client.force_login(user)
    return client


def _run(schema, user, query, name=SCHEMA, **variables):
    request = RequestFactory().post("/graphql/")
    request.user, request.schema_name = user, name
    return schema.execute(
        query,
        variable_values=variables,
        context_value=request,
        middleware=get_middleware_stack(name),
    )


def _schema(**settings):
    return build_schema(schema_name=SCHEMA, apps=["test_app", "auth"], **settings).schema


def _event(**fields):
    return get_audit_event_model().objects.create(
        **{"event_type": "auth.login.failure", "severity": "warning",
           "timestamp": timezone.now(), "success": False, **fields}
    )


# --- 1. admin pages ---------------------------------------------------------------


def test_logged_request_cannot_run_a_script_in_the_control_center():
    HttpClient().post(
        f"/graphql/{MARKUP}",
        "{}",
        content_type="application/json",
        HTTP_AUTHORIZATION="Bearer bad",
    )
    assert get_audit_event_model().objects.filter(request_path__contains="<script>").exists()
    page = _client(User.objects.create_superuser("root", password="x")).get(
        "/control-center/audit/"
    )
    assert page.status_code == 200
    assert MARKUP not in page.content.decode()


@pytest.mark.parametrize(
    "template", ["audit_dashboard.html", "log_viewer.html", "health_dashboard.html"]
)
def test_dashboards_escape_every_stored_value_they_show(template):
    from django.template.loader import get_template

    source = get_template(template).template.source
    raw = re.findall(
        r"\$\{\s*(?:\(?e\.|i\.|line\}|component\.)[^}]*\}", source
    )
    shown = [part for part in raw if "===" not in part and "escapeHtml(" not in part]
    assert shown == []


def test_audit_dashboard_counts_filters_and_exports():
    _event(username="=cmd", client_ip="10.0.0.1")
    _event(event_type="auth.login.success", severity="info", success=True)
    client = _client(_user("staff", is_staff=True))

    stats = client.get("/audit/stats/").json()
    assert stats["by_success"] == {"successful": 1, "failed": 1}
    report = client.get("/audit/security-report/").json()
    assert (report["failed_logins"], report["successful_logins"]) == (1, 1)
    assert report["top_failed_ips"] == [{"client_ip": "10.0.0.1", "count": 1}]

    export = client.get("/audit/export/?success=false")
    rows = list(csv.DictReader(io.StringIO(b"".join(export.streaming_content).decode())))
    assert [row["username"] for row in rows] == ["'=cmd"]
    # user_id is stored as text (UUID keys work): an unknown id just matches nothing.
    unknown = client.get("/audit/export/?user_id=x")
    assert unknown.status_code == 200
    assert len(b"".join(unknown.streaming_content).decode().splitlines()) == 1
    assert _client(_user("plain")).get("/audit/export/").status_code == 403


# --- 2. templates -----------------------------------------------------------------


@pytest.fixture
def hidden_category():
    """A category its own ``retrieve`` resolver does not show to ordinary users."""
    from rail_django.core.meta import get_model_graphql_meta

    meta = get_model_graphql_meta(Category)
    seen = Category.objects.create(name="seen")
    hidden = Category.objects.create(name="hidden")

    def visible(queryset, info, **kwargs):
        # Real resolvers read these too, whoever calls them.
        assert info.field_name is not None and info.variable_values is not None
        user = info.context.user
        return queryset if user.is_superuser else queryset.filter(name="seen")

    with patch.object(type(meta), "has_custom_resolver", lambda self, name: True), patch.object(
        type(meta), "apply_custom_resolver", lambda self, name, qs, info, **kw: visible(qs, info)
    ):
        yield seen, hidden


def test_pdf_and_excel_files_follow_the_visibility_of_the_record(hidden_category):
    from rail_django.extensions.excel import ExcelTemplateView
    from rail_django.extensions.excel.config import ExcelTemplateDefinition
    from rail_django.extensions.excel.exporter import excel_template_registry
    from rail_django.extensions.templating import views as pdf_views
    from rail_django.extensions.templating.registry import (
        TemplateDefinition,
        template_registry,
    )

    seen, hidden = hidden_category
    common = dict(
        model=Category, method_name="__str__", title="t", config={}, roles=(),
        permissions=(), guard=None, require_authentication=True,
        allow_client_data=False, client_data_fields=[], client_data_schema=[],
        url_path="cat", source="model",
    )

    def definition(cls):
        return cls(**{name: common.get(name) for name in cls.__dataclass_fields__})

    user = _user("reader", "view_category")
    with patch.object(template_registry, "get", lambda path: definition(TemplateDefinition)), patch.object(
        excel_template_registry, "get", lambda path: definition(ExcelTemplateDefinition)
    ), patch.object(pdf_views, "get_pdf_renderer"), patch.object(
        pdf_views.PdfTemplateView, "_render_pdf", lambda *a, **k: b"%PDF"
    ), patch.object(
        pdf_views.PdfTemplateView, "_render_merged_pdf", lambda *a, **k: b"%PDF"
    ), patch("rail_django.extensions.excel.views.render_excel", lambda *a, **k: b"xlsx"):
        def pdf(who, pk, query=""):
            request = RequestFactory().get(f"/{query}")
            request.user = who
            return pdf_views.PdfTemplateView.as_view()(
                request, template_path="cat", pk=str(pk)
            ).status_code

        def excel(who, pk):
            request = RequestFactory().get(f"/?pk={pk}")
            request.user = who
            return ExcelTemplateView.as_view()(request, template_path="cat").status_code

        root = User.objects.create_superuser("root", password="x")
        assert [pdf(user, seen.pk), excel(user, seen.pk)] == [200, 200]
        assert [pdf(user, hidden.pk), excel(user, hidden.pk)] == [404, 404]
        assert [pdf(root, hidden.pk), excel(root, hidden.pk)] == [200, 200]
        assert pdf(user, seen.pk, f"?merge_pks={hidden.pk}") == 404
        assert pdf(user, "not-a-number") == 400
        # Without a rule of its own, a template needs the permission to read the model.
        assert [pdf(_user("stranger"), seen.pk), excel(_user("other"), seen.pk)] == [403, 403]


# --- 3. schema API ----------------------------------------------------------------


def test_staff_cannot_change_schema_settings():
    body = json.dumps({"settings": {"schema_settings": {"authentication_required": False}}})
    client = _client(_user("staff", is_staff=True))
    schema_registry.discover_schemas()
    before = schema_registry.get_schema("gql") and schema_registry.get_schema("gql").settings
    for method, path in (
        ("put", "/api/v1/schemas/gql/"),
        ("delete", "/api/v1/schemas/gql/"),
        ("post", "/api/v1/schemas/"),
        ("post", "/api/v1/management/"),
    ):
        response = getattr(client, method)(path, body, content_type="application/json")
        assert response.status_code == 403, (method, path)
    if before is not None:
        assert schema_registry.get_schema("gql").settings == before
    assert client.get("/api/v1/schemas/?format=detailed").status_code == 200
    plain = _client(_user("plain"))
    assert plain.get("/api/v1/schemas/?format=detailed").status_code == 403


# --- 4. sessions in the audit trail -----------------------------------------------


def test_audit_trail_never_holds_a_usable_session_key():
    root = HttpClient()
    User.objects.create_superuser("root", password="x")
    root.login(username="root", password="x")
    key = root.session.session_key
    root.get("/api/v1/schemas/")

    events = list(get_audit_event_model().objects.all())
    assert events and any(event.session_id for event in events)
    assert key not in {event.session_id for event in events}
    detail = _client(_user("staff", is_staff=True)).get(f"/audit/event/{events[0].pk}/")
    assert "session_id" not in detail.json()["event"]


def test_migration_hashes_the_session_keys_already_stored():
    import hashlib
    import importlib

    from django.apps import apps
    from django.db import connection

    migration = importlib.import_module("rail_django.migrations.0011_hash_audit_session_ids")
    old, new = _event(session_id="a" * 32), _event(session_id="b" * 64)
    migration.hash_session_ids(apps, SimpleNamespace(connection=connection))
    old.refresh_from_db()
    new.refresh_from_db()
    assert old.session_id == hashlib.sha256(b"a" * 32).hexdigest()
    assert new.session_id == "b" * 64


# --- 5. fragments -----------------------------------------------------------------


def test_nested_fragments_do_not_double_the_work_per_level():
    levels = 40
    fragments = " ".join(
        f"fragment F{i} on CategoryType{{...F{i + 1} ...F{i + 1}}}" for i in range(levels)
    )
    query = f"{{categoryList{{...F0}}}} {fragments} fragment F{levels} on CategoryType{{id}}"
    root = User.objects.create_superuser("root", password="x")
    Category.objects.create(name="a")
    started = time.perf_counter()
    _run(_schema(), root, query)
    assert time.perf_counter() - started < 10


def test_query_measures_count_fragments_like_plain_fields():
    from graphql import parse

    from rail_django.extensions.optimization.analyzer import QueryAnalyzer
    from rail_django.extensions.optimization.config import QueryOptimizationConfig

    def measure(source):
        document = parse(source)
        fragments = {d.name.value: d for d in document.definitions[1:]}
        info = SimpleNamespace(
            field_nodes=document.definitions[0].selection_set.selections,
            fragments=fragments, variable_values={},
        )
        analyzer = QueryAnalyzer(QueryOptimizationConfig())
        return (
            analyzer._calculate_depth_and_complexity(info),
            analyzer._extract_requested_fields(info),
        )

    plain = measure("{a{b{c d} e{c d}}}")
    assert plain == measure("{a{b{...F} e{...F}}} fragment F on T{c d}")
    assert plain[0] == (2, 2 + 3 + 3 + 2 + 3 + 3)


# --- 6. registration --------------------------------------------------------------


def test_registration_is_closed_unless_enabled():
    assert "register" not in _schema().graphql_schema.mutation_type.fields
    with override_rail_settings(global_settings={"schema_settings": {"enable_registration": True}}):
        assert "register" in _schema().graphql_schema.mutation_type.fields


# --- 7. permissions ---------------------------------------------------------------


def test_my_permissions_reports_what_the_api_allows():
    schema = _schema()
    query = '{myPermissions(modelName:"test_app.Category"){canCreate canRead canUpdate canDelete canList}}'

    def rights(user):
        return list(_run(schema, user, query).data["myPermissions"][0].values())

    assert rights(_user("none")) == [False] * 5
    assert rights(_user("reader", "view_category")) == [False, True, False, False, True]
    assert rights(User.objects.create_superuser("root", password="x")) == [True] * 5


def test_guard_condition_counts_as_met_until_a_record_is_known():
    from rail_django.core.meta import get_model_graphql_meta
    from rail_django.core.meta.config import OperationGuardConfig as OperationGuard
    from rail_django.extensions.permissions import OperationType, permission_manager

    def check(guard, **kwargs):
        with patch.object(
            get_model_graphql_meta(Category), "_operation_guards", {"update": guard}
        ):
            return permission_manager.check_operation_permission(
                user, "test_app.category", OperationType.UPDATE, **kwargs
            ).allowed

    user, record = _user("u"), Category.objects.create(name="a")
    owner_only = OperationGuard(name="update", condition=lambda instance=None, **_: False)
    assert check(owner_only) is True
    assert check(owner_only, obj=record) is False
    assert check(
        OperationGuard(
            name="update", roles=["boss"], condition=lambda **_: True, match="all"
        )
    ) is False


# --- 8. user text -----------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "Tuyau <DN50 et raccord> acier",
        "Prix <PMP et >10",
        "L'eau & le \"gaz\"",
        "option onduleur=3",
        "Cours de javascript: les bases",
        "long " * 3000 + "fin",
    ],
)
def test_text_is_stored_as_typed(text):
    from rail_django.security.validation import InputValidator

    cleaned = InputValidator().validate_input(None, {"name": text})
    assert cleaned["name"] == text.strip()


@pytest.mark.parametrize(
    "text",
    ["<script>x</script>", '<img src="x" onerror=alert(1)>', "javascript:alert(1)", "1 OR 1=1"],
)
def test_unmistakable_attacks_are_still_refused(text):
    from rail_django.security.validation import InputValidator

    assert InputValidator().validate_payload({"name": text}).has_failures()


@pytest.mark.parametrize("password", ["Abc<bx>def1", " Abcdef12 ", "Abc<script>1"])
def test_any_password_can_log_in(password):
    User.objects.create_user("pw", password=password)
    result = _run(
        _schema(),
        AnonymousUser(),
        "mutation($p:String!){login(username:\"pw\",password:$p){ok errors}}",
        p=password,
    )
    assert result.data["login"]["ok"] is True, (result.data, result.errors)


# --- 14. job files ----------------------------------------------------------------


def test_expired_job_files_are_removed_by_the_next_job(tmp_path):
    from rail_django.extensions.async_jobs import remove_expired_job_files

    old, fresh, other = (
        tmp_path / f"{uuid.uuid4()}.csv", tmp_path / f"{uuid.uuid4()}.csv", tmp_path / "keep.csv"
    )
    for path in (old, fresh, other):
        path.write_text("x")
    for path in (old, other):
        os.utime(path, (time.time() - 7200,) * 2)
    remove_expired_job_files(tmp_path, 3600)
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted([fresh.name, "keep.csv"])


def test_pdf_job_that_cannot_build_its_data_ends_as_failed(tmp_path):
    import rail_django.extensions.templating.jobs as jobs

    def broken(request, pk):
        raise RuntimeError("no data")

    template = SimpleNamespace(
        model=None, source="function", handler=broken, config={}, content_template="x",
        header_template=None, footer_template=None, url_path="f", title="f", method_name=None,
    )
    jobs._set_pdf_job("J", {"id": "J", "status": "pending", "owner_id": None}, timeout=99)
    jobs._PDF_JOB_CACHE.set_payload("J", {"template_path": "f", "pk": "1"}, timeout=99)
    with patch.object(jobs.template_registry, "get", lambda path: template):
        jobs._run_pdf_job("J")
    assert jobs._get_pdf_job("J")["status"] == "failed"


def test_audit_cleanup_uses_the_retention_setting(settings):
    from datetime import timedelta

    from django.core.management import call_command

    settings.AUDIT_RETENTION_DAYS = 10
    _event(timestamp=timezone.now() - timedelta(days=11))
    kept = _event(timestamp=timezone.now() - timedelta(days=9))
    call_command("audit_management", "cleanup", stdout=io.StringIO())
    assert list(get_audit_event_model().objects.values_list("pk", flat=True)) == [kept.pk]


# --- 9. query limits --------------------------------------------------------------


def _limits(**performance):
    return override_rail_settings(global_settings={"performance_settings": performance})


def test_depth_limit_applies_without_listing_queries():
    from rail_django.core.middleware.stack import clear_middleware_cache

    Product.objects.create(
        name="p", price=1, category=Category.objects.create(name="c")
    )
    root = User.objects.create_superuser("root", password="x")
    with _limits(max_query_depth=4), patch.dict(
        "rail_django.core.performance._analyzer_by_schema", clear=True
    ):
        clear_middleware_cache()
        schema = _schema()
        assert not _run(schema, root, "{productList{id category{name}}}").errors
        deep = "{productList{category{products{category{products{id}}}}}}"
        assert "validation failed" in _run(schema, root, deep).errors[0].message
    clear_middleware_cache()


def test_slow_query_is_stopped_and_mutations_are_not():
    import graphene

    from rail_django.core.execution import RailExecutionContext

    class Query(graphene.ObjectType):
        rows = graphene.List(graphene.Int)
        slow = graphene.String()

        def resolve_slow(self, info):
            time.sleep(0.2)
            return "done"

    class Save(graphene.Mutation):
        ok = graphene.Boolean()

        def mutate(self, info):
            time.sleep(0.2)
            return Save(ok=True)

    schema = graphene.Schema(
        query=Query, mutation=type("M", (graphene.ObjectType,), {"save": Save.Field()})
    )

    def execute(query):
        return schema.execute(
            query,
            context_value=RequestFactory().get("/"),
            execution_context_class=RailExecutionContext,
        )

    with _limits(query_timeout=0.1):
        stopped = execute("{a:slow b:slow}")
        assert stopped.data is None
        assert [e.extensions["code"] for e in stopped.errors] == ["QUERY_TIMEOUT"]
        assert execute("mutation{save{ok}}").data == {"save": {"ok": True}}
    assert execute("{a:slow b:slow}").data == {"a": "done", "b": "done"}


# --- 10. error messages -----------------------------------------------------------


def test_internal_error_text_stays_in_the_log(settings):
    from django.core.exceptions import ValidationError
    from django.db import OperationalError
    from graphql import GraphQLError

    from rail_django.core.errors import format_graphql_error

    settings.DEBUG = False

    def message(cause):
        return format_graphql_error(GraphQLError(str(cause), original_error=cause))["message"]

    secret = "could not connect to host=10.0.0.5 user=dbadmin"
    for cause in (OperationalError(secret), RuntimeError(secret), ConnectionError(secret)):
        assert message(cause) == "Internal server error"
    assert message(PermissionError(13, "denied", "/srv/keys")) == "Internal server error"
    assert message(PermissionError("Rate limit exceeded")) == "Rate limit exceeded"
    assert "Date invalide" in message(ValidationError("Date invalide"))
    assert message(ValueError("Quantité négative")) == "Quantité négative"
    assert format_graphql_error(GraphQLError("Unknown field"))["message"] == "Unknown field"
    with override_rail_settings(global_settings={"error_handling": {"enable_detailed_errors": True}}):
        assert message(RuntimeError(secret)) == secret


def test_duplicate_value_error_names_the_field():
    from django.db import IntegrityError

    from rail_django.generators.mutations.errors import build_integrity_errors

    for text in (
        "UNIQUE constraint failed: auth_user.username",
        'duplicate key value violates unique constraint "x"\nDETAIL:  Key (username)=(a) already exists.',
    ):
        assert [e.field for e in build_integrity_errors(User, IntegrityError(text))] == ["username"]


# --- 11. webhooks -----------------------------------------------------------------


def test_webhooks_never_send_sessions_by_default():
    from django.contrib.sessions.models import Session

    from rail_django.webhooks.config import WebhookEndpoint, WebhookSettings
    from rail_django.webhooks.dispatcher import _build_payload, _endpoint_allows_model

    session = Session(session_key="k" * 32, session_data="d", expire_date=timezone.now())
    endpoint = WebhookEndpoint(name="a", url="https://example.com")
    assert _endpoint_allows_model(Category(name="a"), WebhookSettings(), endpoint)
    assert not _endpoint_allows_model(session, WebhookSettings(), endpoint)
    assert not _endpoint_allows_model(get_audit_event_model()(), WebhookSettings(), endpoint)
    listed = WebhookEndpoint(name="a", url="https://example.com", include_models=["sessions.session"])
    assert _endpoint_allows_model(session, WebhookSettings(), listed)
    data = _build_payload(session, "created", WebhookSettings())["data"]
    assert "k" * 32 not in data.values()


# --- 12. blocking -----------------------------------------------------------------


class _Counters:
    """In-memory stand-in for the Redis counters."""

    def __init__(self):
        self.counts, self.blocked = {}, set()

    def is_blocked(self, key):
        return key in self.blocked

    def increment_counter(self, key, window_seconds=300, max_entries=1000):
        self.counts[key] = self.counts.get(key, 0) + 1
        return self.counts[key], False

    def block(self, key, duration_seconds=3600):
        self.blocked.add(key)


@pytest.mark.parametrize(
    "proxies,headers,blocked",
    [
        # Known proxy: the attacker alone is blocked.
        (["172.18.0.2"], {"HTTP_X_FORWARDED_FOR": "6.6.6.6"}, {"ip:6.6.6.6"}),
        # Unknown proxy: nobody can be told apart, nobody is blocked.
        ([], {"HTTP_X_FORWARDED_FOR": "6.6.6.6"}, set()),
        # No proxy.
        ([], {}, {"ip:172.18.0.2"}),
    ],
)
def test_failed_logins_block_the_attacker_only(settings, proxies, headers, blocked):
    from rail_django.security import security
    from rail_django.security.anomaly.detector import AnomalyDetector

    settings.RAIL_DJANGO_TRUSTED_PROXIES = proxies
    detector = AnomalyDetector(_Counters())
    request = RequestFactory().post("/graphql/", REMOTE_ADDR="172.18.0.2", **headers)
    request.user = AnonymousUser()
    with patch(
        "rail_django.security.anomaly.detector.get_anomaly_detector", lambda: detector
    ):
        for index in range(12):
            security.auth_failure(request, username=f"n{index}")
    assert detector.backend.blocked == blocked


def test_login_failure_is_recorded_when_the_counter_is_down():
    from rail_django.security import security

    def down():
        raise ConnectionError("redis")

    request = RequestFactory().post("/graphql/")
    request.user = AnonymousUser()
    with patch("rail_django.security.anomaly.detector.get_anomaly_detector", down):
        assert security.auth_failure(request, username="a").detected is False
    assert get_audit_event_model().objects.filter(event_type="auth.login.failure").exists()


# --- 15. subscriptions ------------------------------------------------------------


@pytest.fixture
def subscriptions():
    """Return ``publish(user, query, instance, event)`` on a schema with subscriptions."""
    from rail_django.extensions.subscriptions.broadcaster import _snapshot_instance
    from rail_django.extensions.subscriptions.registry import clear_subscription_registry

    with override_rail_settings(
        global_settings={
            "subscription_settings": {
                "enable_subscriptions": True, "discover_models": True, "enable_filters": True,
            }
        }
    ):
        schema = _schema()

        def publish(user, query, instance, deleted=False):
            request = RequestFactory().post("/graphql/")
            request.user, request.schema_name = user, SCHEMA
            request.is_publication, request.is_subscription = True, False
            payload = {
                "pk": str(instance.pk), "snapshot": _snapshot_instance(instance),
                "timestamp": timezone.now().isoformat(), "deleted": deleted,
            }
            result = schema.execute(
                query, context_value=request, root_value=payload,
                middleware=get_middleware_stack(SCHEMA),
            )
            assert not result.errors, result.errors
            return next(iter(result.data.values()))

        yield publish
    clear_subscription_registry()


def test_user_with_view_permission_receives_events(subscriptions):
    category = Category.objects.create(name="hello")
    query = "subscription{categoryCreated{id node{name}}}"
    received = subscriptions(_user("viewer", "view_category"), query, category)
    assert received == {"id": str(category.pk), "node": {"name": "hello"}}
    assert subscriptions(_user("stranger"), query, category) is None


def test_events_follow_the_visibility_of_the_record(subscriptions, hidden_category):
    seen, hidden = hidden_category
    viewer, root = _user("viewer", "view_category"), User.objects.create_superuser("root")
    query = "subscription{categoryUpdated{id}}"
    assert subscriptions(viewer, query, seen)
    assert subscriptions(viewer, query, hidden) is None
    assert subscriptions(root, query, hidden)
    gone = "subscription{categoryDeleted{id}}"
    assert subscriptions(viewer, gone, hidden, deleted=True) is None
    assert subscriptions(root, gone, hidden, deleted=True)


@pytest.mark.parametrize(
    "filters,expected",
    [
        ('{name:{icontains:"HEL"}}', True),
        ('{name:{eq:"other"}}', False),
        ('{name:{neq:"other"}}', True),
        ('{id:{eq:%(pk)s}}', True),
        ('{id:{in:[%(pk)s]}}', True),
        ('{OR:[{name:{eq:"x"}},{name:{eq:"hello"}}]}', True),
        ('{NOT:{name:{eq:"hello"}}}', False),
    ],
)
def test_filters_match_deleted_records(subscriptions, filters, expected):
    category = Category.objects.create(name="hello")
    root = User.objects.create_superuser("root", password="x")
    filters = filters % {"pk": category.pk} if "%(" in filters else filters
    received = subscriptions(
        root, "subscription{categoryDeleted(filters:%s){id}}" % filters, category, deleted=True
    )
    assert bool(received) is expected


def test_filters_on_a_relation_match_deleted_records(subscriptions):
    product = Product.objects.create(
        name="p", price=5, category=Category.objects.create(name="tubes")
    )
    root = User.objects.create_superuser("root", password="x")
    for filters, expected in (
        ('{categoryRel:{name:{eq:"tubes"}}}', True),
        ('{categoryRel:{name:{eq:"other"}}}', False),
        ("{price:{gte:5}}", True),
        ("{price:{between:[1,4]}}", False),
    ):
        received = subscriptions(
            root, "subscription{productDeleted(filters:%s){id}}" % filters, product, deleted=True
        )
        assert bool(received) is expected, filters


# --- 16. tasks --------------------------------------------------------------------


def test_failed_task_runs_once_and_keeps_text_as_typed():
    import graphene

    from rail_django.extensions.tasks import TaskExecution, task_mutation

    runs = []

    @task_mutation(name="pay")
    def pay(info, note: str):
        runs.append(note)
        raise ValueError("boom after work")

    mutation = type("Mutations", (graphene.ObjectType,), {"pay_it": pay})
    query = type("Query", (graphene.ObjectType,), {"a": graphene.String()})
    schema = graphene.Schema(query=query, mutation=mutation)
    with override_rail_settings(
        global_settings={"task_settings": {"enabled": True, "backend": "sync"}}
    ):
        _run(schema, _user("u"), 'mutation{payIt(note:"[1]"){status}}')
    assert runs == ["[1]"]
    assert TaskExecution.objects.get().status == "FAILED"


def test_task_subscription_reports_to_the_owner_only():
    import graphene

    from rail_django.extensions.tasks import TaskExecution, get_task_subscription_field

    with override_rail_settings(global_settings={"task_settings": {"enabled": True}}):
        query = type("Query", (graphene.ObjectType,), {"a": graphene.String()})
        subscription = type(
            "Subscription",
            (graphene.ObjectType,),
            {"task_updated": get_task_subscription_field(SCHEMA)},
        )
        schema = graphene.Schema(query=query, subscription=subscription)
        owner = _user("owner")
        task = TaskExecution.objects.create(name="t", owner_id=str(owner.pk), progress=40)

        def execute(user, publication):
            request = RequestFactory().post("/graphql/")
            request.user, request.schema_name = user, SCHEMA
            request.is_publication = publication
            request.is_subscription = not publication
            request.subscription_groups = set()
            result = schema.execute(
                'subscription{taskUpdated(taskId:"%s"){progress}}' % task.pk,
                context_value=request, root_value={},
            )
            return result, request.subscription_groups

        assert len(execute(owner, False)[1]) == 1
        assert execute(owner, True)[0].data == {"taskUpdated": {"progress": 40}}
        assert execute(_user("stranger"), True)[0].data == {"taskUpdated": None}
        assert execute(_user("intruder"), False)[0].errors


# --- 17 and 18. features that did nothing -------------------------------------------


def test_unsupported_tenant_mode_is_refused():
    from django.core.exceptions import ImproperlyConfigured

    from rail_django.extensions.multitenancy import apply_tenant_queryset
    from tests.models import TenantProject

    request = RequestFactory().get("/")
    request.user = _user("t")
    with override_rail_settings(
        global_settings={"multitenancy_settings": {
            "enabled": True, "isolation_mode": "schema", "default_tenant_field": "tenant",
        }}
    ), pytest.raises(ImproperlyConfigured):
        apply_tenant_queryset(
            TenantProject.objects.all(), SimpleNamespace(context=request), TenantProject
        )


def test_broken_deny_policy_refuses_and_broken_allow_does_not_grant():
    from rail_django.security.policies import (
        AccessPolicy, PolicyContext, PolicyEffect, PolicyManager,
    )

    def broken(context):
        raise AttributeError("owner")

    manager = PolicyManager()
    context = PolicyContext(user=_user("z"), permission="a.b")
    manager.register_policy(AccessPolicy("broken-allow", PolicyEffect.ALLOW, priority=5, condition=broken))
    assert manager.evaluate(context) is None
    manager.register_policy(AccessPolicy("allow", PolicyEffect.ALLOW, priority=1))
    assert manager.evaluate(context).allowed is True
    manager.register_policy(AccessPolicy("deny", PolicyEffect.DENY, priority=9, condition=broken))
    assert manager.evaluate(context).allowed is False


def test_monitoring_plugins_start_and_close_their_spans():
    from rail_django.extensions.observability import (
        OpenTelemetryIntegrationPlugin, SentryIntegrationPlugin,
    )

    assert SentryIntegrationPlugin({}).get_name() == "sentry"
    plugin, open_spans = OpenTelemetryIntegrationPlugin({}), []

    class Span:
        def set_attribute(self, *args): pass
        def end(self): open_spans.remove(self)

    class Tracer:
        def start_span(self, name):
            open_spans.append(Span())
            return open_spans[-1]

    plugin._tracer, context = Tracer(), {}
    fields = [SimpleNamespace(path=object(), field_name=name) for name in "ab"]
    for info in fields:
        plugin.before_operation("s", "query", None, info, context)
    for info in fields:
        plugin.after_operation("s", "query", None, info, None, None, context)
    assert open_spans == []


def test_middleware_settings_can_differ_per_schema():
    from rail_django.core.middleware.base import MiddlewareSettings

    with override_rail_settings(
        schema_settings={SCHEMA: {"middleware_settings": {"performance_threshold_ms": 5}}}
    ):
        _schema()
        assert MiddlewareSettings.from_schema(SCHEMA).performance_threshold_ms == 5
        assert MiddlewareSettings.from_schema("other").performance_threshold_ms != 5


@pytest.mark.parametrize(
    "path,expected",
    [("/graphql/", True), ("/graphql/gql/", True), ("/api/graphql", True), ("/api/v1/media/", False)],
)
def test_performance_monitoring_covers_named_schemas(path, expected):
    from rail_django.middleware.performance import GraphQLPerformanceMiddleware

    middleware = GraphQLPerformanceMiddleware(lambda request: None)
    assert middleware._is_graphql_request(RequestFactory().get(path)) is expected


def test_uploads_are_scanned_when_the_antivirus_is_on(settings):
    from django.core.files.uploadedfile import SimpleUploadedFile

    from rail_django.extensions.virus_scanner import VirusScanError
    from rail_django.security.validation import InputValidator

    def refused(name):
        payload = {"file": SimpleUploadedFile(name, b"data")}
        return InputValidator().validate_payload(payload).has_failures()

    assert not refused("virus.txt")
    settings.VIRUS_SCANNING_ENABLED = True
    settings.VIRUS_SCANNER_TYPE = "mock"
    settings.MOCK_SCANNER_SIMULATE_THREATS = True
    assert refused("virus.txt")
    assert not refused("invoice.pdf")
    with patch(
        "rail_django.extensions.virus_scanner.MockScanner.scan_uploaded_file",
        side_effect=VirusScanError("offline"),
    ):
        assert refused("invoice.pdf")


def test_server_metrics_are_limited_to_staff():
    schema, query = _schema(), "{systemMetrics{uptimeSeconds} healthStatus{overallStatus}}"
    assert _run(schema, _user("plain"), query).errors
    assert not _run(schema, _user("staff", is_staff=True), query).errors


def test_limits_leave_room_for_generated_screens():
    """rail-react's metadata query has about 250 fields and 80 aliases."""
    from rail_django.core.performance import QueryComplexityAnalyzer

    check = QueryComplexityAnalyzer(SCHEMA).validate_query_limits
    fields = " ".join(f"a{i}:name" for i in range(80)) + " name" * 170
    assert check("{categoryList{%s}}" % fields) == []
    flood = " ".join(f"a{i}:categoryList{{id}}" for i in range(300))
    assert any("alias" in error for error in check("{%s}" % flood))
