"""Operation planning must preserve authorization and field-level error payloads."""

from types import SimpleNamespace as NS
from unittest.mock import Mock

import graphene
import pytest
from graphql import ExecutionContext, GraphQLError

from rail_django.core.execution import RailExecutionContext
from rail_django.core.middleware.performance import QueryComplexityMiddleware
from rail_django.testing import override_rail_settings

pytestmark = pytest.mark.unit


def make_schema():
    """Return fields with visible resolver execution for denial assertions."""
    calls = []

    class Query(graphene.ObjectType):
        protected = graphene.String()
        public = graphene.String()

        def resolve_protected(root, info):
            calls.append("protected")
            return "Allowed"

        def resolve_public(root, info):
            calls.append("public")
            return "Public"

    return graphene.Schema(query=Query), calls


def test_limits_validate_once_and_keep_mixed_field_errors_identical():
    with override_rail_settings(
        global_settings={"security_settings": {"limited_query_fields": ["protected"]}}
    ):
        schema, calls = make_schema()
        checker = QueryComplexityMiddleware("operation_test")
        checker.complexity_analyzer.validate_query_limits = Mock(
            return_value=["Too complex"]
        )
        query = "{ first:protected second:protected public }"
        legacy = schema.execute(
            query,
            context_value=NS(),
            middleware=[checker],
            execution_context_class=ExecutionContext,
        )
        assert checker.complexity_analyzer.validate_query_limits.call_count == 2
        checker.complexity_analyzer.validate_query_limits.reset_mock()
        current = schema.execute(
            query,
            context_value=NS(),
            middleware=[checker],
            execution_context_class=RailExecutionContext,
        )
        assert checker.complexity_analyzer.validate_query_limits.call_count == 1
        assert (
            current.data
            == legacy.data
            == {"first": None, "second": None, "public": "Public"}
        )
        assert [error.formatted for error in current.errors] == [
            error.formatted for error in legacy.errors
        ]
        assert calls == ["public", "public"]


def test_execution_does_not_reuse_validation_between_operations():
    with override_rail_settings(
        global_settings={"security_settings": {"limited_query_fields": ["protected"]}}
    ):
        schema, calls = make_schema()
        checker = QueryComplexityMiddleware("operation_fresh_test")
        checker.complexity_analyzer.validate_query_limits = Mock(
            side_effect=[[], ["Denied now"]]
        )
        first = schema.execute(
            "{protected}",
            context_value=NS(),
            middleware=[checker],
            execution_context_class=RailExecutionContext,
        )
        second = schema.execute(
            "{protected}",
            context_value=NS(),
            middleware=[checker],
            execution_context_class=RailExecutionContext,
        )
        assert first.data == {"protected": "Allowed"}
        assert second.data == {"protected": None}
        assert second.errors
        assert calls == ["protected"]


def test_fragments_directives_and_unhashable_field_middleware_remain_enforced():
    class FieldGuard:
        __hash__ = None

        def resolve(self, next_resolver, root, info, **kwargs):
            if info.field_name == "protected":
                raise GraphQLError("Field denied")
            return next_resolver(root, info, **kwargs)

    with override_rail_settings(
        global_settings={"security_settings": {"limited_query_fields": ["protected"]}}
    ):
        schema, calls = make_schema()
        checker = QueryComplexityMiddleware("operation_directives_test")
        checker.complexity_analyzer.validate_query_limits = Mock(return_value=[])
        query = "query Test($show:Boolean!) {...Fields} fragment Fields on Query {protected @include(if:$show) public}"
        hidden = schema.execute(
            query,
            variable_values={"show": False},
            context_value=NS(),
            middleware=[checker, FieldGuard()],
            execution_context_class=RailExecutionContext,
        )
        assert hidden.data == {"public": "Public"}
        checker.complexity_analyzer.validate_query_limits.assert_not_called()
        denied = schema.execute(
            query,
            variable_values={"show": True},
            context_value=NS(),
            middleware=[checker, FieldGuard()],
            execution_context_class=RailExecutionContext,
        )
        assert denied.data == {"protected": None, "public": "Public"}
        assert denied.errors[0].message == "Field denied"
        assert "protected" not in calls
        checker.complexity_analyzer.validate_query_limits.assert_called_once()


def test_view_default_and_explicit_execution_context_contract():
    from rail_django.graphql.views.multi_schema import MultiSchemaGraphQLView

    schema, _ = make_schema()
    assert (
        MultiSchemaGraphQLView(schema=schema).execution_context_class
        is RailExecutionContext
    )

    class CustomContext(ExecutionContext):
        pass

    assert (
        MultiSchemaGraphQLView(
            schema=schema, execution_context_class=CustomContext
        ).execution_context_class
        is CustomContext
    )

    class CustomView(MultiSchemaGraphQLView):
        execution_context_class = CustomContext

    assert CustomView(schema=schema).execution_context_class is CustomContext


