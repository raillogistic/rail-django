"""Operation-wide validation for the framework's GraphQL HTTP execution path."""

import time

from django.db import models
from graphql import (
    ExecutionContext,
    GraphQLEnumType,
    GraphQLError,
    GraphQLScalarType,
    MiddlewareManager,
    OperationType,
)
from graphql.execution.collect_fields import collect_fields
from graphql.execution.execute import get_field_def
from graphql.pyutils import Path

from ..config_proxy import get_setting
from ..plugins.base import plugin_manager
from .middleware.auth import AuthenticationMiddleware, FieldPermissionMiddleware
from .middleware.performance import (
    PerformanceMiddleware,
    QueryComplexityMiddleware,
    RateLimitingMiddleware,
)
from .middleware.plugin import CORSMiddleware, PluginMiddleware
from .middleware.security import (
    AccessGuardMiddleware,
    ErrorHandlingMiddleware,
    GraphQLAuditMiddleware,
    LoggingMiddleware,
    ValidationMiddleware,
)

try:
    from ..extensions.multitenancy import TenantContextMiddleware
except Exception:
    TenantContextMiddleware = None

_ROOT_ONLY_MIDDLEWARE_TYPES = (
    AuthenticationMiddleware,
    RateLimitingMiddleware,
    AccessGuardMiddleware,
    GraphQLAuditMiddleware,
    PerformanceMiddleware,
)

_NON_PLAIN_SCALAR_MIDDLEWARE_TYPES = (
    ValidationMiddleware,
    FieldPermissionMiddleware,
    ErrorHandlingMiddleware,
) + ((TenantContextMiddleware,) if TenantContextMiddleware is not None else ())


class _QueryTimeout(BaseException):
    """Leaves the whole execution at once; an ``Exception`` would only null one field."""


def _validated_limits(protected, error):
    """Keep the original middleware position and per-field error contract."""

    def resolve(next_resolver, root, info, **kwargs):
        if info.path.prev is None and info.path.key in protected and error is not None:
            raise error.with_traceback(None)
        return next_resolver(root, info, **kwargs)

    resolve._rail_root_only = True
    return resolve


def _is_noop_middleware(mw) -> bool:
    """Return True only for exact built-in middleware instances guaranteed to be no-ops."""
    mw_type = type(mw)
    if mw_type is CORSMiddleware:
        return True
    if mw_type is PluginMiddleware:
        return not mw.enabled or not plugin_manager.has_enabled_plugins()
    if mw_type is AuthenticationMiddleware:
        return not mw.settings.enable_authentication_middleware
    if mw_type is RateLimitingMiddleware:
        return not mw.settings.enable_rate_limiting_middleware
    if mw_type is ValidationMiddleware:
        return not mw.settings.enable_validation_middleware
    if mw_type is FieldPermissionMiddleware:
        return (
            not mw.settings.enable_field_permission_middleware
            or not mw.enable_field_permissions
        )
    if mw_type is PerformanceMiddleware:
        return not mw.settings.enable_performance_middleware
    if mw_type is LoggingMiddleware:
        return not mw.settings.enable_logging_middleware
    if mw_type is ErrorHandlingMiddleware:
        return not mw.settings.enable_error_handling_middleware
    return False


