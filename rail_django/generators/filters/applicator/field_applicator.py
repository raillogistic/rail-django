"""
Field-level filter applicator methods for regular fields, count, computed, array, and FTS filters.
"""

import logging
import re
from datetime import date, datetime, timedelta
from typing import Any, Dict, Optional, Type

from django.db import models
from django.db.models import Count, Exists, F, OuterRef, Q, Subquery
from django.core.exceptions import FieldDoesNotExist
from django.utils import timezone
from graphql import GraphQLError

logger = logging.getLogger(__name__)
DEFAULT_MAX_REGEX_LENGTH = 500


def relation_aggregate(
    model: Type[models.Model], aggregate: Any, prefix: str = ""
) -> Subquery:
    """Aggregate a relation per parent, so several aggregates never multiply."""
    return Subquery(
        model._default_manager.filter(pk=OuterRef(f"{prefix}pk"))
        .order_by()
        .values("pk")
        .annotate(_rail_value=aggregate)
        .values("_rail_value")
    )


class FieldFilterApplicatorMixin:
    """Mixin for field-level filter application."""

    def _build_field_q(
        self,
        field_name: str,
        filter_value: Dict[str, Any],
        model: Type[models.Model],
        prefix: str = "",
        property_context: Optional[Dict[str, Any]] = None,
    ) -> Q:
        """Build a Q object for a field filter."""
        from ..security import FilterSecurityError, validate_regex_pattern

        q = Q()
        outer_prefix = prefix
        to_many_check_name = field_name[:-4] if field_name.endswith("_rel") else field_name
        if self._is_to_many(model, to_many_check_name):
            # A join would repeat the parent once per matching related row.
            prefix = ""
        full_field_path = f"{prefix}{field_name}" if prefix else field_name

        # Handle relation suffixes
        if field_name.endswith("_rel"):
            relation_name = field_name[:-4]
            relation_field = self._require_allowed_relation(model, relation_name)
            related_model = getattr(relation_field, "related_model", model)
            related_qs = self._get_related_queryset(related_model)
            if self._is_to_many(model, relation_name):
                matching = self._filter_related(related_qs, filter_value)
                return self._match_parents(
                    model,
                    outer_prefix,
                    Q(**{f"{relation_field.name}__in": matching}),
                )
            rel_q = self._build_q_from_where(
                filter_value,
                related_model,
                f"{outer_prefix}{relation_name}__",
                property_context=property_context,
            )
            if self._is_related_model_scoped(related_model, related_qs):
                rel_q &= Q(**{f"{outer_prefix}{relation_name}__in": related_qs})
            return rel_q

        for suffix in ("_some", "_every", "_none"):
            if field_name.endswith(suffix):
                return self._build_relation_q(
                    field_name[: -len(suffix)], suffix, filter_value, model, prefix
                )

        if field_name.endswith("_cond_agg"):
            return self._build_conditional_aggregation_q(
                field_name[:-9], filter_value, model, prefix, property_context
            )

        if field_name.endswith("_agg"):
            return self._build_aggregation_q(
                field_name[:-4], filter_value, model, prefix, property_context
            )

        # Check ArrayField
        try:
            field_obj = model._meta.get_field(field_name)
            try:
                from django.contrib.postgres.fields import ArrayField

                if isinstance(field_obj, ArrayField):
                    if not self._is_filter_field_allowed(model, field_name):
                        raise GraphQLError(f"Filter not allowed: {field_name}")
                    return self._build_array_field_q(full_field_path, filter_value)
            except ImportError:
                pass
        except FieldDoesNotExist:
            pass

        # Count filter
        if field_name.endswith("_count"):
            is_real_field = False
            try:
                model._meta.get_field(field_name)
                is_real_field = True
            except FieldDoesNotExist:
                pass
            if not is_real_field:
                return self._build_count_q(
                    field_name[:-6], filter_value, model, prefix, property_context
                )

        if (
            prefix == ""
            and self._is_property_field(model, field_name)
            and property_context is not None
        ):
            if not self._is_filter_field_allowed(model, field_name):
                raise GraphQLError(f"Filter not allowed: {field_name}")
            return self._build_property_q(
                field_name,
                filter_value,
                property_context=property_context,
            )

        if not self._is_filter_field_allowed(model, field_name):
            raise GraphQLError(f"Filter not allowed: {field_name}")

        # Regular field filter
        for op, op_value in filter_value.items():
            if op_value is None:
                continue
            lookup = self._get_lookup_for_operator(op)
            if not lookup:
                raise GraphQLError(f"Unknown filter operator: {field_name}.{op}")

            # Validate regex patterns
            if lookup in ("regex", "iregex"):
                max_regex_len = DEFAULT_MAX_REGEX_LENGTH
                reject_unsafe = True
                if self.filtering_settings:
                    max_regex_len = getattr(
                        self.filtering_settings, "max_regex_length", max_regex_len
                    )
                    reject_unsafe = getattr(
                        self.filtering_settings, "reject_unsafe_regex", True
                    )
                try:
                    op_value = validate_regex_pattern(
                        op_value, max_length=max_regex_len, check_redos=reject_unsafe
                    )
                except FilterSecurityError as e:
                    # Dropping the condition would return every row.
                    raise GraphQLError(str(e)) from e

            if (
                lookup == "between"
                and isinstance(op_value, list)
                and len(op_value) == 2
            ):
                q &= Q(**{f"{full_field_path}__gte": op_value[0]})
                q &= Q(**{f"{full_field_path}__lte": op_value[1]})
            elif lookup in (
                "today",
                "yesterday",
                "this_week",
                "past_week",
                "this_month",
                "past_month",
                "this_year",
                "past_year",
            ):
                if op_value:
                    field = self._get_relation_field(model, field_name)
                    date_q = self._build_temporal_q(
                        full_field_path,
                        lookup,
                        date_only=isinstance(field, models.DateField)
                        and not isinstance(field, models.DateTimeField),
                    )
                    if date_q:
                        q &= date_q
            elif lookup == "in":
                q &= Q(**{f"{full_field_path}__in": op_value})
            elif lookup == "not_in":
                q &= ~Q(**{f"{full_field_path}__in": op_value})
            elif lookup == "neq":
                q &= ~Q(**{f"{full_field_path}__exact": op_value})
            else:
                q &= Q(**{f"{full_field_path}__{lookup}": op_value})
        if q and self._is_to_many(model, field_name):
            return self._match_parents(model, outer_prefix, q)
        return q

    def _is_to_many(self, model: Type[models.Model], field_path: str) -> bool:
        """Return True when a field path crosses a to-many relation."""
        for part in field_path.split("__"):
            field = self._get_relation_field(model, part)
            if field is None:
                return False
            if getattr(field, "many_to_many", False) or getattr(
                field, "one_to_many", False
            ):
                return True
            model = getattr(field, "related_model", None)
            if model is None:
                return False
        return False

    def _match_parents(
        self, model: Type[models.Model], prefix: str, condition: Q
    ) -> Q:
        """Match rows of ``model`` (reached through ``prefix``) without duplicating them."""
        return Q(
            Exists(
                model._default_manager.filter(pk=OuterRef(f"{prefix}pk")).filter(condition)
            )
        )

    def _require_relation(self, model: Type[models.Model], name: str) -> Any:
        relation = self._get_relation_field(model, name)
        if relation is None or getattr(relation, "related_model", None) is None:
            raise GraphQLError(f"Unknown relation in filter: {name}")
        return relation

    def _build_relation_q(
        self,
        relation_name: str,
        quantifier: str,
        where_input: Dict[str, Any],
        model: Type[models.Model],
        prefix: str,
    ) -> Q:
        """Build a ``_some`` / ``_every`` / ``_none`` condition as a subquery."""
        relation = self._require_allowed_relation(model, relation_name)
        related = self._get_related_queryset(relation.related_model)
        matching = self._filter_related(related, where_input)

        def has(queryset: models.QuerySet) -> Q:
            return self._match_parents(
                model, prefix, Q(**{f"{relation.name}__in": queryset})
            )

        if quantifier == "_some":
            return has(matching)
        if quantifier == "_none":
            return ~has(matching)
        return has(related) & ~has(related.exclude(pk__in=matching.values("pk")))

    def _is_property_field(self, model: Type[models.Model], field_name: str) -> bool:
        try:
            model._meta.get_field(field_name)
            return False
        except FieldDoesNotExist:
            descriptor = getattr(model, field_name, None)
            return isinstance(descriptor, property)

    def _build_property_q(
        self,
        field_name: str,
        filter_value: Dict[str, Any],
        *,
        property_context: Dict[str, Any],
    ) -> Q:
        base_queryset = property_context.get("queryset")
        if base_queryset is None:
            return Q()

        cache = property_context.setdefault("cache", {})
        cache_key = (
            field_name,
            self._freeze_filter_value(filter_value),
        )
        if cache_key not in cache:
            max_results = getattr(
                self.filtering_settings,
                "max_property_filtering_results",
                2000,
            )
            candidate_count = property_context.get("candidate_count")
            if candidate_count is None:
                candidate_count = base_queryset.count()
                property_context["candidate_count"] = candidate_count
            if candidate_count > max_results:
                raise GraphQLError(
                    f"Property filters are limited to {max_results} candidate rows. "
                    "Use a database field or computed filter for larger datasets."
                )

            matching_ids: list[Any] = []
            # A property may read columns the optimizer left out.
            for instance in base_queryset.defer(None):
                try:
                    value = getattr(instance, field_name)
                except Exception:
                    continue
                if self._property_value_matches(value, filter_value):
                    matching_ids.append(getattr(instance, "pk", None))
            cache[cache_key] = [pk for pk in matching_ids if pk is not None]

        return Q(pk__in=cache[cache_key])

    def _freeze_filter_value(self, value: Any) -> Any:
        if isinstance(value, dict):
            return tuple(
                (str(k), self._freeze_filter_value(v))
                for k, v in sorted(value.items(), key=lambda item: str(item[0]))
            )
        if isinstance(value, (list, tuple)):
            return tuple(self._freeze_filter_value(item) for item in value)
        if isinstance(value, set):
            return tuple(
                sorted(
                    (self._freeze_filter_value(item) for item in value),
                    key=lambda item: str(item),
                )
            )
        return value

    def _normalize_operator_name(self, operator: str) -> str:
        raw = str(operator or "").strip()
        if not raw:
            return raw
        snake = re.sub(r"(?<!^)(?=[A-Z])", "_", raw).lower()
        return snake

    def _property_value_matches(
        self,
        value: Any,
        filter_value: Dict[str, Any],
    ) -> bool:
        from ..security import FilterSecurityError, validate_regex_pattern

        for operator, raw_operand in filter_value.items():
            if raw_operand is None:
                continue

            normalized_operator = self._normalize_operator_name(operator)
            lookup = self._get_lookup_for_operator(normalized_operator)
            if not lookup:
                lookup = self._get_lookup_for_operator(str(operator))
            if not lookup:
                continue

            operand = raw_operand
            if lookup in ("regex", "iregex"):
                max_regex_len = DEFAULT_MAX_REGEX_LENGTH
                reject_unsafe = True
                if self.filtering_settings:
                    max_regex_len = getattr(
                        self.filtering_settings,
                        "max_regex_length",
                        max_regex_len,
                    )
                    reject_unsafe = getattr(
                        self.filtering_settings,
                        "reject_unsafe_regex",
                        True,
                    )
                try:
                    operand = validate_regex_pattern(
                        operand,
                        max_length=max_regex_len,
                        check_redos=reject_unsafe,
                    )
                except FilterSecurityError:
                    return False

            if not self._evaluate_property_lookup(value, lookup, operand):
                return False

        return True

    def _evaluate_property_lookup(
        self,
        value: Any,
        lookup: str,
        operand: Any,
    ) -> bool:
        if lookup == "exact":
            return value == operand
        if lookup == "neq":
            return value != operand
        if lookup == "gt":
            try:
                return value > operand
            except Exception:
                return False
        if lookup == "gte":
            try:
                return value >= operand
            except Exception:
                return False
        if lookup == "lt":
            try:
                return value < operand
            except Exception:
                return False
        if lookup == "lte":
            try:
                return value <= operand
            except Exception:
                return False
        if lookup == "contains":
            if value is None:
                return False
            if isinstance(value, (list, tuple, set)):
                return operand in value
            return str(operand) in str(value)
        if lookup == "icontains":
            if value is None:
                return False
            return str(operand).lower() in str(value).lower()
        if lookup == "startswith":
            if value is None:
                return False
            return str(value).startswith(str(operand))
        if lookup == "istartswith":
            if value is None:
                return False
            return str(value).lower().startswith(str(operand).lower())
        if lookup == "endswith":
            if value is None:
                return False
            return str(value).endswith(str(operand))
        if lookup == "iendswith":
            if value is None:
                return False
            return str(value).lower().endswith(str(operand).lower())
        if lookup == "in":
            if not isinstance(operand, (list, tuple, set)):
                return False
            return value in operand
        if lookup == "not_in":
            if not isinstance(operand, (list, tuple, set)):
                return False
            return value not in operand
        if lookup == "isnull":
            return (value is None) == bool(operand)
        if lookup == "regex":
            if value is None:
                return False
            try:
                return re.search(str(operand), str(value)) is not None
            except re.error:
                return False
        if lookup == "iregex":
            if value is None:
                return False
            try:
                return (
                    re.search(str(operand), str(value), flags=re.IGNORECASE) is not None
                )
            except re.error:
                return False
        if lookup == "between":
            if not isinstance(operand, (list, tuple)) or len(operand) != 2:
                return False
            lower, upper = operand
            try:
                return value >= lower and value <= upper
            except Exception:
                return False
        if lookup == "year":
            if value is None or not hasattr(value, "year"):
                return False
            try:
                return int(value.year) == int(operand)
            except Exception:
                return False
        if lookup == "month":
            if value is None or not hasattr(value, "month"):
                return False
            try:
                return int(value.month) == int(operand)
            except Exception:
                return False
        if lookup == "day":
            if value is None or not hasattr(value, "day"):
                return False
            try:
                return int(value.day) == int(operand)
            except Exception:
                return False
        if lookup == "week_day":
            if value is None or not hasattr(value, "isoweekday"):
                return False
            try:
                django_week_day = (int(value.isoweekday()) % 7) + 1
                return django_week_day == int(operand)
            except Exception:
                return False
        if lookup == "hour":
            if value is None or not hasattr(value, "hour"):
                return False
            try:
                return int(value.hour) == int(operand)
            except Exception:
                return False
        if lookup == "date":
            if value is None:
                return False
            if isinstance(value, datetime):
                candidate = value.date()
            elif isinstance(value, date):
                candidate = value
            else:
                return False
            if isinstance(operand, datetime):
                expected = operand.date()
            elif isinstance(operand, date):
                expected = operand
            else:
                return False
            return candidate == expected
        if lookup == "today":
            if not operand:
                return True
            today = self._local_now().date()
            if isinstance(value, datetime):
                return self._local_date(value) == today
            if isinstance(value, date):
                return value == today
            return False
        if lookup == "yesterday":
            if not operand:
                return True
            yesterday = self._local_now().date() - timedelta(days=1)
            if isinstance(value, datetime):
                return self._local_date(value) == yesterday
            if isinstance(value, date):
                return value == yesterday
            return False
        return False

    @staticmethod
    def _local_date(value: datetime) -> date:
        return (timezone.localtime(value) if timezone.is_aware(value) else value).date()

    def _build_numeric_q(self, field_path: str, filter_value: Dict[str, Any]) -> Q:
        """Build Q object for numeric-like filters."""
        q = Q()
        for op, op_value in filter_value.items():
            if op_value is None:
                continue
            lookup = self._get_lookup_for_operator(op)
            if not lookup:
                continue
            if (
                lookup == "between"
                and isinstance(op_value, list)
                and len(op_value) == 2
            ):
                q &= Q(**{f"{field_path}__gte": op_value[0]})
                q &= Q(**{f"{field_path}__lte": op_value[1]})
            elif lookup == "in":
                q &= Q(**{f"{field_path}__in": op_value})
            elif lookup == "not_in":
                q &= ~Q(**{f"{field_path}__in": op_value})
            elif lookup == "neq":
                q &= ~Q(**{f"{field_path}__exact": op_value})
            else:
                q &= Q(**{f"{field_path}__{lookup}": op_value})
        return q

    def _build_count_q(
        self,
        relation_name: str,
        filter_value: Dict[str, Any],
        model: Type[models.Model],
        prefix: str = "",
        property_context: Optional[Dict[str, Any]] = None,
    ) -> Q:
        """Build Q object for count filter."""
        relation = self._require_allowed_relation(model, relation_name)
        related_qs = self._get_related_queryset(relation.related_model)
        count_kwargs: Dict[str, Any] = {}
        if self._is_related_model_scoped(relation.related_model, related_qs):
            count_kwargs["filter"] = Q(**{f"{relation.name}__in": related_qs})
        name = f"{prefix}{relation_name}_count_annotation".replace("__", "_")
        if property_context is not None:
            property_context["annotations"][name] = relation_aggregate(
                model, Count(relation.name, **count_kwargs), prefix
            )
        return self._build_numeric_q(name, filter_value)

    def prepare_queryset_for_computed_filters(
        self,
        queryset: models.QuerySet,
        where_input: Dict[str, Any],
        model: Type[models.Model],
    ) -> models.QuerySet:
        """Prepare queryset with annotations for computed fields."""
        try:
            from ....core.meta import get_model_graphql_meta

            graphql_meta = get_model_graphql_meta(model)
            computed_defs = getattr(graphql_meta, "computed_filters", {})
        except Exception:
            return queryset
        if not computed_defs:
            return queryset

        def collect_keys(d, keys):
            for k, v in d.items():
                keys.add(k)
                if isinstance(v, dict):
                    collect_keys(v, keys)
                elif isinstance(v, list):
                    for item in v:
                        if isinstance(item, dict):
                            collect_keys(item, keys)

        used_keys = set()
        collect_keys(where_input, used_keys)
        annotations = {}
        for field_name, definition in computed_defs.items():
            if field_name in used_keys:
                expression = definition.get("expression")
                if expression:
                    annotations[field_name] = expression
        if annotations:
            queryset = queryset.annotate(**annotations)
        return queryset

    def _build_array_field_q(self, field_name: str, array_filter: Dict[str, Any]) -> Q:
        """Build Q object for PostgreSQL ArrayField filters."""
        q = Q()
        if array_filter.get("contains"):
            q &= Q(**{f"{field_name}__contains": array_filter["contains"]})
        if array_filter.get("contained_by"):
            q &= Q(**{f"{field_name}__contained_by": array_filter["contained_by"]})
        if array_filter.get("overlaps"):
            q &= Q(**{f"{field_name}__overlap": array_filter["overlaps"]})
        if array_filter.get("is_null") is not None:
            q &= Q(**{f"{field_name}__isnull": array_filter["is_null"]})
        return q

    def _build_fts_q(
        self, search_input: Dict[str, Any], model: Type[models.Model]
    ) -> tuple[Q, Dict[str, Any]]:
        """Build full-text search Q object and annotations."""
        from django.db import connection

        query_text = (
            search_input.get("query") if isinstance(search_input, dict) else None
        )
        if not query_text:
            return Q(), {}

        fields = search_input.get("fields") if isinstance(search_input, dict) else None
        if isinstance(fields, str):
            fields = [fields]
        if fields is None:
            fields = self._get_quick_mixin().get_default_quick_filter_fields(model)
        fields = [
            field_path
            for field_path in fields
            if isinstance(field_path, str)
            and field_path
            and self._resolve_filter_path(model, field_path)
        ]
        if not fields:
            return Q(), {}

        config = search_input.get("config") or (
            self.filtering_settings.fts_config if self.filtering_settings else "english"
        )
        search_type = search_input.get("search_type") or (
            self.filtering_settings.fts_search_type
            if self.filtering_settings
            else "websearch"
        )
        if search_type is not None and not isinstance(search_type, str):
            search_type = getattr(search_type, "value", str(search_type))
        rank_threshold = search_input.get("rank_threshold")
        if rank_threshold is None and self.filtering_settings:
            rank_threshold = self.filtering_settings.fts_rank_threshold

        if connection.vendor == "postgresql":
            try:
                from django.contrib.postgres.search import (
                    SearchQuery,
                    SearchRank,
                    SearchVector,
                )

                vector = SearchVector(*fields, config=config)
                query = SearchQuery(query_text, config=config, search_type=search_type)
                annotations = {
                    "_search_vector": vector,
                }
                q = Q(_search_vector=query)
                if rank_threshold is not None:
                    annotations["_search_rank"] = SearchRank(vector, query)
                    q &= Q(_search_rank__gte=rank_threshold)
                return q, annotations
            except (ImportError, TypeError, ValueError) as e:
                logger.debug(f"Full-text search setup failed, falling back: {e}")

        fallback_q = Q()
        for field_path in fields:
            field = self._get_quick_mixin()._get_field_from_path(model, field_path)
            if field and isinstance(
                field, (models.CharField, models.TextField, models.EmailField)
            ):
                fallback_q |= Q(**{f"{field_path}__icontains": query_text})
        return fallback_q, {}

    def _build_field_compare_q(
        self,
        compare_filter: Dict[str, Any],
        model: Type[models.Model],
    ) -> Q:
        """Build Q object for F() expression field comparisons."""
        q = Q()
        left_field = compare_filter.get("left")
        operator = compare_filter.get("operator")
        right_field = compare_filter.get("right")
        if not left_field or not operator or not right_field:
            return q

        if hasattr(operator, "value"):
            operator = operator.value

        if not self._resolve_filter_path(model, left_field):
            return q
        if not self._resolve_filter_path(model, right_field):
            return q

        right_expr = F(right_field)
        multiplier = compare_filter.get("right_multiplier")
        if multiplier is not None:
            right_expr = right_expr * multiplier
        offset = compare_filter.get("right_offset")
        if offset is not None:
            right_expr = right_expr + offset

        operator_map = {
            "eq": "exact",
            "neq": "exact",
            "gt": "gt",
            "gte": "gte",
            "lt": "lt",
            "lte": "lte",
        }
        lookup = operator_map.get(operator)
        if not lookup:
            return q

        if operator == "neq":
            return ~Q(**{f"{left_field}__{lookup}": right_expr})
        return Q(**{f"{left_field}__{lookup}": right_expr})
