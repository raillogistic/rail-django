"""Table AI Search integration tests: permissions, validation, inspect loop, and prompt improvement."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser, Permission
from django.core.cache import cache
from django.test import RequestFactory

from rail_django.extensions.table.assistant import TableAiAssistant, TableAiError
from rail_django.extensions.table.schema.mutations import TableMutations
from rail_django.extensions.table.schema.queries import TableQuery
from test_app.models import Category, Product

pytestmark = [pytest.mark.django_db, pytest.mark.integration]

answers: list = []
received: list = []


def fake_ai(messages):
    received.append(list(messages))
    answer = answers.pop(0)
    if isinstance(answer, Exception):
        raise answer
    return answer


@pytest.fixture(autouse=True)
def table_ai_env(settings):
    settings.RAIL_DJANGO_REPORTING = {
        "assistant": {
            "provider": f"{__name__}.fake_ai",
            "questions_per_hour": 10,
            "time_zone": "Africa/Algiers",
            "allow_value_inspection": False,
        }
    }
    cache.clear()
    answers.clear()
    received.clear()

    tools = Category.objects.create(name="Outils")
    it = Category.objects.create(name="Ordinateurs portables")
    Product.objects.create(name="Vis M6", price="10.00", cost_price="4.00", category=tools, inventory_count=5)
    Product.objects.create(name="Perceuse Pro", price="250.00", cost_price="120.00", category=tools, inventory_count=2)
    Product.objects.create(name="Laptop ThinkPad", price="1800.00", cost_price="1400.00", category=it, inventory_count=8)


def make_user(username: str, *, superuser: bool = False, can_view_product: bool = True):
    user = get_user_model().objects.create_user(
        username=username, password="pw", is_superuser=superuser
    )
    if can_view_product and not superuser:
        perm = Permission.objects.get(codename="view_product")
        user.user_permissions.add(perm)
    return user


def make_request(user):
    req = RequestFactory().post("/graphql/")
    req.user = user
    return req


def test_state_requires_auth_and_permissions():
    anon_state = TableAiAssistant(make_request(AnonymousUser()), "test_app", "Product").state()
    assert anon_state["enabled"] is False

    denied_user = make_user("denied", can_view_product=False)
    denied_state = TableAiAssistant(make_request(denied_user), "test_app", "Product").state()
    assert denied_state["enabled"] is False

    viewer = make_user("viewer", can_view_product=True)
    ok_state = TableAiAssistant(make_request(viewer), "test_app", "Product").state()
    assert ok_state["enabled"] is True
    assert ok_state["valueInspectionEnabled"] is False
    assert ok_state["examples"]


def test_search_validates_normalizes_and_counts_matches():
    user = make_user("buyer", superuser=True)
    answers.append({
        "action": "search",
        "reply": "Produits de prix supérieur à 100 triés par prix décroissant.",
        "suggestedName": "Produits > 100",
        "where": {"price": {"gt": 100}},
        "orderBy": ["-price"],
    })

    result = TableAiAssistant(make_request(user), "test_app", "Product").ask("produits chers > 100")

    assert result["action"] == "search"
    assert result["where"] == {"price": {"gt": 100}}
    assert result["orderBy"] == ["-price"]
    assert result["matchCount"] == 2
    assert result["suggestedName"] == "Produits > 100"
    assert "Prix" in result["summary"] or "price" in result["summary"].lower()


def test_search_normalizes_snake_case_and_respects_fixed_where():
    user = make_user("scoped", superuser=True)
    answers.append({
        "action": "search",
        "reply": "Produits avec stock élevé.",
        "where": {"inventory_count": {"gte": 2}},
        "orderBy": ["-inventory_count"],
    })

    result = TableAiAssistant(make_request(user), "test_app", "Product").ask(
        "produits en stock",
        fixed_where={"categoryRel": {"name": {"eq": "Outils"}}},
    )

    assert result["where"] == {"inventoryCount": {"gte": 2}}
    assert result["orderBy"] == ["-inventoryCount"]
    # Only the 2 "Outils" products match within fixedWhere
    assert result["matchCount"] == 2


def test_search_retries_once_on_invalid_field_then_succeeds():
    user = make_user("retrier", superuser=True)
    answers.extend([
        {
            "action": "search",
            "reply": "Bad field",
            "where": {"nonExistentColumn": {"eq": "x"}},
        },
        {
            "action": "search",
            "reply": "Corrigé : produits contenant Laptop.",
            "where": {"name": {"icontains": "Laptop"}},
        },
    ])

    result = TableAiAssistant(make_request(user), "test_app", "Product").ask("laptop")

    assert result["action"] == "search"
    assert result["matchCount"] == 1
    assert result["where"] == {"name": {"icontains": "Laptop"}}
    assert len(received) == 2


def test_search_blocks_forbidden_fields_even_for_superuser():
    user = make_user("root", superuser=True)
    answers.extend([
        {"action": "search", "where": {"rib": {"icontains": "123"}}},
        {"action": "search", "where": {"password": {"eq": "x"}}},
    ])

    with pytest.raises(TableAiError):
        TableAiAssistant(make_request(user), "test_app", "Product").ask("cherche rib")


def test_inspect_loop_is_gated_by_allow_value_inspection(settings):
    user = make_user("analyst", superuser=True)
    answers.append({"action": "inspect", "fields": ["category.name"]})

    with pytest.raises(TableAiError, match="désactivée"):
        TableAiAssistant(make_request(user), "test_app", "Product").ask("pc")

    # Now enable allow_value_inspection
    settings.RAIL_DJANGO_REPORTING["assistant"]["allow_value_inspection"] = True
    answers.clear()
    received.clear()
    answers.extend([
        {"action": "inspect", "fields": ["category.name"], "search": ""},
        {
            "action": "search",
            "reply": "Affichage des ordinateurs portables.",
            "where": {"categoryRel": {"name": {"in": ["Ordinateurs portables"]}}},
        },
    ])

    result = TableAiAssistant(make_request(user), "test_app", "Product").ask("les pc")

    assert result["action"] == "search"
    assert result["matchCount"] == 1
    assert "Ordinateurs portables" in received[1][-1]["content"]


def test_improve_uses_data_sample_only_when_inspection_enabled(settings):
    user = make_user("improver", superuser=True)

    # Schema only
    answers.append({
        "improved": "Produits dont le nom contient « ordinateur ».",
        "explanation": "Précise le champ Nom.",
        "suggestions": ["Produits avec stock > 0"],
    })
    res1 = TableAiAssistant(make_request(user), "test_app", "Product").improve("pc")
    assert res1["improved"]
    assert "Ordinateurs portables" not in received[0][0]["content"]

    # Schema + data sample
    settings.RAIL_DJANGO_REPORTING["assistant"]["allow_value_inspection"] = True
    received.clear()
    answers.append({
        "improved": "Produits de la catégorie « Ordinateurs portables ».",
        "explanation": "Utilise la catégorie réelle présente en base.",
        "suggestions": ["Ordinateurs portables en stock"],
    })
    res2 = TableAiAssistant(make_request(user), "test_app", "Product").improve("pc")
    assert "Ordinateurs portables" in res2["improved"]
    assert "Ordinateurs portables" in received[0][0]["content"]


def test_graphql_resolvers_on_table_query_and_mutations():
    user = make_user("gqluser", superuser=True)
    info = SimpleNamespace(context=make_request(user))

    state_payload = TableQuery().resolve_tableAiState(info, app="test_app", model="Product")
    assert state_payload.ok is True
    assert state_payload.data["enabled"] is True

    answers.append({
        "action": "question",
        "reply": "Voulez-vous filtrer par prix ou par stock ?",
        "suggestions": ["Prix > 100", "Stock > 5"],
    })
    search_payload = TableMutations.tableAiSearch.resolver(
        None, info, app="test_app", model="Product", question="les gros produits"
    )
    assert search_payload.ok is True
    assert search_payload.data["action"] == "question"
    assert search_payload.data["suggestions"] == ["Prix > 100", "Stock > 5"]


def test_zero_result_nudge_triggers_inspect_and_recovers(settings):
    settings.RAIL_DJANGO_REPORTING["assistant"]["allow_value_inspection"] = True
    user = make_user("recover", superuser=True)
    answers.extend([
        # First guess returns 0 matches -> triggers automatic 0-result nudge
        {
            "action": "search",
            "reply": "Recherche PC",
            "where": {"name": {"icontains": "PC"}},
        },
        # AI inspects real categories
        {
            "action": "inspect",
            "fields": ["category.name"],
            "search": "",
        },
        # AI returns exact matching filter
        {
            "action": "search",
            "reply": "Ordinateurs portables affichés.",
            "where": {"categoryRel": {"name": {"in": ["Ordinateurs portables"]}}},
        },
    ])

    result = TableAiAssistant(make_request(user), "test_app", "Product").ask("les pc")
    assert result["action"] == "search"
    assert result["matchCount"] == 1
    assert len(received) == 3
    assert "0 ligne" in received[1][-1]["content"]


def test_compact_prompt_omits_per_field_operator_lists_and_includes_hint(monkeypatch):
    from rail_django.core.meta import get_model_graphql_meta
    from rail_django.extensions.table.assistant.prompt import describe_model_schema
    from rail_django.extensions.table.assistant.schema_context import build_model_context

    user = make_user("hinter", superuser=True)
    meta = get_model_graphql_meta(Product)
    monkeypatch.setattr(meta, "custom_metadata", {"ai_search_hint": "Chercher les articles dans name."})

    ctx = build_model_context(Product, user)
    text = describe_model_schema(ctx, allow_inspection=True)
    assert "Indice métier : Chercher les articles dans name." in text
    assert "| ops:" not in text