class RailExecutionContext(ExecutionContext):
    """Analyze document limits once per execution; retain all object/field checks."""

    _deadline = None
    _has_split_middleware = False
    _root_middleware_manager = None
    _nested_middleware_manager = None
    _plain_scalar_middleware_manager = None
    _plain_scalar_field_cache = None

    def _is_plain_scalar_nested_field(self, parent_type, source, field_node) -> bool:
        if isinstance(source, models.Model):
            return False
        cache = self._plain_scalar_field_cache
        cache_key = (id(parent_type), field_node.name.value)
        cached = cache.get(cache_key)
        if cached is not None:
            return cached
        field_def = get_field_def(self.schema, parent_type, field_node)
        if field_def is None or field_def.args:
            cache[cache_key] = False
            return False
        graphene_type = getattr(parent_type, "graphene_type", None)
        meta = getattr(graphene_type, "_meta", None)
        if getattr(meta, "model", None) is not None:
            cache[cache_key] = False
            return False
        unwrapped = field_def.type
        while hasattr(unwrapped, "of_type"):
            unwrapped = unwrapped.of_type
        is_plain = isinstance(unwrapped, (GraphQLScalarType, GraphQLEnumType))
        cache[cache_key] = is_plain
        return is_plain

    def execute_field(self, parent_type, source, field_nodes, path):
        if self._deadline is not None and time.monotonic() > self._deadline:
            raise _QueryTimeout
        if not self._has_split_middleware:
            return super().execute_field(parent_type, source, field_nodes, path)
        if path.prev is None:
            manager = self._root_middleware_manager
        elif self._is_plain_scalar_nested_field(parent_type, source, field_nodes[0]):
            manager = self._plain_scalar_middleware_manager
        else:
            manager = self._nested_middleware_manager
        prev_manager = self.middleware_manager
        self.middleware_manager = manager
        try:
            return super().execute_field(parent_type, source, field_nodes, path)
        finally:
            self.middleware_manager = prev_manager

    def execute_operation(self, operation, root_value):
        # Queries only: a mutation that already saved must still report its result.
        if operation.operation != OperationType.QUERY:
            return self._execute_checked(operation, root_value)
        schema_name = getattr(self.context_value, "schema_name", None)
        # shortcut: checked between fields, so one slow SQL statement runs to its end;
        # set the database's own statement timeout to stop those.
        seconds = get_setting("performance_settings.query_timeout", 30, schema_name)
        self._deadline = time.monotonic() + seconds if seconds else None
        try:
            return self._execute_checked(operation, root_value)
        except _QueryTimeout:
            raise GraphQLError(
                f"Query stopped after {seconds} seconds",
                extensions={"code": "QUERY_TIMEOUT"},
            ) from None

    def _split_middlewares(self, middlewares):
        root_middlewares = [mw for mw in middlewares if not _is_noop_middleware(mw)]

        nested_middlewares = []
        for mw in root_middlewares:
            mw_type = type(mw)
            if mw_type in _ROOT_ONLY_MIDDLEWARE_TYPES:
                continue
            if getattr(mw, "_rail_root_only", False):
                continue
            if mw_type is LoggingMiddleware and not mw.settings.log_field_level:
                continue
            if (
                TenantContextMiddleware is not None
                and mw_type is TenantContextMiddleware
            ):
                schema_name = mw.schema_name or getattr(
                    self.context_value, "schema_name", None
                )
                mt_settings = mw._get_cached_settings(self.context_value, schema_name)
                if not mt_settings.enabled:
                    continue
            nested_middlewares.append(mw)

        plain_scalar_middlewares = [
            mw
            for mw in nested_middlewares
            if type(mw) not in _NON_PLAIN_SCALAR_MIDDLEWARE_TYPES
        ]

        self._root_middleware_manager = (
            MiddlewareManager(*root_middlewares) if root_middlewares else None
        )
        self._nested_middleware_manager = (
            MiddlewareManager(*nested_middlewares) if nested_middlewares else None
        )
        self._plain_scalar_middleware_manager = (
            MiddlewareManager(*plain_scalar_middlewares)
            if plain_scalar_middlewares
            else None
        )
        self._plain_scalar_field_cache = {}
        self._has_split_middleware = True
        self.middleware_manager = self._root_middleware_manager

    def _execute_checked(self, operation, root_value):
        manager = self.middleware_manager
        if manager is None or not manager.middlewares:
            return super().execute_operation(operation, root_value)

        checkers = [
            mw for mw in manager.middlewares if type(mw) is QueryComplexityMiddleware
        ]
        if not checkers:
            self._split_middlewares(manager.middlewares)
            return super().execute_operation(operation, root_value)

        replacements = {}
        root_type = self.schema.get_root_type(operation.operation)
        fields = None
        for checker in checkers:
            protected = {}
            error = None
            if (
                checker.settings.enable_query_complexity_middleware
                and operation.operation
                in (
                    OperationType.QUERY,
                    OperationType.MUTATION,
                    OperationType.SUBSCRIPTION,
                )
            ):
                selectors = checker.limited_query_selectors()
                if fields is None and root_type:
                    fields = collect_fields(
                        self.schema,
                        self.fragments,
                        self.variable_values,
                        root_type,
                        operation.selection_set,
                    )
                operation_name = operation.name.value.lower() if operation.name else ""
                for alias, nodes in (fields or {}).items():
                    matches_selector = (
                        not selectors
                        or operation_name in selectors
                        or nodes[0].name.value.lower() in selectors
                    )
                    if (
                        matches_selector
                        and get_field_def(self.schema, root_type, nodes[0]) is not None
                    ):
                        protected[alias] = nodes
                if protected:
                    alias, nodes = next(iter(protected.items()))
                    field = get_field_def(self.schema, root_type, nodes[0])
                    info = self.build_resolve_info(
                        field, nodes, root_type, Path(None, alias, root_type.name)
                    )
                    try:
                        errors = checker.validate_operation(info)
                        if errors:
                            error = ValueError(
                                f"Query complexity validation failed: {'; '.join(errors)}"
                            )
                    except Exception as exc:
                        error = exc
            replacements[id(checker)] = (
                _validated_limits(protected, error) if error is not None else None
            )
        middlewares = []
        for middleware in manager.middlewares:
            replacement = replacements.get(id(middleware), middleware)
            if replacement is not None:
                middlewares.append(replacement)
        self._split_middlewares(middlewares)
        return super().execute_operation(operation, root_value)
