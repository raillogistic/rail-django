"""
Query optimizer for applying optimizations to Django querysets.
"""

import logging
from typing import Dict, List, Optional, Union

from django.db.models import Prefetch, QuerySet, prefetch_related_objects
from django.db.models.fields.related import ManyToManyField
from django.core.exceptions import FieldDoesNotExist
from django.db import models
from graphql import GraphQLResolveInfo

try:
    from django.contrib.contenttypes.fields import GenericRelation as _GenericRelation
except ImportError:
    _GenericRelation = None

from .config import QueryOptimizationConfig
from .analyzer import QueryAnalyzer

logger = logging.getLogger(__name__)


class QueryOptimizer:
    """Optimizes Django querysets based on GraphQL query analysis."""

    def __init__(
        self,
        config: QueryOptimizationConfig,
        schema_name: Optional[str] = None,
    ):
        self.config = config
        self.schema_name = schema_name or "default"
        self.analyzer = QueryAnalyzer(config)

    def optimize_queryset(
        self, queryset: QuerySet, info: GraphQLResolveInfo, model: type[models.Model]
    ) -> QuerySet:
        """
        Optimize a Django queryset based on GraphQL query analysis.

        Applies, in order:
        1. ``select_related()`` for FK/O2O fields in the selection set.
        2. ``prefetch_related()`` for M2M/reverse FK fields.
        3. ``only()`` to limit fetched columns to those actually requested.
        """
        tenant_filter = getattr(queryset, "_rail_tenant_filter", None)

        if not self.config.auto_optimize_queries:
            return queryset

        analysis = self.analyzer.analyze_query(info, model)

        # Apply select_related optimization
        if self.config.enable_select_related and analysis.select_related_fields:
            queryset = queryset.select_related(*analysis.select_related_fields)
            logger.debug(f"Applied select_related: {analysis.select_related_fields}")

        # Apply prefetch_related optimization
        if self.config.enable_prefetch_related and analysis.prefetch_related_fields:
            prefetch_fields, skipped_fields = self._filter_valid_prefetch_fields(
                model, analysis.prefetch_related_fields
            )
            if skipped_fields:
                logger.debug(
                    f"Skipped invalid prefetch_related paths: {skipped_fields}"
                )
            if prefetch_fields:
                prefetch_objects = self._build_prefetch_objects(
                    model, prefetch_fields, info
                )
                queryset = queryset.prefetch_related(*prefetch_objects)
                logger.debug(
                    f"Applied prefetch_related: {prefetch_fields}"
                )

        # Apply only() to limit fetched columns to those in the selection set
        if analysis.only_fields:
            try:
                queryset = queryset.only(*analysis.only_fields)
                logger.debug(f"Applied only(): {analysis.only_fields}")
            except Exception:
                # only() can fail with complex inheritance or deferred fields
                # that conflict with select_related.  Fall back to SELECT *.
                logger.debug(
                    "Skipped only() optimisation due to incompatibility",
                    exc_info=True,
                )

        if tenant_filter:
            try:
                setattr(queryset, "_rail_tenant_filter", tenant_filter)
            except Exception:
                pass

        return queryset

    def optimize_results(self, instances, info, model):
        """Load selected relations on existing output objects without rereading writes."""
        if not self.config.auto_optimize_queries or not instances:
            return
        analysis = self.analyzer.analyze_query(info, model)
        paths = []
        if self.config.enable_select_related:
            paths.extend(analysis.select_related_fields)
        if self.config.enable_prefetch_related:
            paths.extend(analysis.prefetch_related_fields)
        paths, _ = self._filter_valid_prefetch_fields(model, paths)
        if paths:
            scoped = self._scoped_prefetches(model, paths, info)
            done = {prefetch.prefetch_through for prefetch in scoped}
            prefetch_related_objects(
                instances, *scoped, *(path for path in paths if path not in done)
            )

    def _scoped_prefetches(
        self, model: type[models.Model], paths: list[str], info
    ) -> list[Prefetch]:
        """Prefetch each restricted to-many relation through its own ``list`` resolver."""
        from ...generators.related_access import scoped_prefetch_queryset

        prefetches: dict[str, Optional[Prefetch]] = {}
        for path in paths:
            current_model = model
            prefix: list[str] = []
            for segment in path.split("__"):
                prefix.append(segment)
                lookup = "__".join(prefix)
                related_model = self._resolve_related_model(current_model, segment)
                if related_model is None:
                    break
                if lookup not in prefetches:
                    queryset = None
                    if self._is_to_many(current_model, segment):
                        queryset = scoped_prefetch_queryset(
                            info,
                            related_model,
                            schema_name=self.schema_name,
                        )
                    prefetches[lookup] = (
                        None if queryset is None else Prefetch(lookup, queryset)
                    )
                current_model = related_model
        return [prefetch for prefetch in prefetches.values() if prefetch is not None]

    @staticmethod
    def _is_to_many(model: type[models.Model], segment: str) -> bool:
        for field in model._meta.get_fields():
            accessor = getattr(field, "get_accessor_name", None)
            if segment in (field.name, accessor() if accessor else None):
                return bool(field.many_to_many or field.one_to_many)
        return False

    def _filter_valid_prefetch_fields(
        self, model: type[models.Model], fields: list[str]
    ) -> tuple[list[str], list[str]]:
        valid_fields: list[str] = []
        invalid_fields: list[str] = []
        seen: set[str] = set()

        for field_path in fields:
            if not field_path or field_path in seen:
                continue
            seen.add(field_path)
            if self._is_valid_prefetch_path(model, field_path):
                valid_fields.append(field_path)
            else:
                invalid_fields.append(field_path)

        return valid_fields, invalid_fields

    def _is_valid_prefetch_path(
        self, model: type[models.Model], field_path: str
    ) -> bool:
        current_model = model
        for segment in field_path.split("__"):
            related_model = self._resolve_related_model(current_model, segment)
            if related_model is None:
                return False
            current_model = related_model
        return True

    @staticmethod
    def _resolve_related_model(
        current_model: type[models.Model], segment: str
    ) -> Optional[type[models.Model]]:
        """Resolve a path segment to a related model.

        Supports standard relations and GenericRelation fields.
        """
        try:
            field = current_model._meta.get_field(segment)
            if getattr(field, "is_relation", False):
                return getattr(field, "related_model", None)
            # GenericRelation fallback
            if _GenericRelation is not None and isinstance(field, _GenericRelation):
                return getattr(field, "related_model", None)
            return None
        except FieldDoesNotExist:
            pass

        if hasattr(current_model._meta, "related_objects"):
            for rel in current_model._meta.related_objects:
                if rel.get_accessor_name() == segment:
                    return rel.related_model

        return None

    def _build_prefetch_objects(
        self, model: type[models.Model], fields: list[str], info=None
    ) -> list[Union[str, Prefetch]]:
        """Build Prefetch objects for complex prefetch_related optimization.

        For GenericRelation fields the plain string name is used because
        Django's GenericRelatedObjectManager already applies content_type
        filtering automatically when used with ``prefetch_related()``.

        GenericRelation fields are validated before adding to ensure
        the related model's content_type and object_id columns actually
        exist in the database schema.  An unapplied migration would
        otherwise produce an opaque ``column does not exist`` error at
        query time.
        """
        prefetch_objects = [] if info is None else self._scoped_prefetches(
            model, fields, info
        )
        scoped = {prefetch.prefetch_through for prefetch in prefetch_objects}

        for field_name in fields:
            if field_name in scoped:
                continue
            if "__" in field_name:
                prefetch_objects.append(field_name)
                continue
            try:
                field = model._meta.get_field(field_name)
                # GenericRelation — validate schema then use plain string.
                if _GenericRelation is not None and isinstance(field, _GenericRelation):
                    if self._is_generic_relation_schema_valid(field, field_name):
                        prefetch_objects.append(field_name)
                    else:
                        logger.warning(
                            "Skipping prefetch for GenericRelation '%s' on %s: "
                            "related model '%s' is missing required columns "
                            "('%s', '%s').  Run 'manage.py migrate' to fix.",
                            field_name,
                            model.__name__,
                            field.related_model.__name__,
                            field.content_type_field_name,
                            field.object_id_field_name,
                        )
                elif isinstance(field, ManyToManyField):
                    prefetch_objects.append(field_name)
                else:
                    related_model = field.related_model
                    prefetch_objects.append(
                        Prefetch(field_name, queryset=related_model._default_manager.all())
                    )
            except FieldDoesNotExist:
                prefetch_objects.append(field_name)

        return prefetch_objects

    @staticmethod
    def _is_generic_relation_schema_valid(gr_field, field_name: str) -> bool:
        """Verify that a GenericRelation's related model has the required columns.

        A GenericRelation depends on two fields in the related model:
        - ``content_type_field_name`` (typically ``content_type``)
        - ``object_id_field_name`` (typically ``object_id``)

        If either is missing (e.g. migration not applied), prefetch_related
        will fail with a ``ProgrammingError`` at query time.

        Args:
            gr_field: The GenericRelation field instance.
            field_name: The accessor name (for logging).

        Returns:
            True if both required fields exist on the related model.
        """
        related_model = gr_field.related_model
        if related_model is None:
            return False

        ct_field_name = getattr(gr_field, "content_type_field_name", "content_type")
        oid_field_name = getattr(gr_field, "object_id_field_name", "object_id")

        try:
            ct_field = related_model._meta.get_field(ct_field_name)
            if not getattr(ct_field, "concrete", False):
                logger.debug(
                    "GenericRelation '%s': content_type field '%s' on %s "
                    "is not concrete.",
                    field_name, ct_field_name, related_model.__name__,
                )
                return False
        except FieldDoesNotExist:
            logger.debug(
                "GenericRelation '%s': content_type field '%s' not found on %s.",
                field_name, ct_field_name, related_model.__name__,
            )
            return False

        try:
            oid_field = related_model._meta.get_field(oid_field_name)
            if not getattr(oid_field, "concrete", False):
                logger.debug(
                    "GenericRelation '%s': object_id field '%s' on %s "
                    "is not concrete.",
                    field_name, oid_field_name, related_model.__name__,
                )
                return False
        except FieldDoesNotExist:
            logger.debug(
                "GenericRelation '%s': object_id field '%s' not found on %s.",
                field_name, oid_field_name, related_model.__name__,
            )
            return False

        return True


