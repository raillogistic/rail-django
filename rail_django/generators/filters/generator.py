"""
Nested Filter Input Generator for GraphQL.

This module provides the NestedFilterInputGenerator class that generates
typed GraphQL filter input types for Django models following the Prisma/Hasura
pattern where each field has its own typed filter input.

Example generated schema:
    input ProductWhereInput {
        name: StringFilterInput
        price: FloatFilterInput
        category: CategoryWhereInput  # Nested relation
        tags_count: CountFilterInput  # M2M count
        AND: [ProductWhereInput!]
        OR: [ProductWhereInput!]
        NOT: ProductWhereInput
    }

Note:
    Use get_nested_filter_generator() from the security module to obtain
    singleton instances for better cache reuse across requests.
"""

from __future__ import annotations

import logging
import threading
from typing import Any, Dict, Optional, Set, Type

import graphene
from django.core.exceptions import FieldDoesNotExist
from django.db import models
from graphene.utils.str_converters import to_camel_case

from .types import (
    IDFilterInput,
    CountFilterInput,
)
from .generator_utils import (
    DEFAULT_MAX_NESTED_DEPTH,
    DEFAULT_CACHE_MAX_SIZE,
    MAX_ALLOWED_NESTED_DEPTH,
    get_filter_input_for_field,
    is_historical_model,
    generate_computed_filters,
    generate_custom_filters,
    generate_property_filters,
    generate_array_field_filters,
    generate_date_trunc_filters,
    generate_date_extract_filters,
    generate_historical_filters,
    get_advanced_filter_types,
)

logger = logging.getLogger(__name__)