def test_real_complexity_rejection_matches_legacy_and_records_metrics():
    with override_rail_settings(
        global_settings={
            "security_settings": {"limited_query_fields": ["protected"]},
            "performance_settings": {
                "enable_query_cost_analysis": True,
                "max_query_complexity": 1,
            },
        }
    ):
        schema, calls = make_schema()
        checker = QueryComplexityMiddleware("operation_real_limits")
        query = "{ first:protected second:protected public }"
        outcomes = []
        for execution_context in (ExecutionContext, RailExecutionContext):
            metrics = NS()
            outcomes.append(
                schema.execute(
                    query,
                    context_value=NS(_graphql_metrics=metrics),
                    middleware=[checker],
                    execution_context_class=execution_context,
                )
            )
            assert metrics.query_complexity > 1
            assert metrics.query_depth == 1
        legacy, current = outcomes
        assert (
            current.data
            == legacy.data
            == {
                "first": None,
                "second": None,
                "public": "Public",
            }
        )
        assert [error.formatted for error in current.errors] == [
            error.formatted for error in legacy.errors
        ]
        assert calls == ["public", "public"]


def test_multi_schema_view_deduplicates_builder_and_core_middleware(monkeypatch):
    from rail_django.core.middleware.auth import AuthenticationMiddleware
    from rail_django.core.middleware.plugin import CORSMiddleware
    from rail_django.graphql.views.multi_schema import MultiSchemaGraphQLView

    auth_mw = AuthenticationMiddleware("dedup_test")
    cors_mw = CORSMiddleware("dedup_test")
    second_auth_mw = AuthenticationMiddleware("dedup_test")

    class CustomMiddleware:
        def resolve(self, next_resolver, root, info, **kwargs):
            return next_resolver(root, info, **kwargs)

    custom_mw = CustomMiddleware()

    builder = NS(get_middleware=lambda: [auth_mw, cors_mw])
    monkeypatch.setattr(
        "rail_django.core.registry.schema_registry.get_schema_builder",
        lambda _name: builder,
    )
    monkeypatch.setattr(
        "rail_django.core.middleware.get_middleware_stack",
        lambda _name: [auth_mw, second_auth_mw, cors_mw, custom_mw],
    )

    view = MultiSchemaGraphQLView()
    view._configure_middleware("dedup_test")

    assert view.middleware == [auth_mw, cors_mw, custom_mw]


def test_execution_context_splits_root_nested_and_plain_scalar_middleware():
    from rail_django.core.middleware.auth import AuthenticationMiddleware
    from rail_django.core.middleware.auth import FieldPermissionMiddleware
    from rail_django.core.middleware.security import (
        AccessGuardMiddleware,
        ErrorHandlingMiddleware,
        GraphQLAuditMiddleware,
    )

    calls = []

    class ChildType(graphene.ObjectType):
        label = graphene.String()

    class Query(graphene.ObjectType):
        child = graphene.Field(ChildType)

        def resolve_child(root, info):
            return {"label": "ok"}

    class RecordingMiddleware:
        def resolve(self, next_resolver, root, info, **kwargs):
            calls.append(("custom", info.field_name))
            return next_resolver(root, info, **kwargs)

    class TrackingFieldPermissionMiddleware(FieldPermissionMiddleware):
        def resolve(self, next_resolver, root, info, **kwargs):
            calls.append(("field_perm", info.field_name))
            return next_resolver(root, info, **kwargs)

    with override_rail_settings(
        global_settings={
            "schema_settings": {"authentication_required": False},
            "security_settings": {"enable_field_permissions": True},
        }
    ):
        schema = graphene.Schema(query=Query)
        auth_mw = AuthenticationMiddleware("split_test")
        access_mw = AccessGuardMiddleware("split_test")
        audit_mw = GraphQLAuditMiddleware("split_test")
        error_mw = ErrorHandlingMiddleware("split_test")
        plain_field_perm_mw = FieldPermissionMiddleware("split_test")
        tracking_field_perm_mw = TrackingFieldPermissionMiddleware("split_test")
        custom_mw = RecordingMiddleware()

        result = schema.execute(
            "{ child { label } }",
            context_value=NS(schema_name="split_test", user=NS(is_authenticated=True)),
            middleware=[
                auth_mw,
                access_mw,
                audit_mw,
                error_mw,
                plain_field_perm_mw,
                tracking_field_perm_mw,
                custom_mw,
            ],
            execution_context_class=RailExecutionContext,
        )

        assert result.errors is None
        assert result.data == {"child": {"label": "ok"}}
        assert ("custom", "child") in calls
        assert ("custom", "label") in calls
        # Subclasses are never treated as built-in no-ops or skipped on scalar fields
        assert ("field_perm", "child") in calls
        assert ("field_perm", "label") in calls


def test_filter_result_for_tenant_fast_paths_scalars_dicts_and_non_model_lists(
    monkeypatch,
):
    from rail_django.extensions.multitenancy import applicator

    def boom(_schema_name=None):
        raise AssertionError("get_multitenancy_settings should not be called")

    monkeypatch.setattr(applicator, "get_multitenancy_settings", boom)

    for value in (None, "text", 42, 3.14, True, {"a": 1}, [], ["a", "b"], (1, 2)):
        assert applicator.filter_result_for_tenant(value, NS()) is value
