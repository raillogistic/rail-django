"""
Query building mixin for DatasetExecutionEngine.

This module contains methods for building Django ORM queries including
dimension expressions, filter compilation, and queryset manipulation.
"""

from __future__ import annotations

from typing import Any, Iterable, Optional, Sequence

from django import get_version
from django.contrib.postgres import aggregates as postgres_aggregates
from django.core.exceptions import FieldDoesNotExist
from django.db import connection, models
from django.db.models import (
    Count,
    F,
    FloatField,
    Max,
    Min,
    OuterRef,
    Q,
    Subquery,
    Sum,
    Value,
)
from django.db.models.functions import (
    Cast,
    ExtractDay,
    ExtractMonth,
    ExtractQuarter,
    ExtractWeek,
    ExtractWeekDay,
    ExtractYear,
    Lower,
    NullIf,
    TruncDate,
    TruncDay,
    TruncHour,
    TruncMonth,
    TruncQuarter,
    TruncWeek,
    TruncYear,
    Upper,
)

from ..types import (
    ComputedFieldSpec,
    DimensionSpec,
    FilterSpec,
    MetricSpec,
    ReportingError,
    AGGREGATION_MAP,
    POSTGRES_AGGREGATIONS,
)
from ..utils import _combine_q, _to_filter_list, _to_ordering
from .base import DatasetFilters


