"""
Aggregation filter applicator methods.

This module provides aggregation-level filter application functionality including:
- Basic aggregation filters (sum, avg, min, max, count)
- Conditional aggregation filters
- Aggregation annotation collection and construction
"""

from typing import Any, Dict, Optional, Type

from django.db import models
from django.db.models import Avg, Count, Max, Min, Q, Sum
from graphql import GraphQLError

from ....utils.hashing import short_hash
from .field_applicator import relation_aggregate


class AggregationFilterApplicatorMixin:
    """
    Mixin for aggregation-level filter application.

    Provides methods for building Q objects and annotations for aggregation
    filters, including both simple aggregations (sum, avg, min, max, count)
    and conditional aggregations.
    """

    def _aggregation_annotation_name(
        self,
        relation_path: str,
        target_field: str,
        agg_type: str,
    ) -> str:
        """
        Build a stable annotation name for aggregation filters.

        Creates a consistent naming pattern for aggregation annotations
        to ensure they can be referenced correctly in Q objects.

        Args:
            relation_path: Path to the relation being aggregated
            target_field: Field being aggregated
            agg_type: Type of aggregation (sum, avg, etc.)

        Returns:
            Annotation name string
        """
        safe_relation = relation_path.replace("__", "_")
        safe_target = (target_field or "id").replace("__", "_")
        return f"{safe_relation}_agg_{safe_target}_{agg_type}"

    def _build_aggregation_q(
        self,
        relation_name: str,
        agg_filter: Dict[str, Any],
        model: Type[models.Model],
        prefix: str = "",
        property_context: Optional[Dict[str, Any]] = None,
    ) -> Q:
        """Build the Q for an ``_agg`` filter and register its annotations."""
        relation = self._require_allowed_relation(model, relation_name)
        target_field = agg_filter.get("field") or "pk"
        self._check_aggregate_path(relation, target_field)
        related_qs = self._get_related_queryset(relation.related_model)
        agg_kwargs: Dict[str, Any] = {}
        if self._is_related_model_scoped(relation.related_model, related_qs):
            agg_kwargs["filter"] = Q(**{f"{relation.name}__in": related_qs})
        path = f"{relation.name}__{target_field}"
        functions = {
            "sum": Sum(path, **agg_kwargs),
            "avg": Avg(path, **agg_kwargs),
            "min": Min(path, **agg_kwargs),
            "max": Max(path, **agg_kwargs),
            "count": Count(path, **agg_kwargs),
            "count_distinct": Count(path, distinct=True, **agg_kwargs),
        }
        q = Q()
        for agg_type, aggregate in functions.items():
            agg_value = agg_filter.get(agg_type)
            if not isinstance(agg_value, dict):
                continue
            name = self._aggregation_annotation_name(
                f"{prefix}{relation_name}", target_field, agg_type
            )
            if property_context is not None:
                property_context["annotations"][name] = relation_aggregate(
                    model, aggregate, prefix
                )
            q &= self._build_numeric_q(name, agg_value)
        return q

    def _check_aggregate_path(self, relation: Any, field_path: str) -> None:
        if field_path not in ("pk", "id") and not self._resolve_filter_path(
            relation.related_model, field_path
        ):
            raise GraphQLError(f"Filter not allowed: {field_path}")

    # =========================================================================
    # Conditional Aggregation Filter Methods
    # =========================================================================

    def _build_conditional_aggregation_q(
        self,
        relation_name: str,
        cond_agg_filter: Dict[str, Any],
        model: Type[models.Model],
        prefix: str = "",
        property_context: Optional[Dict[str, Any]] = None,
    ) -> Q:
        """Build the Q for a ``_cond_agg`` filter and register its annotations."""
        relation = self._require_allowed_relation(model, relation_name)
        target_field = cond_agg_filter.get("field") or "pk"
        self._check_aggregate_path(relation, target_field)

        related_qs = self._get_related_queryset(relation.related_model)
        condition = Q()
        if cond_agg_filter.get("filter"):
            try:
                where_input = self._parse_related_filter_input(
                    cond_agg_filter["filter"]
                )
            except (TypeError, ValueError) as e:
                raise GraphQLError(f"Invalid conditional filter: {e}") from e
            condition = Q(
                **{
                    f"{relation.name}__in": self._filter_related(
                        related_qs, where_input
                    )
                }
            )
        elif self._is_related_model_scoped(relation.related_model, related_qs):
            condition = Q(**{f"{relation.name}__in": related_qs})

        filter_sig = short_hash(
            f"{target_field}:{cond_agg_filter.get('filter')!r}", length=8
        )
        path = f"{relation.name}__{target_field}"
        q = Q()
        for agg_type, function in (("sum", Sum), ("avg", Avg), ("count", Count)):
            agg_value = cond_agg_filter.get(agg_type)
            if not isinstance(agg_value, dict):
                continue
            name = f"{prefix}{relation_name}_cond_{agg_type}_{filter_sig}".replace(
                "__", "_"
            )
            if property_context is not None:
                property_context["annotations"][name] = relation_aggregate(
                    model, function(path, filter=condition), prefix
                )
            q &= self._build_numeric_q(name, agg_value)
        return q
