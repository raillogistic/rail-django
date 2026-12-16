"""
Access rules for related rows reached through another object.

``category { posts }`` must show the same rows as ``postList``: same view
permission, same operation guard, same custom ``list`` resolver, bounded size.
"""

from typing import Any, Callable, Optional

from django.db import models
from graphql import GraphQLError

from ..config_proxy import get_setting
from ..core.meta import get_model_graphql_meta
from ..core.security import get_authz_manager
from ..core.settings import QueryGeneratorSettings

# Marks a prefetched queryset whose rows already went through the list resolver.
SCOPED_HINT = "rail_scoped"


def enforce_view_permission(
    info: Any,
    model: type[models.Model],
    operation: str,
    graphql_meta: Any,
    *,
    settings: Any,
    authorization_settings: Any,
) -> None:
    """Require authentication and the Django view permission unless a guard replaces them."""
    if not getattr(authorization_settings, "enable_authorization", True):
        return
    if not getattr(settings, "require_model_permissions", True):
        return
    guards = getattr(graphql_meta, "_operation_guards", None) or {}
    if operation in guards or "*" in guards:
        return

    user = getattr(getattr(info, "context", None), "user", None)
    if not user or not getattr(user, "is_authenticated", False):
        raise GraphQLError("Authentication required")

    codename = str(
        getattr(settings, "model_permission_codename", "view") or ""
    ).strip()
    if not codename:
        return

    permission_name = f"{model._meta.app_label}.{codename}_{model._meta.model_name}"
    has_perm = getattr(user, "has_perm", None)
    if not callable(has_perm) or not has_perm(permission_name):
        raise GraphQLError(f"Permission required: {permission_name}")


def ensure_list_access(
    info: Any, model: type[models.Model], schema_name: str, settings: Any = None
) -> None:
    """Raise unless the user may list ``model``. Decided once per model and request."""
    context = getattr(info, "context", None)
    decisions = getattr(context, "_rail_list_access", None)
    if not isinstance(decisions, dict):
        decisions = {}
        try:
            context._rail_list_access = decisions
        except AttributeError:
            pass
    if model not in decisions:
        graphql_meta = get_model_graphql_meta(model)
        try:
            enforce_view_permission(
                info,
                model,
                "list",
                graphql_meta,
                settings=settings or QueryGeneratorSettings.from_schema(schema_name),
                authorization_settings=get_authz_manager(schema_name).settings,
            )
            graphql_meta.ensure_operation_access("list", info=info)
            decisions[model] = None
        except GraphQLError as exc:
            decisions[model] = exc.message
    if decisions[model] is not None:
        raise GraphQLError(decisions[model])


def scope_to_visible(
    queryset: models.QuerySet, info: Any, model: type[models.Model]
) -> models.QuerySet:
    """Keep only the rows the model's custom ``list`` resolver shows."""
    graphql_meta = get_model_graphql_meta(model)
    if not graphql_meta.has_custom_resolver("list") or getattr(
        queryset, "_hints", {}
    ).get(SCOPED_HINT):
        return queryset
    return graphql_meta.apply_custom_resolver("list", queryset, info)


def scoped_prefetch_queryset(
    info: Any, model: type[models.Model]
) -> Optional[models.QuerySet]:
    """Queryset for prefetching ``model`` already scoped, or None when nothing scopes it."""
    if not get_model_graphql_meta(model).has_custom_resolver("list"):
        return None
    queryset = scope_to_visible(model._default_manager.all(), info, model)
    queryset._add_hints(**{SCOPED_HINT: True})
    return queryset


def related_scope(
    tenant_scope: Callable[..., models.QuerySet], schema_name: str, generator: Any
) -> Callable[..., models.QuerySet]:
    """
    Build the ``(queryset, info, model, operation=...)`` scope for related rows.

    ``generator`` is the type generator; its ``query_settings`` are read per call
    because the query generator sets them after the types may already exist.
    """

    def apply(queryset, info, model, *, operation="read"):
        ensure_list_access(info, model, schema_name, generator.query_settings)
        queryset = scope_to_visible(queryset, info, model)
        return tenant_scope(queryset, info, model, operation=operation)

    return apply


def load_related(
    queryset: models.QuerySet, model: type[models.Model], schema_name: str
) -> Any:
    """Evaluate a nested list, refusing one that is too large to serve in one go."""
    limit = get_setting(
        "query_settings.max_nested_list_results", 2000, schema_name=schema_name
    )
    if not limit:
        return queryset
    # Prefetched rows are already loaded; slicing a queryset would drop them.
    loaded = getattr(queryset, "_result_cache", queryset) is not None
    rows = queryset if loaded else queryset[: limit + 1]
    if len(rows) > limit:
        raise GraphQLError(
            f"Too many related {model.__name__} rows (limit {limit}). "
            "Use the list query with a filter and pagination."
        )
    return rows
