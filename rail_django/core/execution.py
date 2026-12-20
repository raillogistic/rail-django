"""Operation-wide validation for the framework's GraphQL HTTP execution path."""

import time

from graphql import ExecutionContext, GraphQLError, MiddlewareManager, OperationType
from graphql.execution.collect_fields import collect_fields
from graphql.execution.execute import get_field_def
from graphql.pyutils import Path

from ..config_proxy import get_setting
from .middleware.performance import QueryComplexityMiddleware


class _QueryTimeout(BaseException):
    """Leaves the whole execution at once; an ``Exception`` would only null one field."""


def _validated_limits(protected, error):
    """Keep the original middleware position and per-field error contract."""

    def resolve(next_resolver, root, info, **kwargs):
        if info.path.prev is None and info.path.key in protected and error is not None:
            raise error.with_traceback(None)
        return next_resolver(root, info, **kwargs)

    return resolve


class RailExecutionContext(ExecutionContext):
    """Analyze document limits once per execution; retain all object/field checks."""

    _deadline = None

    def execute_field(self, *args, **kwargs):
        if self._deadline is not None and time.monotonic() > self._deadline:
            raise _QueryTimeout
        return super().execute_field(*args, **kwargs)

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

    def _execute_checked(self, operation, root_value):
        manager = self.middleware_manager
        if manager is None:
            return super().execute_operation(operation, root_value)
        checkers = [
            mw for mw in manager.middlewares if type(mw) is QueryComplexityMiddleware
        ]
        if not checkers:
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
        self.middleware_manager = MiddlewareManager(*middlewares)
        return super().execute_operation(operation, root_value)
