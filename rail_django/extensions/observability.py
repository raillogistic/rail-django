"""
Observability hooks for GraphQL operations (Sentry/OpenTelemetry).

These hooks are optional and only active when plugins are enabled via
GRAPHQL_SCHEMA_PLUGINS.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Optional

from ..plugins.base import BasePlugin, ExecutionHookResult

logger = logging.getLogger(__name__)


class SentryIntegrationPlugin(BasePlugin):
    """Capture GraphQL operation errors in Sentry."""

    VERSION = "1.0.0"

    def get_name(self) -> str:
        return "sentry"

    def __init__(self, config: Optional[dict[str, Any]] = None):
        super().__init__(config)
        self._sdk = None
        if not self.enabled:
            return
        try:
            import sentry_sdk  # type: ignore

            self._sdk = sentry_sdk
        except Exception as exc:
            self.enabled = False
            logger.warning("Sentry SDK unavailable: %s", exc)

    def before_operation(self, schema_name, operation_type, operation_name, info, context):
        if not self._sdk:
            return ExecutionHookResult()
        try:
            scope_getter = getattr(self._sdk, "get_isolation_scope", None)
            target = scope_getter() if callable(scope_getter) else self._sdk
            target.set_tag("graphql.schema", schema_name)
            target.set_tag("graphql.operation_type", operation_type)
            if operation_name:
                target.set_tag("graphql.operation_name", operation_name)
        except Exception:
            pass
        return ExecutionHookResult()

    def after_operation(self, schema_name, operation_type, operation_name, info, result, error, context):
        if not self._sdk:
            return ExecutionHookResult()
        if error is not None:
            try:
                self._sdk.capture_exception(error)
            except Exception:
                pass
        return ExecutionHookResult()


class OpenTelemetryIntegrationPlugin(BasePlugin):
    """Create basic OpenTelemetry spans for GraphQL operations."""

    VERSION = "1.0.0"

    def get_name(self) -> str:
        return "opentelemetry"

    def __init__(self, config: Optional[dict[str, Any]] = None):
        super().__init__(config)
        self._tracer = None
        self._trace = None
        self._otel_context = None
        if not self.enabled:
            return
        try:
            from opentelemetry import context as otel_context, trace  # type: ignore

            self._trace = trace
            self._otel_context = otel_context
            self._tracer = trace.get_tracer("rail_django.graphql")
        except Exception as exc:
            self.enabled = False
            logger.warning("OpenTelemetry unavailable: %s", exc)

    def before_operation(self, schema_name, operation_type, operation_name, info, context):
        if not self._tracer:
            return ExecutionHookResult()
        try:
            span_name = operation_name or getattr(info, "field_name", None) or "graphql"
            span = self._tracer.start_span(span_name)
            span.set_attribute("graphql.schema", schema_name)
            span.set_attribute("graphql.operation_type", operation_type)
            if operation_name:
                span.set_attribute("graphql.operation_name", operation_name)
            token = None
            if self._trace is not None and self._otel_context is not None:
                ctx = self._trace.set_span_in_context(span)
                token = self._otel_context.attach(ctx)
            # One request can hold several root fields, each with its own span.
            key = id(getattr(info, "path", None))
            context.setdefault("otel_spans", {})[key] = (span, token)
        except Exception:
            pass
        return ExecutionHookResult()

    def after_operation(self, schema_name, operation_type, operation_name, info, result, error, context):
        key = id(getattr(info, "path", None))
        entry = context.get("otel_spans", {}).pop(key, None)
        if not entry:
            return ExecutionHookResult()
        span, token = entry if isinstance(entry, tuple) else (entry, None)
        try:
            if error is not None:
                span.record_exception(error)
                if self._trace is not None and hasattr(self._trace, "StatusCode"):
                    span.set_status(
                        self._trace.Status(self._trace.StatusCode.ERROR, str(error))
                    )
            span.end()
        except Exception:
            pass
        finally:
            if token is not None and self._otel_context is not None:
                try:
                    self._otel_context.detach(token)
                except Exception:
                    pass
        return ExecutionHookResult()