class NestedFilterInputGenerator:
    """
    Generates nested GraphQL filter input types for Django models.

    This generator creates typed filter inputs following the Prisma/Hasura pattern
    where each field has its own typed filter input (StringFilter, IntFilter, etc.)
    instead of flat lookup expressions.

    Attributes:
        max_nested_depth: Maximum depth for nested relationship filters
        enable_count_filters: Whether to generate count filters for relations
        schema_name: Schema name for multi-schema support
        cache_max_size: Maximum number of cached filter input types
    """

    def __init__(
        self,
        max_nested_depth: int = DEFAULT_MAX_NESTED_DEPTH,
        enable_count_filters: bool = True,
        schema_name: Optional[str] = None,
        cache_max_size: int = DEFAULT_CACHE_MAX_SIZE,
    ):
        """
        Initialize the nested filter input generator.

        Args:
            max_nested_depth: Maximum depth for nested relationship filters.
            enable_count_filters: Whether to generate count filters for relations.
            schema_name: Schema name for multi-schema support.
            cache_max_size: Maximum number of cached filter input types.
        """
        if max_nested_depth < 0:
            raise ValueError("max_nested_depth must be >= 0")
        if max_nested_depth > MAX_ALLOWED_NESTED_DEPTH:
            raise ValueError(
                f"max_nested_depth must be <= {MAX_ALLOWED_NESTED_DEPTH}"
            )
        if cache_max_size < 1:
            raise ValueError("cache_max_size must be >= 1")

        self.max_nested_depth = max_nested_depth
        self.enable_count_filters = enable_count_filters
        self.schema_name = schema_name or "default"
        self.cache_max_size = cache_max_size

        # Instance-level cache (not class-level) for better isolation
        self._filter_input_cache: Dict[str, Type[graphene.InputObjectType]] = {}
        self._generation_stack: Set[str] = set()  # Prevent infinite recursion
        self._placeholder_cache: Dict[str, Type[graphene.InputObjectType]] = {}
        self._in_progress: Dict[str, threading.Event] = {}
        self._generation_errors: Dict[str, Exception] = {}
        self._model_name_claims: Dict[str, str] = {}
        self._cache_lock = threading.RLock()
        self._thread_local = threading.local()

        try:
            from ...core.settings import FilteringSettings
            self.filtering_settings = FilteringSettings.from_schema(self.schema_name)
        except (ImportError, AttributeError, KeyError):
            self.filtering_settings = None

    def _get_model_label(self, model: Type[models.Model]) -> str:
        meta = getattr(model, "_meta", None)
        label = getattr(meta, "label_lower", None)
        if label:
            return str(label)

        app_label = getattr(meta, "app_label", "model")
        model_name = getattr(model, "__name__", "Model")
        return f"{app_label}.{model_name}".lower()

    def _get_graphql_meta(self, model: Type[models.Model]) -> Any:
        try:
            from ...core.meta import get_model_graphql_meta

            return get_model_graphql_meta(model)
        except Exception:
            return None

    def _get_filter_roots(self, model: Type[models.Model]) -> Optional[Set[str]]:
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

    def _get_filter_root(self, field_name: str) -> str:
        for suffix in (
            "_cond_agg",
            "_count",
            "_trunc",
            "_extract",
            "_every",
            "_none",
            "_some",
            "_agg",
            "_rel",
        ):
            if field_name.endswith(suffix):
                return field_name[: -len(suffix)]
        return field_name

    def _should_generate_filter_for_field(
        self,
        model: Type[models.Model],
        field_name: str,
    ) -> bool:
        root_name = self._get_filter_root(field_name)
        graphql_meta = self._get_graphql_meta(model)

        if graphql_meta and not graphql_meta.should_expose_field(root_name):
            return False

        allowed_roots = self._get_filter_roots(model)
        if allowed_roots is None:
            return True

        return root_name in allowed_roots

    def _filter_generated_fields(
        self,
        model: Type[models.Model],
        fields: Dict[str, graphene.InputField],
    ) -> Dict[str, graphene.InputField]:
        return {
            name: field
            for name, field in fields.items()
            if self._should_generate_filter_for_field(model, name)
        }

    def _get_cache_signature(self) -> str:
        if not self.filtering_settings:
            return "defaults"

        return "|".join(
            str(getattr(self.filtering_settings, setting_name, None))
            for setting_name in (
                "enable_full_text_search",
                "enable_window_filters",
                "enable_subquery_filters",
                "enable_array_filters",
                "enable_field_comparison",
                "enable_date_trunc_filters",
                "enable_extract_date_filters",
                "enable_conditional_aggregation",
            )
        )

    def clear_cache(self) -> None:
        """Clear the filter input cache for this generator."""
        with self._cache_lock:
            self._filter_input_cache.clear()
            self._generation_stack.clear()
            self._placeholder_cache.clear()
            self._in_progress.clear()
            self._generation_errors.clear()
            self._model_name_claims.clear()
        if hasattr(self._thread_local, "generation_stack"):
            delattr(self._thread_local, "generation_stack")

    def _resolve_type_prefix(self, model: Type[models.Model]) -> str:
        """Resolve GraphQL type prefix, disambiguating cross-app model name collisions."""
        raw_name = model.__name__
        model_label = self._get_model_label(model)
        with self._cache_lock:
            claimed = self._model_name_claims.get(raw_name)
            if claimed is None or claimed == model_label:
                self._model_name_claims[raw_name] = model_label
                return raw_name
        app_label = getattr(getattr(model, "_meta", None), "app_label", "app")
        app_prefix = str(app_label).title().replace("_", "")
        return f"{app_prefix}{raw_name}"

    def _evict_cache_if_needed(self) -> None:
        """Evict oldest cache entries if cache exceeds max size."""
        if len(self._filter_input_cache) >= self.cache_max_size:
            keys_to_remove = list(self._filter_input_cache.keys())[
                : self.cache_max_size // 10 or 1
            ]
            for key in keys_to_remove:
                del self._filter_input_cache[key]
            logger.debug(
                f"Evicted {len(keys_to_remove)} cache entries from "
                f"{self.schema_name} filter generator"
            )

    def generate_where_input(
        self,
        model: Type[models.Model],
        depth: int = 0,
    ) -> Type[graphene.InputObjectType]:
        """
        Generate a WhereInput type for a Django model.

        Args:
            model: Django model class to generate filter for
            depth: Current nesting depth (used internally for recursion)

        Returns:
            GraphQL InputObjectType for filtering the model
        """
        model_name = self._resolve_type_prefix(model)
        cache_key = (
            f"{self.schema_name}_{self._get_model_label(model)}_where_{depth}_"
            f"{self.max_nested_depth}_{int(self.enable_count_filters)}_"
            f"{self._get_cache_signature()}"
        )

        with self._cache_lock:
            if cache_key in self._filter_input_cache:
                return self._filter_input_cache[cache_key]

            self._evict_cache_if_needed()

            local_stack = getattr(self._thread_local, "generation_stack", set())
            if cache_key in local_stack:
                return self._create_placeholder_input(model_name)

            wait_event = self._in_progress.get(cache_key)
            if wait_event is None:
                wait_event = threading.Event()
                self._in_progress[cache_key] = wait_event
                self._generation_errors.pop(cache_key, None)
                self._generation_stack.add(cache_key)
                new_local_stack = set(local_stack)
                new_local_stack.add(cache_key)
                self._thread_local.generation_stack = new_local_stack
                is_owner = True
            else:
                is_owner = False

        if not is_owner:
            wait_event.wait()
            with self._cache_lock:
                cached = self._filter_input_cache.get(cache_key)
                if cached is not None:
                    return cached
                generation_error = self._generation_errors.get(cache_key)
            if generation_error is not None:
                raise generation_error
            return self._create_placeholder_input(model_name)

        generation_error: Optional[Exception] = None
        try:
            fields = self._generate_model_fields(model, depth)
            fields.update(self._generate_standard_filters(model))
            fields.update(self._generate_optional_filters(model))

            where_input = self._create_where_input_type(model_name, fields, depth)
            with self._cache_lock:
                self._filter_input_cache[cache_key] = where_input
            return where_input
        except Exception as exc:
            generation_error = exc
            raise
        finally:
            with self._cache_lock:
                if generation_error is not None:
                    self._generation_errors[cache_key] = generation_error
                event = self._in_progress.pop(cache_key, None)
                self._generation_stack.discard(cache_key)
            local_stack = getattr(self._thread_local, "generation_stack", set())
            if cache_key in local_stack:
                updated_stack = set(local_stack)
                updated_stack.discard(cache_key)
                if updated_stack:
                    self._thread_local.generation_stack = updated_stack
                elif hasattr(self._thread_local, "generation_stack"):
                    delattr(self._thread_local, "generation_stack")
            if event is not None:
                event.set()

    def _generate_model_fields(
        self, model: Type[models.Model], depth: int
    ) -> Dict[str, graphene.InputField]:
        """Generate filter fields for all model fields."""
        fields = {}

        for field in model._meta.get_fields():
            if not hasattr(field, "name"):
                continue

            field_name = field.name

            if field_name in ("id", "pk") and not isinstance(field, models.AutoField):
                continue
            if field_name.startswith("_") or "polymorphic" in field_name.lower():
                continue
            if not self._should_generate_filter_for_field(model, field_name):
                continue

            if isinstance(field, models.ForeignKey):
                fields.update(self._generate_fk_filter(field, depth))
            elif isinstance(field, models.ManyToManyField):
                fields.update(self._generate_m2m_filter(field, depth))
            elif isinstance(field, models.OneToOneField):
                fields.update(self._generate_fk_filter(field, depth))
            elif hasattr(field, "related_model") and field.related_model:
                fields.update(self._generate_reverse_filter(field, depth))
            else:
                filter_input = get_filter_input_for_field(field)
                if filter_input:
                    fields[field_name] = graphene.InputField(
                        filter_input,
                        name=to_camel_case(field_name),
                        description=f"Filtrer par {field_name}",
                    )

        return fields

    def _generate_standard_filters(
        self, model: Type[models.Model]
    ) -> Dict[str, graphene.InputField]:
        """Generate standard filter fields available on all models."""
        fields = {
            "id": graphene.InputField(IDFilterInput, description="Filtrer par ID"),
            "quick": graphene.InputField(
                graphene.String, description="Recherche rapide dans plusieurs champs de texte"
            ),
            "include": graphene.InputField(
                graphene.List(graphene.NonNull(graphene.ID)),
                description="Inclure des IDs spécifiques indépendamment des autres filtres",
            ),
        }

        if is_historical_model(model):
            fields.update(generate_historical_filters(model))

        fields.update(
            self._filter_generated_fields(model, generate_computed_filters(model))
        )
        fields.update(
            self._filter_generated_fields(model, generate_property_filters(model))
        )
        fields.update(
            self._filter_generated_fields(model, generate_custom_filters(model))
        )

        return fields

    def _generate_optional_filters(
        self, model: Type[models.Model]
    ) -> Dict[str, graphene.InputField]:
        """Generate optional filter fields based on FilteringSettings."""
        fields = {}

        if not self.filtering_settings:
            return fields

        advanced_types = get_advanced_filter_types()

        if getattr(self.filtering_settings, "enable_full_text_search", False):
            fields["search"] = graphene.InputField(
                advanced_types["FullTextSearchInput"],
                description="Full-text search (Postgres) with icontains fallback",
            )

        if getattr(self.filtering_settings, "enable_window_filters", False):
            fields["_window"] = graphene.InputField(
                advanced_types["WindowFilterInput"],
                name="_window",
                description="Filter by window function (rank, percentile, row_number)",
            )

        if getattr(self.filtering_settings, "enable_subquery_filters", False):
            fields["_subquery"] = graphene.InputField(
                advanced_types["SubqueryFilterInput"],
                name="_subquery",
                description="Filter by correlated subquery",
            )
            fields["_exists"] = graphene.InputField(
                advanced_types["ExistsFilterInput"],
                name="_exists",
                description="Filter by existence of related records",
            )

        if getattr(self.filtering_settings, "enable_array_filters", False):
            fields.update(
                self._filter_generated_fields(
                    model, generate_array_field_filters(model)
                )
            )

        if getattr(self.filtering_settings, "enable_field_comparison", False):
            fields["_compare"] = graphene.InputField(
                advanced_types["FieldCompareFilterInput"],
                name="_compare",
                description="Compare fields to each other",
            )

        if getattr(self.filtering_settings, "enable_date_trunc_filters", False):
            fields.update(
                self._filter_generated_fields(
                    model,
                    generate_date_trunc_filters(
                        model, advanced_types["DateTruncFilterInput"]
                    ),
                )
            )

        if getattr(self.filtering_settings, "enable_extract_date_filters", False):
            fields.update(
                self._filter_generated_fields(
                    model,
                    generate_date_extract_filters(
                        model, advanced_types["ExtractDateFilterInput"]
                    ),
                )
            )

        return fields

    def _generate_fk_filter(
        self, field: models.ForeignKey, depth: int
    ) -> Dict[str, graphene.InputField]:
        """Generate filter for ForeignKey field."""
        filters = {}
        field_name = field.name
        related_model = field.related_model

        filters[field_name] = graphene.InputField(
            IDFilterInput,
            name=to_camel_case(field_name),
            description=f"Filter by {field_name} ID",
        )

        if depth < self.max_nested_depth and related_model:
            try:
                nested_where = self.generate_where_input(related_model, depth + 1)
                rel_name = f"{field_name}_rel"
                filters[rel_name] = graphene.InputField(
                    nested_where,
                    name=to_camel_case(rel_name),
                    description=f"Filter by {field_name} fields",
                )
            except (FieldDoesNotExist, RecursionError, AttributeError, TypeError) as e:
                logger.debug(f"Could not generate nested filter for {field_name}: {e}")

        return filters

    def _generate_m2m_filter(
        self, field: models.ManyToManyField, depth: int
    ) -> Dict[str, graphene.InputField]:
        """Generate filter for ManyToMany field."""
        filters = {}
        field_name = field.name
        related_model = field.related_model
        advanced_types = get_advanced_filter_types()

        filters[field_name] = graphene.InputField(
            IDFilterInput,
            name=to_camel_case(field_name),
            description=f"Filter by any {field_name} ID",
        )

        agg_name = f"{field_name}_agg"
        filters[agg_name] = graphene.InputField(
            advanced_types["AggregationFilterInput"],
            name=to_camel_case(agg_name),
            description=f"Filter by aggregated {field_name} values",
        )

        if self.filtering_settings and getattr(
            self.filtering_settings, "enable_conditional_aggregation", False
        ):
            cond_agg_name = f"{field_name}_cond_agg"
            filters[cond_agg_name] = graphene.InputField(
                advanced_types["ConditionalAggregationFilterInput"],
                name=to_camel_case(cond_agg_name),
                description=f"Filter by conditional aggregation on {field_name}",
            )

        if self.enable_count_filters:
            count_name = f"{field_name}_count"
            filters[count_name] = graphene.InputField(
                CountFilterInput,
                name=to_camel_case(count_name),
                description=f"Filter by {field_name} count",
            )

        if depth < self.max_nested_depth and related_model:
            try:
                nested_where = self.generate_where_input(related_model, depth + 1)
                for suffix, desc in [
                    ("_some", "At least one"),
                    ("_every", "All"),
                    ("_none", "No"),
                ]:
                    name = f"{field_name}{suffix}"
                    filters[name] = graphene.InputField(
                        nested_where,
                        name=to_camel_case(name),
                        description=f"{desc} {field_name} matches",
                    )
            except (FieldDoesNotExist, RecursionError, AttributeError, TypeError) as e:
                logger.debug(f"Could not generate nested M2M filter for {field_name}: {e}")

        return filters

    def _generate_reverse_filter(
        self, field: Any, depth: int
    ) -> Dict[str, graphene.InputField]:
        """Generate filter for reverse relation."""
        filters = {}

        accessor_name = (
            getattr(field, "name", None)
            or getattr(field, "get_accessor_name", lambda: None)()
        )
        if not accessor_name:
            return filters

        related_model = getattr(field, "related_model", None)
        if not related_model:
            return filters

        advanced_types = get_advanced_filter_types()

        agg_name = f"{accessor_name}_agg"
        filters[agg_name] = graphene.InputField(
            advanced_types["AggregationFilterInput"],
            name=to_camel_case(agg_name),
            description=f"Filter by aggregated {accessor_name} values",
        )

        if self.filtering_settings and getattr(
            self.filtering_settings, "enable_conditional_aggregation", False
        ):
            cond_agg_name = f"{accessor_name}_cond_agg"
            filters[cond_agg_name] = graphene.InputField(
                advanced_types["ConditionalAggregationFilterInput"],
                name=to_camel_case(cond_agg_name),
                description=f"Filter by conditional aggregation on {accessor_name}",
            )

        if self.enable_count_filters:
            count_name = f"{accessor_name}_count"
            filters[count_name] = graphene.InputField(
                CountFilterInput,
                name=to_camel_case(count_name),
                description=f"Filter by {accessor_name} count",
            )

        if depth < self.max_nested_depth:
            try:
                nested_where = self.generate_where_input(related_model, depth + 1)
                for suffix, desc in [
                    ("_some", "At least one"),
                    ("_every", "All"),
                    ("_none", "No"),
                ]:
                    name = f"{accessor_name}{suffix}"
                    filters[name] = graphene.InputField(
                        nested_where,
                        name=to_camel_case(name),
                        description=f"{desc} {accessor_name} matches",
                    )
            except (FieldDoesNotExist, RecursionError, AttributeError, TypeError) as e:
                logger.debug(f"Could not generate reverse filter for {accessor_name}: {e}")

        return filters

    def _create_where_input_type(
        self,
        model_name: str,
        fields: Dict[str, graphene.InputField],
        depth: int,
    ) -> Type[graphene.InputObjectType]:
        """Create the WhereInput type with boolean operators."""
        type_name = (
            f"{model_name}WhereInput"
            if depth == 0
            else f"{model_name}WhereInputDepth{depth}"
        )
        type_ref = [None]

        fields["AND"] = graphene.List(
            lambda: type_ref[0], description="All conditions must match (AND)"
        )
        fields["OR"] = graphene.List(
            lambda: type_ref[0], description="At least one condition must match (OR)"
        )
        fields["NOT"] = graphene.InputField(
            lambda: type_ref[0], description="Condition must not match (NOT)"
        )

        where_input_type = type(type_name, (graphene.InputObjectType,), fields)
        type_ref[0] = where_input_type

        return where_input_type

    def _create_placeholder_input(self, model_name: str) -> Type[graphene.InputObjectType]:
        """
        Create a placeholder input type for recursive relationships.

        Args:
            model_name: Name of the model

        Returns:
            Placeholder InputObjectType
        """
        placeholder_name = f"{model_name}WhereInputPlaceholder"
        with self._cache_lock:
            cached = self._placeholder_cache.get(placeholder_name)
            if cached is not None:
                return cached

            type_ref = [None]
            fields = {
                "id": graphene.InputField(
                    IDFilterInput,
                    description=f"Placeholder ID filter for {model_name}",
                ),
                "AND": graphene.List(
                    lambda: type_ref[0],
                    description="Placeholder AND operator",
                ),
                "OR": graphene.List(
                    lambda: type_ref[0],
                    description="Placeholder OR operator",
                ),
                "NOT": graphene.InputField(
                    lambda: type_ref[0],
                    description="Placeholder NOT operator",
                ),
            }
            placeholder_input = type(
                placeholder_name,
                (graphene.InputObjectType,),
                fields,
            )
            type_ref[0] = placeholder_input
            self._placeholder_cache[placeholder_name] = placeholder_input
            return placeholder_input


def generate_where_input_for_model(
    model: Type[models.Model],
    schema_name: str = "default",
    max_depth: Optional[int] = None,
) -> Type[graphene.InputObjectType]:
    """
    Helper function to generate a WhereInput type for a model using default settings.
    
    Args:
        model: Django model class
        schema_name: Schema name for multi-schema support
        max_depth: Optional override for maximum nesting depth
        
    Returns:
        GraphQL InputObjectType for filtering the model
    """
    from .security import get_nested_filter_generator
    generator = get_nested_filter_generator(schema_name=schema_name)
    if max_depth is not None:
        # Create a new generator if custom depth is needed, or update existing one?
        # Typically singleton is used. For custom depth we might need a temporary generator
        # or just pass it if the method supports it.
        # But generator.generate_where_input accepts depth (current depth), not max_depth.
        # The generator instance holds max_nested_depth.
        # So we should probably create a new generator instance if max_depth is provided.
        from .generator import NestedFilterInputGenerator
        generator = NestedFilterInputGenerator(
            schema_name=schema_name, 
            max_nested_depth=max_depth
        )
        
    return generator.generate_where_input(model)


__all__ = [
    "NestedFilterInputGenerator",
    "generate_where_input_for_model",
]
