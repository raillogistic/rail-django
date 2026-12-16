"""A visibility resolver that fails must never fall back to every row."""

import pytest
from django.contrib.auth import get_user_model

from rail_django.core.meta import get_model_graphql_meta
from rail_django.testing import RailGraphQLTestClient, build_schema
from tests.models import TenantOrganization

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

QUERIES = {
    "list": "{ tenantOrganizationList { name } }",
    "paginated": "{ tenantOrganizationPage { items { name } } }",
    "retrieve": "{ tenantOrganization(id: %s) { name } }",
}


def _crash(queryset, info, **kwargs):
    raise RuntimeError("secret detail")


@pytest.fixture
def run(monkeypatch):
    organization = TenantOrganization.objects.create(name="Visible")
    user = get_user_model().objects.create_superuser(username="resolver_admin")
    schema = build_schema(
        schema_name="resolver_test", models=["tests.TenantOrganization"], apps=["tests"]
    ).schema
    client = RailGraphQLTestClient(schema, schema_name="resolver_test", user=user)

    def execute(operation, resolver):
        monkeypatch.setattr(
            get_model_graphql_meta(TenantOrganization).resolvers,
            "queries",
            {"list": resolver, "retrieve": resolver},
        )
        query = QUERIES[operation]
        return client.execute(query % organization.pk if "%s" in query else query)

    return execute


@pytest.mark.parametrize("operation", QUERIES)
@pytest.mark.parametrize("resolver", [_crash, "missing_method"])
def test_failing_resolver_returns_an_error_and_no_rows(run, operation, resolver):
    assert "Visible" in str(run(operation, lambda queryset, info, **kwargs: queryset))

    result = run(operation, resolver)
    assert result["errors"], result
    assert "Visible" not in str(result)
    assert "secret detail" not in str(result)
