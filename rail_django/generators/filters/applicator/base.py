"""
Base filter applicator with core logic for applying nested filter inputs to Django querysets.
"""
import contextvars
import logging
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Type

from django.db import models
from django.db.models import Q
from django.core.exceptions import FieldDoesNotExist
from django.utils import timezone

logger = logging.getLogger(__name__)

DEFAULT_MAX_FILTER_DEPTH = 10
DEFAULT_MAX_FILTER_CLAUSES = 100
_ACTIVE_FILTER_INFO: contextvars.ContextVar[Any] = contextvars.ContextVar(
    "_rail_active_filter_info", default=None
)


class BaseFilterApplicatorMixin:
    """Base mixin providing core filter applicator functionality."""

    def __init__(self, schema_name: str = "default"):
        """Initialize the filter applicator with schema name for settings."""
        self.schema_name = schema_name
        self._quick_mixin = None
        self._include_mixin = None
        self._historical_mixin = None
        try:
            from ....core.settings import FilteringSettings
            self.filtering_settings = FilteringSettings.from_schema(self.schema_name)
        except (ImportError, AttributeError, KeyError):
            self.filtering_settings = None

    def _get_quick_mixin(self):
        """Get or create the quick filter mixin instance."""
        if self._quick_mixin is None:
            from ..mixins import QuickFilterMixin
            self._quick_mixin = QuickFilterMixin()
        return self._quick_mixin

    def _get_include_mixin(self):
        """Get or create the include filter mixin instance."""
        if self._include_mixin is None:
            from ..mixins import IncludeFilterMixin
            self._include_mixin = IncludeFilterMixin()
        return self._include_mixin

    def _get_historical_mixin(self):
        """Get or create the historical model mixin instance."""
        if self._historical_mixin is None:
            from ..mixins import HistoricalModelMixin
            self._historical_mixin = HistoricalModelMixin()
        return self._historical_mixin

    def _get_related_queryset(
        self, related_model: Type[models.Model], info: Any = None
    ) -> models.QuerySet:
        active_info = info if info is not None else _ACTIVE_FILTER_INFO.get()
        if active_info is not None:
            from ....generators.related_access import get_visible_queryset

            return get_visible_queryset(
                active_info,
                related_model,
                schema_name=self.schema_name,
                operation="list",
                enforce_access=True,
            )
        return related_model._default_manager.all()

    def _is_related_model_scoped(
        self, related_model: Type[models.Model], related_qs: models.QuerySet
    ) -> bool:
        if getattr(related_qs, "_rail_tenant_filter", None) is not None:
            return True
        graphql_meta = self._get_graphql_meta(related_model)
        return bool(graphql_meta and graphql_meta.has_custom_resolver("list"))

    def _get_graphql_meta(self, model: Optional[Type[models.Model]]) -> Any:
        if model is None:
            return None

        try:
            from ....core.meta import get_model_graphql_meta

            return get_model_graphql_meta(model)
        except Exception:
            return None

    def _get_filter_roots(self, model: Optional[Type[models.Model]]) -> Optional[set[str]]:
        graphql_meta = self._get_graphql_meta(model)
        filtering = getattr(graphql_meta, "filtering", None)
        configured_fields = getattr(filtering, "fields", {}) or {}
        if not configured_fields:
            return None

        return {
            str(field_path).split("__", 1)[0]
            for field_path in configured_fields.keys()
            if field_path
        }

    def _get_field_access_name(self, field: Any, fallback: str) -> str:
        accessor = getattr(field, "get_accessor_name", None)
        if callable(accessor):
            accessor_name = accessor()
            if accessor_name:
                return accessor_name
        return getattr(field, "name", fallback) or fallback

    def _is_filter_field_allowed(
        self,
        model: Optional[Type[models.Model]],
        field_name: str,
    ) -> bool:
        if model is None or not field_name:
            return False

        graphql_meta = self._get_graphql_meta(model)
        if graphql_meta and not graphql_meta.should_expose_field(field_name):
            return False

        allowed_roots = self._get_filter_roots(model)
        if allowed_roots is None:
            return True

        return field_name in allowed_roots

    def _resolve_filter_path(
        self,
        model: Optional[Type[models.Model]],
        field_path: str,
    ) -> bool:
        if model is None or not isinstance(field_path, str) or not field_path:
            return False

        current_model = model
        parts = field_path.split("__")

        for index, part in enumerate(parts):
            field = self._get_relation_field(current_model, part)
            if field is None:
                return False

            access_name = self._get_field_access_name(field, part)
            if not self._is_filter_field_allowed(current_model, access_name):
                return False

            if index == len(parts) - 1:
                return True

            related_model = getattr(field, "related_model", None)
            if related_model is None:
                return False
            current_model = related_model

        return True

    def _get_custom_filter_names(self, model: Optional[Type[models.Model]]) -> set[str]:
        filtering = getattr(self._get_graphql_meta(model), "filtering", None)
        return set(getattr(filtering, "custom", None) or {})

    def _build_custom_filter_q(
        self,
        name: str,
        value: Any,
        model: Type[models.Model],
        prefix: str,
        property_context: Optional[Dict[str, Any]],
    ) -> Q:
        """Build a Q for a ``@filter`` custom filter nested in AND/OR/NOT or a relation."""
        queryset = (property_context or {}).get("queryset")
        if prefix or queryset is None or queryset.model is not model:
            queryset = model._default_manager.all()
        queryset = self._get_graphql_meta(model).apply_custom_filter(name, queryset, value)
        return Q(**{f"{prefix}pk__in": queryset.values("pk")})

    def _apply_custom_decorated_filters(
        self,
        queryset: models.QuerySet,
        where_input: Dict[str, Any],
        model: Optional[Type[models.Model]],
    ) -> tuple[models.QuerySet, Dict[str, Any]]:
        """Apply top-level ``@filter`` custom filters and remove them from *where_input*."""
        custom_names = self._get_custom_filter_names(model)
        if not custom_names:
            return queryset, where_input

        graphql_meta = self._get_graphql_meta(model)
        remaining: Dict[str, Any] = {}
        for key, value in where_input.items():
            if key in custom_names:
                if value is not None:
                    queryset = graphql_meta.apply_custom_filter(key, queryset, value)
            else:
                remaining[key] = value

        return queryset, remaining

    def apply_presets(
        self,
        where_input: Dict[str, Any],
        presets: List[str],
        model: Type[models.Model],
    ) -> Dict[str, Any]:
        """Merge preset filters with user-provided filters."""
        if not presets:
            return where_input
        from ....core.meta import get_model_graphql_meta
        graphql_meta = get_model_graphql_meta(model)
        if not graphql_meta or not graphql_meta.filtering.presets:
            return where_input
        merged = {}
        for preset_name in presets:
            preset_def = graphql_meta.filtering.presets.get(preset_name)
            if preset_def:
                merged = self._deep_merge(merged, preset_def)
        if where_input:
            merged = self._deep_merge(merged, where_input)
        return merged

    def _deep_merge(self, dict1: Dict[str, Any], dict2: Dict[str, Any]) -> Dict[str, Any]:
        """Deep merge two dictionaries, with dict2 taking precedence."""
        result = dict1.copy()
        for key, value in dict2.items():
            if key in result and isinstance(result[key], dict) and isinstance(value, dict):
                result[key] = self._deep_merge(result[key], value)
            elif key == "AND" and key in result and isinstance(result[key], list) and isinstance(value, list):
                result[key] = result[key] + value
            else:
                result[key] = value
        return result

    def apply_where_filter(
        self,
        queryset: models.QuerySet,
        where_input: Dict[str, Any],
        model: Optional[Type[models.Model]] = None,
        quick_filter_fields: Optional[List[str]] = None,
        user: Any = None,
        info: Any = None,
    ) -> models.QuerySet:
        """Apply a where filter to a queryset. Main entry point for filter application."""
        token = _ACTIVE_FILTER_INFO.set(info)
        try:
            return self._apply_where_filter_impl(
                queryset,
                where_input,
                model=model,
                quick_filter_fields=quick_filter_fields,
                user=user,
            )
        finally:
            _ACTIVE_FILTER_INFO.reset(token)

    def _apply_where_filter_impl(
        self,
        queryset: models.QuerySet,
        where_input: Dict[str, Any],
        model: Optional[Type[models.Model]] = None,
        quick_filter_fields: Optional[List[str]] = None,
        user: Any = None,
    ) -> models.QuerySet:
        from ..security import FilterSecurityError, validate_filter_complexity

        if not where_input:
            return queryset

        model = model or queryset.model
        tenant_filter = getattr(queryset, "_rail_tenant_filter", None)
        # Included IDs widen the filters, never the caller's access scope.
        scope_queryset = queryset

        # Get quick fields from GraphQLMeta if not provided
        if quick_filter_fields is None and model:
            try:
                from ....core.meta import get_model_graphql_meta
                from ....security.field_permissions import is_path_readable

                meta = get_model_graphql_meta(model)
                meta_quick_fields = list(getattr(meta.filtering, "quick", [])) if meta else []
                if meta_quick_fields:
                    if user is not None:
                        quick_filter_fields = [
                            field
                            for field in meta_quick_fields
                            if is_path_readable(user, model, field)
                        ]
                    else:
                        quick_filter_fields = meta_quick_fields
                else:
                    quick_filter_fields = self._default_search_fields(model, user)
            except (ImportError, AttributeError):
                pass

        # Security validation
        max_depth = DEFAULT_MAX_FILTER_DEPTH
        max_clauses = DEFAULT_MAX_FILTER_CLAUSES
        if self.filtering_settings:
            max_depth = getattr(self.filtering_settings, "max_filter_depth", max_depth)
            max_clauses = getattr(self.filtering_settings, "max_filter_clauses", max_clauses)

        try:
            validate_filter_complexity(where_input, max_depth=max_depth, max_clauses=max_clauses)
        except FilterSecurityError as e:
            logger.warning(f"Rejected filter due to security constraints: {e}",
                          extra={"model": model.__name__ if model else "unknown"})
            return queryset.none()

        # Work on a copy
        where_input = dict(where_input)

        # Extract special filters
        include_ids = where_input.pop("include", None)
        quick_value = where_input.pop("quick", None)
        search_input = where_input.pop("search", None)
        instance_in = where_input.pop("instance_in", None)
        history_type_in = where_input.pop("history_type_in", None)
        window_filter = where_input.pop("_window", None)
        subquery_filter = where_input.pop("_subquery", None)
        exists_filter = where_input.pop("_exists", None)
        compare_filter = where_input.pop("_compare", None)

        # Extract date filters
        date_trunc_filters = {k: where_input.pop(k) for k in list(where_input.keys()) if k.endswith("_trunc")}
        date_extract_filters = {k: where_input.pop(k) for k in list(where_input.keys()) if k.endswith("_extract")}

        # Prepare queryset with annotations
        queryset = self.prepare_queryset_for_computed_filters(queryset, where_input, model)

        if window_filter and self.filtering_settings and getattr(self.filtering_settings, "enable_window_filters", False):
            queryset = self.prepare_queryset_for_window_filter(queryset, window_filter)

        # Apply custom filters declared via the @filter decorator
        queryset, where_input = self._apply_custom_decorated_filters(
            queryset, where_input, model
        )

        # Separate top-level @property filters from database filters so all SQL
        # predicates narrow candidate rows before Python property evaluation runs.
        prop_where: Dict[str, Any] = {}
        db_where: Dict[str, Any] = {}
        for k, v in where_input.items():
            if v is not None and model is not None and self._is_property_field(model, k):
                prop_where[k] = v
            else:
                db_where[k] = v

        # Build main database Q object
        property_context = {"queryset": queryset, "cache": {}, "annotations": {}}
        q_object = self._build_q_from_where(
            db_where, model, property_context=property_context
        )
        if property_context["annotations"]:
            queryset = queryset.alias(**property_context["annotations"])

        # Apply full-text search
        if search_input and self.filtering_settings and self.filtering_settings.enable_full_text_search:
            if isinstance(search_input, str):
                search_input = {"query": search_input}
            if not search_input.get("fields"):
                search_input = {
                    **search_input,
                    "fields": self._default_search_fields(model, user),
                }
            search_q, search_annotations = self._build_fts_q(search_input, model)
            if search_annotations:
                queryset = queryset.annotate(**search_annotations)
            if search_q:
                q_object &= search_q

        # Apply quick filter
        if quick_value:
            quick_q = self._get_quick_mixin().build_quick_filter_q(
                model, quick_value, quick_filter_fields
            )
            if quick_q:
                if any(self._is_to_many(model, path) for path in quick_filter_fields):
                    quick_q = self._match_parents(model, "", quick_q)
                q_object &= quick_q

        # Apply historical filters
        if instance_in:
            q_object &= self._get_historical_mixin().build_historical_filter_q("instance_in", instance_in)
        if history_type_in:
            q_object &= self._get_historical_mixin().build_historical_filter_q("history_type_in", history_type_in)

        # Apply window filter
        if window_filter and self.filtering_settings and getattr(self.filtering_settings, "enable_window_filters", False):
            window_q = self._build_window_filter_q(window_filter)
            if window_q:
                q_object &= window_q

        # Apply subquery filter
        if subquery_filter and self.filtering_settings and getattr(self.filtering_settings, "enable_subquery_filters", False):
            subquery_q, subquery_annotations = self._build_subquery_filter_q(subquery_filter, model)
            if subquery_annotations:
                queryset = queryset.annotate(**subquery_annotations)
            if subquery_q:
                q_object &= subquery_q

        # Apply exists filter
        if exists_filter and self.filtering_settings and getattr(self.filtering_settings, "enable_subquery_filters", False):
            exists_q = self._build_exists_filter_q(exists_filter, model)
            if exists_q:
                q_object &= exists_q

        # Apply field comparison filter
        if compare_filter and self.filtering_settings and getattr(self.filtering_settings, "enable_field_comparison", False):
            compare_q = self._build_field_compare_q(compare_filter, model)
            if compare_q:
                q_object &= compare_q

        # Apply date truncation filters
        if date_trunc_filters and self.filtering_settings and getattr(self.filtering_settings, "enable_date_trunc_filters", False):
            for field_key, trunc_filter in date_trunc_filters.items():
                base_field = field_key[:-6]
                trunc_q, trunc_annotations = self._build_date_trunc_filter_q(
                    base_field, trunc_filter, model=model
                )
                if trunc_annotations:
                    queryset = queryset.annotate(**trunc_annotations)
                if trunc_q:
                    q_object &= trunc_q

        # Apply date extraction filters
        if date_extract_filters and self.filtering_settings and getattr(self.filtering_settings, "enable_extract_date_filters", False):
            for field_key, extract_filter in date_extract_filters.items():
                base_field = field_key[:-8]
                extract_q, extract_annotations = self._build_date_extract_filter_q(
                    base_field, extract_filter, model=model
                )
                if extract_annotations:
                    queryset = queryset.annotate(**extract_annotations)
                if extract_q:
                    q_object &= extract_q

        if q_object:
            queryset = queryset.filter(q_object)

        # Evaluate top-level property filters only after SQL predicates narrow queryset.
        if prop_where:
            prop_context = {"queryset": queryset, "cache": {}, "annotations": {}}
            prop_q = self._build_q_from_where(
                prop_where, model, property_context=prop_context
            )
            if prop_q:
                queryset = queryset.filter(prop_q)

        if tenant_filter:
            try:
                setattr(queryset, "_rail_tenant_filter", tenant_filter)
            except Exception:
                pass

        # Apply include filter last
        if include_ids:
            queryset = self._get_include_mixin().apply_include_filter(
                queryset, include_ids, scope_queryset=scope_queryset
            )

        return queryset

    def _default_search_fields(self, model: Type[models.Model], user: Any) -> List[str]:
        """Default text-search fields, without those the user may not read."""
        from ....security.field_permissions import is_path_readable

        fields = self._get_quick_mixin().get_default_quick_filter_fields(model)
        if user is None:
            return fields
        return [field for field in fields if is_path_readable(user, model, field)]

    def _filter_related(
        self, queryset: models.QuerySet, where_input: Dict[str, Any]
    ) -> models.QuerySet:
        """Apply a nested where input to a queryset of related rows."""
        model = queryset.model
        queryset = self.prepare_queryset_for_computed_filters(
            queryset, where_input, model
        )
        context = {"queryset": queryset, "cache": {}, "annotations": {}}
        q = self._build_q_from_where(where_input, model, property_context=context)
        if context["annotations"]:
            queryset = queryset.alias(**context["annotations"])
        return queryset.filter(q) if q else queryset

    def _build_q_from_where(
        self,
        where_input: Dict[str, Any],
        model: Type[models.Model],
        prefix: str = "",
        property_context: Optional[Dict[str, Any]] = None,
    ) -> Q:
        """Build a Q object from where input dictionary."""
        q = Q()
        custom_names = self._get_custom_filter_names(model)
        for key, value in where_input.items():
            if value is None:
                continue
            if key in custom_names:
                q &= self._build_custom_filter_q(
                    key, value, model, prefix, property_context
                )
            elif key == "AND" and isinstance(value, list):
                for item in value:
                    q &= self._build_q_from_where(
                        item,
                        model,
                        prefix,
                        property_context=property_context,
                    )
            elif key == "OR" and isinstance(value, list):
                or_q = Q()
                for item in value:
                    or_q |= self._build_q_from_where(
                        item,
                        model,
                        prefix,
                        property_context=property_context,
                    )
                q &= or_q
            elif key == "NOT" and isinstance(value, dict):
                q &= ~self._build_q_from_where(
                    value,
                    model,
                    prefix,
                    property_context=property_context,
                )
            elif isinstance(value, dict):
                field_q = self._build_field_q(
                    key,
                    value,
                    model,
                    prefix,
                    property_context=property_context,
                )
                if field_q:
                    q &= field_q
        return q

    def _get_lookup_for_operator(self, op: str) -> Optional[str]:
        """Map filter operator to Django lookup."""
        operator_map = {
            "eq": "exact", "neq": "neq", "gt": "gt", "gte": "gte", "lt": "lt", "lte": "lte",
            "contains": "contains", "icontains": "icontains",
            "starts_with": "startswith", "istarts_with": "istartswith",
            "ends_with": "endswith", "iends_with": "iendswith",
            "in_": "in", "in": "in", "not_in": "not_in", "is_null": "isnull",
            "regex": "regex", "iregex": "iregex", "between": "between",
            "date": "date", "year": "year", "month": "month", "day": "day",
            "week_day": "week_day", "hour": "hour",
            "has_key": "has_key", "has_keys": "has_keys", "has_any_keys": "has_any_keys",
            "today": "today", "yesterday": "yesterday",
            "this_week": "this_week", "past_week": "past_week",
            "this_month": "this_month", "past_month": "past_month",
            "this_year": "this_year", "past_year": "past_year",
        }
        return operator_map.get(op)

    @staticmethod
    def _local_now() -> datetime:
        """Current time in the active time zone (``now().date()`` would be the UTC day)."""
        now = timezone.now()
        return timezone.localtime(now) if timezone.is_aware(now) else now

    def _build_temporal_q(
        self, field_path: str, temporal_filter: str, date_only: bool = False
    ) -> Optional[Q]:
        """Build Q object for temporal filters (today, yesterday, this_week, etc.)."""
        today = self._local_now().date()

        # A DateField has no ``__date`` transform.
        field_path = field_path if date_only else f"{field_path}__date"

        if temporal_filter == "today":
            return Q(**{field_path: today})
        elif temporal_filter == "yesterday":
            return Q(**{field_path: today - timedelta(days=1)})
        elif temporal_filter == "this_week":
            week_start = today - timedelta(days=today.weekday())
            return Q(**{f"{field_path}__range": [week_start, week_start + timedelta(days=6)]})
        elif temporal_filter == "past_week":
            this_week_start = today - timedelta(days=today.weekday())
            past_week_start = this_week_start - timedelta(days=7)
            return Q(**{f"{field_path}__range": [past_week_start, this_week_start - timedelta(days=1)]})
        elif temporal_filter == "this_month":
            month_start = today.replace(day=1)
            if today.month == 12:
                next_month = today.replace(year=today.year + 1, month=1, day=1)
            else:
                next_month = today.replace(month=today.month + 1, day=1)
            return Q(**{f"{field_path}__range": [month_start, next_month - timedelta(days=1)]})
        elif temporal_filter == "past_month":
            this_month_start = today.replace(day=1)
            if this_month_start.month == 1:
                past_month_start = this_month_start.replace(year=this_month_start.year - 1, month=12, day=1)
            else:
                past_month_start = this_month_start.replace(month=this_month_start.month - 1, day=1)
            return Q(**{f"{field_path}__range": [past_month_start, this_month_start - timedelta(days=1)]})
        elif temporal_filter == "this_year":
            return Q(**{f"{field_path}__range": [today.replace(month=1, day=1), today.replace(month=12, day=31)]})
        elif temporal_filter == "past_year":
            return Q(**{f"{field_path}__range": [
                today.replace(year=today.year - 1, month=1, day=1),
                today.replace(year=today.year - 1, month=12, day=31)
            ]})
        return None

    def _get_relation_field(self, model: Type[models.Model], field_name: str) -> Optional[models.Field]:
        """Get the relation field from model by name (forward or reverse)."""
        try:
            return model._meta.get_field(field_name)
        except FieldDoesNotExist:
            pass
        try:
            for rel in model._meta.related_objects:
                if rel.get_accessor_name() == field_name:
                    return rel
        except (AttributeError, TypeError):
            pass
        return None