# Global optimization manager instances
_optimization_config = QueryOptimizationConfig()
_query_optimizer = QueryOptimizer(_optimization_config)
_optimizer_by_schema: dict[str, QueryOptimizer] = {}


def _build_optimizer_config(schema_name: Optional[str]) -> QueryOptimizationConfig:
    """Build optimizer config from performance settings."""
    from ...config_proxy import get_settings_proxy

    proxy = get_settings_proxy(schema_name)
    perf_settings = proxy.get("performance_settings", {}) or {}

    return QueryOptimizationConfig(
        enable_select_related=perf_settings.get("enable_select_related", True),
        enable_prefetch_related=perf_settings.get("enable_prefetch_related", True),
        max_prefetch_depth=perf_settings.get(
            "max_prefetch_depth", perf_settings.get("max_query_depth", 3)
        ),
        auto_optimize_queries=perf_settings.get("enable_query_optimization", True),
        enable_schema_caching=False,
        enable_query_caching=bool(perf_settings.get("enable_query_caching", False)),
        enable_field_caching=False,
        cache_timeout=perf_settings.get(
            "query_cache_timeout", perf_settings.get("cache_timeout", 300)
        ),
        query_cache_user_specific=bool(
            perf_settings.get("query_cache_user_specific", False)
        ),
        query_cache_scope=perf_settings.get("query_cache_scope", "schema"),
        enable_complexity_analysis=perf_settings.get("enable_query_cost_analysis", False),
        max_query_complexity=perf_settings.get("max_query_complexity", 1000),
        max_query_depth=perf_settings.get("max_query_depth", 10),
        query_timeout=perf_settings.get("query_timeout", 30),
        enable_performance_monitoring=bool(
            perf_settings.get("enable_performance_monitoring", False)
        ),
        log_slow_queries=bool(perf_settings.get("log_slow_queries", False)),
        slow_query_threshold=float(perf_settings.get("slow_query_threshold", 1.0)),
    )


def get_optimizer(schema_name: Optional[str] = None) -> QueryOptimizer:
    """Get a query optimizer instance for a schema (selection-set driven)."""
    if not schema_name:
        return _query_optimizer

    if schema_name not in _optimizer_by_schema:
        config = _build_optimizer_config(schema_name)
        _optimizer_by_schema[schema_name] = QueryOptimizer(
            config, schema_name=schema_name
        )

    return _optimizer_by_schema[schema_name]


def configure_optimization(config: QueryOptimizationConfig) -> None:
    """Configure global optimization settings."""
    global _optimization_config, _query_optimizer
    from .monitor import _performance_monitor, _monitor_by_schema, PerformanceMonitor

    _optimization_config = config
    _query_optimizer = QueryOptimizer(config)
    
    # Update performance monitor as well
    import sys
    monitor_mod = sys.modules.get('rail_django.extensions.optimization.monitor')
    if monitor_mod:
        monitor_mod._performance_monitor = PerformanceMonitor(config)
        monitor_mod._monitor_by_schema.clear()

    _optimizer_by_schema.clear()
    logger.info("Performance optimization configured")