class QueryBuilderMixin:
    """
    Mixin providing query building methods for the execution engine.

    These methods handle dimension expressions, filter compilation,
    annotation building, and queryset manipulation.
    """

    def _build_dimension_values(
        self, dimensions: list[DimensionSpec]
    ) -> tuple[dict, list[str]]:
        """
        Build `values()` kwargs for dimensions.

        Returns (values_kwargs, ordering_aliases), where ordering aliases maps
        original field paths to their dimension names when required.
        """

        values_kwargs: dict = {}
        ordering_aliases: list[str] = []
        for dim in dimensions:
            if not dim.field:
                continue
            expr = self._dimension_expression(dim)
            if dim.transform or dim.name != dim.field:
                values_kwargs[dim.name] = expr
                ordering_aliases.append(dim.field)
            else:
                values_kwargs[dim.field] = expr
        return values_kwargs, ordering_aliases

    def _dimension_expression(self, dim: DimensionSpec) -> Any:
        base = F(dim.field)
        transform = (dim.transform or "").strip().lower()
        if not transform:
            return base

        if transform == "lower":
            return Lower(base)
        if transform == "upper":
            return Upper(base)
        if transform == "date":
            return TruncDate(base)

        if transform.startswith("trunc:"):
            grain = transform.split(":", 1)[1].strip()
            trunc_map = {
                "hour": TruncHour,
                "day": TruncDay,
                "week": TruncWeek,
                "month": TruncMonth,
                "quarter": TruncQuarter,
                "year": TruncYear,
            }
            trunc = trunc_map.get(grain)
            if not trunc:
                raise ReportingError(f"Grain temporel non supporte: {grain}")
            return trunc(base)

        extract_map = {
            "year": ExtractYear,
            "quarter": ExtractQuarter,
            "month": ExtractMonth,
            "day": ExtractDay,
            "week": ExtractWeek,
            "weekday": ExtractWeekDay,
        }
        extractor = extract_map.get(transform)
        if extractor:
            return extractor(base)

        raise ReportingError(f"Transformation non supportee: {transform}")

    def _require_postgres_aggregate(self, agg_name: str, class_name: str) -> Any:
        aggregate_cls = getattr(postgres_aggregates, class_name, None)
        if aggregate_cls is None:
            raise ReportingError(
                f"Agregation '{agg_name}' indisponible avec Django {get_version()}."
            )
        return aggregate_cls

    def _build_postgres_aggregation(
        self,
        agg_name: str,
        expr_field: str,
        *,
        filter_q: Optional[Q],
        options: Optional[dict],
    ) -> Any:
        if connection.vendor != "postgresql":
            raise ReportingError(
                f"Agregation '{agg_name}' requiert PostgreSQL."
            )

        options = options or {}
        ordering = _to_ordering(
            options.get("ordering") or options.get("order_by") or options.get("order")
        )
        extra: dict[str, Any] = {}
        if filter_q is not None:
            extra["filter"] = filter_q
        if options.get("distinct"):
            extra["distinct"] = True
        if ordering:
            extra["ordering"] = ordering
        if "default" in options:
            extra["default"] = options.get("default")

        if agg_name == "string_agg":
            delimiter = options.get("delimiter", ", ")
            aggregate_cls = self._require_postgres_aggregate(agg_name, "StringAgg")
            return aggregate_cls(expr_field, delimiter, **extra)
        if agg_name == "array_agg":
            aggregate_cls = self._require_postgres_aggregate(agg_name, "ArrayAgg")
            return aggregate_cls(expr_field, **extra)
        if agg_name == "jsonb_agg":
            aggregate_cls = self._require_postgres_aggregate(agg_name, "JSONBAgg")
            return aggregate_cls(expr_field, **extra)
        if agg_name == "bool_and":
            aggregate_cls = self._require_postgres_aggregate(agg_name, "BoolAnd")
            return aggregate_cls(expr_field, **extra)
        if agg_name == "bool_or":
            aggregate_cls = self._require_postgres_aggregate(agg_name, "BoolOr")
            return aggregate_cls(expr_field, **extra)
        if agg_name == "bit_and":
            aggregate_cls = self._require_postgres_aggregate(agg_name, "BitAnd")
            return aggregate_cls(expr_field, **extra)
        if agg_name == "bit_or":
            aggregate_cls = self._require_postgres_aggregate(agg_name, "BitOr")
            return aggregate_cls(expr_field, **extra)
        if agg_name == "bit_xor":
            aggregate_cls = self._require_postgres_aggregate(agg_name, "BitXor")
            return aggregate_cls(expr_field, **extra)

        raise ReportingError(f"Agregation non supportee: {agg_name}")

    def _build_annotations(
        self,
        metrics: list[MetricSpec],
        *,
        allowed_where_fields: Optional[set[str]] = None,
    ) -> dict[str, Any]:
        annotations: dict[str, Any] = {}
        for metric in metrics:
            agg_name = (metric.aggregation or "sum").lower()
            expr_field = metric.field
            if agg_name in {"count", "distinct_count"} and (
                not expr_field or expr_field == "*"
            ):
                expr_field = "pk"

            options = metric.options or {}
            filter_q = None
            if metric.filter:
                filter_q = self._compile_metric_filter(metric, allowed_where_fields)

            if agg_name == "count":
                annotations[metric.name] = Count(expr_field, filter=filter_q)
                continue

            if agg_name in POSTGRES_AGGREGATIONS:
                if not expr_field:
                    raise ReportingError(
                        f"Agregation '{agg_name}' requiert un champ."
                    )
                annotations[metric.name] = self._build_postgres_aggregation(
                    agg_name, expr_field, filter_q=filter_q, options=options
                )
                continue

            agg_factory = AGGREGATION_MAP.get(agg_name)
            if not agg_factory:
                raise ReportingError(f"Agregation non supportee: {agg_name}")
            annotations[metric.name] = agg_factory(expr_field, filter_q=filter_q)
        return annotations

    def _compile_metric_filter(
        self, metric: MetricSpec, allowed_fields: Optional[set[str]]
    ) -> Optional[Q]:
        """A dropped metric filter would silently count every row: refuse instead."""
        configured = any(metric is item for item in self.metrics)
        raw = DatasetFilters(metric.filter) if configured else metric.filter
        condition, _, warnings = self._compile_filter_tree(
            raw, quick_search="", allowed_fields=allowed_fields
        )
        if warnings:
            raise ReportingError(f"Mesure {metric.name}: {'; '.join(warnings)}")
        return condition

    def _to_many_roots(self, paths: Iterable[Any]) -> set[str]:
        """Return the relations in ``paths`` that yield several rows per record."""
        roots: set[str] = set()
        for path in paths:
            current, hops = self.model, []
            for part in str(path or "").split("__"):
                try:
                    field = current._meta.get_field(part)
                except FieldDoesNotExist:
                    break
                hops.append(part)
                if field.many_to_many or field.one_to_many:
                    roots.add("__".join(hops))
                if not field.is_relation or field.related_model is None:
                    break
                current = field.related_model
        return roots

    def _where_parts(self, node: Any, trusted: bool = False) -> list[Any]:
        """Split a filter tree into the conditions that must all be true."""
        if isinstance(node, DatasetFilters):
            return self._where_parts(node.raw, trusted=True)
        if isinstance(node, dict) and "items" in node:
            operator = str(node.get("op") or node.get("connector") or "and").lower()
            if operator == "and" and not (node.get("negate") or node.get("not")):
                return self._where_parts(node["items"] or [], trusted)
        elif isinstance(node, list) and not any(
            isinstance(item, dict) and str(item.get("connector")).lower() == "or"
            for item in node
        ):
            return [part for item in node for part in self._where_parts(item, trusted)]
        return [DatasetFilters(node) if trusted else node] if node else []

    def _prepare_aggregation(
        self,
        queryset: models.QuerySet,
        *,
        where: Any,
        quick_search: str,
        dimensions: list[DimensionSpec],
        metrics: list[MetricSpec],
        allowed_fields: Optional[set[str]] = None,
    ) -> tuple[models.QuerySet, dict[str, Any], list[FilterSpec], list[str]]:
        """
        Filter the rows and build the metrics so that relations never multiply them.

        Joining orders and payments of one supplier repeats each payment once per
        order. When metrics use different relations, each one is computed per record
        in a subquery, then combined.
        """
        matched, applied, warnings = self._apply_where(
            queryset, where=where, quick_search=quick_search, allowed_fields=allowed_fields
        )
        annotations = self._build_annotations(
            metrics,
            allowed_where_fields=allowed_fields
            or {spec.field for spec in [*dimensions, *metrics] if spec.field},
        )

        # Grouping by a relation repeats the record on purpose: once per group.
        grouped = self._to_many_roots(dim.field for dim in dimensions)
        filter_fields = [spec.field for spec in applied]
        if quick_search:
            filter_fields += self._get_quick_fields()
        filtered = self._to_many_roots(filter_fields) - grouped
        metric_roots = [
            self._to_many_roots(
                [metric.field]
                + [spec.field for spec in self._flatten_filter_tree(metric.filter)]
            )
            - grouped
            for metric in metrics
        ]
        if all(roots == metric_roots[0] for roots in metric_roots) and (
            not metric_roots or filtered <= metric_roots[0]
        ):
            return matched, annotations, applied, warnings

        parts = []
        for part in self._where_parts(where):
            condition = self._compile_filter_tree(
                part, quick_search="", allowed_fields=allowed_fields
            )[0]
            roots = self._to_many_roots(
                spec.field for spec in self._flatten_filter_tree(part)
            )
            if condition is not None and roots:
                parts.append((condition, roots))

        def conditions_on(relations: set[str]) -> Q:
            combined = Q()
            for condition, roots in parts:
                if roots <= relations:
                    combined &= condition
            return combined

        for metric, roots in zip(metrics, metric_roots):
            if not roots:
                continue
            per_record = self._metric_per_record(
                metric, annotations[metric.name], conditions_on(roots)
            )
            if per_record is None:
                warnings.append(
                    f"Mesure {metric.name}: agregation '{metric.aggregation}' non "
                    "separable, les totaux peuvent etre multiplies."
                )
            else:
                annotations[metric.name] = per_record

        if filtered:
            matched = queryset.filter(
                pk__in=matched.order_by().values("pk")
            ).filter(conditions_on(grouped))
        return matched, annotations, applied, warnings

    def _metric_per_record(
        self, metric: MetricSpec, aggregate: Any, condition: Q
    ) -> Optional[Any]:
        """Compute a metric for each record alone, then combine the records."""

        def per_record(expression: Any) -> Subquery:
            return Subquery(
                self.model._base_manager.filter(pk=OuterRef("pk"))
                .filter(condition)
                .order_by()
                .values("pk")
                .annotate(_rail_value=expression)
                .values("_rail_value")
            )

        name = (metric.aggregation or "sum").lower()
        if name in {"count", "sum"}:
            return Sum(per_record(aggregate))
        if name in {"min", "max"}:
            return (Min if name == "min" else Max)(per_record(aggregate))
        if name == "avg":
            options = {"filter": aggregate.filter}
            return Cast(
                Sum(per_record(Sum(metric.field, **options))), FloatField()
            ) / NullIf(Sum(per_record(Count(metric.field, **options))), Value(0))
        if name == "distinct_count" and self._belongs_to_one_record(metric.field):
            return Sum(per_record(aggregate))
        return None

    def _belongs_to_one_record(self, path: str) -> bool:
        """True for ``orders__id``: an order has one supplier, so counts can be added."""
        current = self.model
        *relations, last = str(path or "").split("__")
        for part in relations:
            field = current._meta.get_field(part)
            if not field.one_to_many:
                return False
            current = field.related_model
        return last in ("pk", current._meta.pk.name)

    def _get_quick_fields(self) -> list[str]:
        meta_quick = (self.dataset.metadata or {}).get("quick_fields") or []
        if meta_quick:
            return [str(field) for field in meta_quick]
        if self.dimensions:
            return [dim.field for dim in self.dimensions[:3]]
        return []

    def _compile_filter_specs(
        self,
        specs: Sequence[FilterSpec],
        *,
        warnings: list[str],
        allowed_fields: set[str],
        allowed_lookups: set[str],
    ) -> Optional[Q]:
        combined: Optional[Q] = None
        for spec in specs:
            lookup = (spec.lookup or "exact").lower()
            if lookup not in allowed_lookups or "__" in lookup:
                warnings.append(f"Lookup non autorise: {lookup}")
                continue

            field_path = str(spec.field)
            if field_path not in allowed_fields and not self._is_allowed_where_field(
                field_path
            ):
                warnings.append(f"Champ non autorise: {field_path}")
                continue

            try:
                condition = Q(**{f"{field_path}__{lookup}": spec.value})
            except Exception as exc:
                warnings.append(f"Filtre ignore ({field_path}): {exc}")
                continue

            if spec.negate:
                condition = ~condition

            if combined is None:
                combined = condition
            else:
                combined = (
                    (combined | condition)
                    if spec.connector == "or"
                    else (combined & condition)
                )
        return combined

    def _flatten_filter_tree(self, raw: Any) -> list[FilterSpec]:
        if raw is None:
            return []
        if isinstance(raw, DatasetFilters):
            return self._flatten_filter_tree(raw.raw)
        if isinstance(raw, FilterSpec):
            return [raw]
        if isinstance(raw, list):
            flattened: list[FilterSpec] = []
            for item in raw:
                flattened.extend(self._flatten_filter_tree(item))
            return flattened
        if isinstance(raw, dict):
            if "items" in raw:
                return self._flatten_filter_tree(raw.get("items") or [])
            if "field" in raw:
                return _to_filter_list([raw])
        return []

    def _compile_filter_tree(
        self,
        raw_filters: Any,
        *,
        quick_search: str,
        allowed_fields: Optional[set[str]] = None,
        allowed_lookups: Optional[set[str]] = None,
    ) -> tuple[Optional[Q], list[FilterSpec], list[str]]:
        warnings: list[str] = []
        allowed_fields = allowed_fields or self._allowed_where_fields()
        allowed_lookups = allowed_lookups or self._allowed_lookups()

        compiled = self._compile_filter_node(
            raw_filters,
            warnings=warnings,
            allowed_fields=allowed_fields,
            allowed_lookups=allowed_lookups,
        )

        quick_fields = self._get_quick_fields()
        if quick_search and quick_fields:
            quick_q = Q()
            for field_name in quick_fields:
                quick_q |= Q(**{f"{field_name}__icontains": quick_search})
            compiled = quick_q if compiled is None else (compiled & quick_q)

        return compiled, self._flatten_filter_tree(raw_filters), warnings

    def _compile_filter_node(
        self,
        node: Any,
        *,
        warnings: list[str],
        allowed_fields: set[str],
        allowed_lookups: set[str],
    ) -> Optional[Q]:
        if node is None:
            return None
        if isinstance(node, DatasetFilters):
            problems: list[str] = []
            raw = node.raw
            condition = self._compile_filter_node(
                raw,
                warnings=problems,
                allowed_fields={
                    spec.field
                    for spec in self._flatten_filter_tree(raw)
                    if spec.field in self._allowed_where_fields()
                    or self._validate_field_path(spec.field)
                },
                allowed_lookups=allowed_lookups,
            )
            if problems:
                raise ReportingError(f"Filtre du dataset invalide: {'; '.join(problems)}")
            return condition
        if isinstance(node, FilterSpec):
            return self._compile_filter_specs(
                [node],
                warnings=warnings,
                allowed_fields=allowed_fields,
                allowed_lookups=allowed_lookups,
            )
        if isinstance(node, list):
            if all(isinstance(item, FilterSpec) for item in node):
                return self._compile_filter_specs(
                    node,
                    warnings=warnings,
                    allowed_fields=allowed_fields,
                    allowed_lookups=allowed_lookups,
                )
            if all(isinstance(item, dict) and "field" in item for item in node):
                return self._compile_filter_specs(
                    _to_filter_list(node),
                    warnings=warnings,
                    allowed_fields=allowed_fields,
                    allowed_lookups=allowed_lookups,
                )
            compiled_children = [
                child
                for child in (
                    self._compile_filter_node(
                        item,
                        warnings=warnings,
                        allowed_fields=allowed_fields,
                        allowed_lookups=allowed_lookups,
                    )
                    for item in node
                )
                if child is not None
            ]
            return _combine_q(compiled_children, op="and")
        if isinstance(node, dict):
            if "items" in node:
                op = str(node.get("op") or node.get("connector") or "and").lower()
                negate = bool(node.get("negate") or node.get("not"))
                compiled_children = [
                    child
                    for child in (
                        self._compile_filter_node(
                            item,
                            warnings=warnings,
                            allowed_fields=allowed_fields,
                            allowed_lookups=allowed_lookups,
                        )
                        for item in (node.get("items") or [])
                    )
                    if child is not None
                ]
                compiled = _combine_q(compiled_children, op=op)
                return (~compiled) if (negate and compiled is not None) else compiled
            if "field" in node:
                specs = _to_filter_list([node])
                return self._compile_filter_specs(
                    specs,
                    warnings=warnings,
                    allowed_fields=allowed_fields,
                    allowed_lookups=allowed_lookups,
                )
        return None

    def _apply_where(
        self,
        queryset: models.QuerySet,
        *,
        where: Any,
        quick_search: str,
        allowed_fields: Optional[set[str]] = None,
    ) -> tuple[models.QuerySet, list[FilterSpec], list[str]]:
        q, flat, warnings = self._compile_filter_tree(
            where,
            quick_search=quick_search,
            allowed_fields=allowed_fields,
        )
        if q is None:
            return queryset, flat, warnings
        return queryset.filter(q), flat, warnings

    # _apply_computed_fields is inherited from DatasetExecutionEngineBase

    def describe_columns_for(
        self,
        dimensions: list[DimensionSpec],
        metrics: list[MetricSpec],
        computed_fields: list[ComputedFieldSpec],
    ) -> list[dict[str, Any]]:
        columns: list[dict[str, Any]] = []
        for dim in dimensions:
            columns.append(
                {
                    "name": dim.name,
                    "label": dim.label or dim.name,
                    "kind": "dimension",
                    "help_text": dim.help_text,
                    "field": dim.field,
                    "transform": dim.transform,
                }
            )
        for metric in metrics:
            columns.append(
                {
                    "name": metric.name,
                    "label": metric.label or metric.name,
                    "kind": "metric",
                    "help_text": metric.help_text,
                    "format": metric.format,
                    "field": metric.field,
                    "aggregation": metric.aggregation,
                    "options": metric.options,
                }
            )
        for computed in computed_fields:
            columns.append(
                {
                    "name": computed.name,
                    "label": computed.label or computed.name,
                    "kind": "computed",
                    "help_text": computed.help_text,
                    "stage": computed.stage,
                }
            )
        return columns

    def describe_columns(self) -> list[dict[str, Any]]:
        return self.describe_columns_for(
            self.dimensions, self.metrics, self.computed_fields
        )


__all__ = ["QueryBuilderMixin"]
