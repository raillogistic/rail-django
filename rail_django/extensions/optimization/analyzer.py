"""
Query analyzer for extracting optimization strategies.
"""

import logging
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Type

from django.core.exceptions import FieldDoesNotExist
from django.db import models
from django.db.models.fields.related import ForeignKey, ManyToManyField, OneToOneField
from graphql import (
    GraphQLResolveInfo,
    GraphQLIncludeDirective,
    GraphQLSkipDirective,
    get_directive_values,
    get_named_type,
)
from graphene.utils.str_converters import to_snake_case
from graphql.language.ast import FieldNode, FragmentSpreadNode, InlineFragmentNode

try:
    from django.contrib.contenttypes.fields import GenericRelation as _GenericRelation
except ImportError:
    _GenericRelation = None

from .config import QueryOptimizationConfig

logger = logging.getLogger(__name__)


@dataclass
class QueryAnalysisResult:
    """Result of query analysis for optimization.

    Attributes:
        requested_fields: All field paths requested in the GraphQL selection.
        select_related_fields: FK/O2O paths eligible for ``select_related()``.
        prefetch_related_fields: M2M/reverse FK paths for ``prefetch_related()``.
        only_fields: Concrete model column names for ``QuerySet.only()``.
        complexity_score: Estimated query cost.
        depth: Maximum nesting depth.
        estimated_queries: Estimated DB queries without optimisation.
    """

    requested_fields: set[str] = field(default_factory=set)
    select_related_fields: list[str] = field(default_factory=list)
    prefetch_related_fields: list[str] = field(default_factory=list)
    only_fields: list[str] = field(default_factory=list)
    complexity_score: int = 0
    depth: int = 0
    estimated_queries: int = 1


class QueryAnalyzer:
    """Analyzes GraphQL queries to extract optimization information."""

    def __init__(self, config: QueryOptimizationConfig):
        self.config = config

    def analyze_query(
        self, info: GraphQLResolveInfo, model: type[models.Model]
    ) -> QueryAnalysisResult:
        """
        Analyze a GraphQL query to determine optimization strategies.
        """
        result = QueryAnalysisResult()

        # Extract requested fields from GraphQL query
        result.requested_fields = self._extract_requested_fields(info)
        model_fields = self._model_field_paths(info, model, result.requested_fields)

        # Analyze relationships for optimization
        result.select_related_fields = self._get_select_related_fields(
            model, model_fields, model_relative=True
        )
        result.prefetch_related_fields = self._get_prefetch_related_fields(
            model, model_fields, model_relative=True
        )
        result.only_fields = self._get_only_fields(
            model, model_fields, model_relative=True
        )

        # Calculate complexity and depth
        result.depth, result.complexity_score = self._calculate_depth_and_complexity(
            info
        )

        # Estimate number of queries without optimization
        result.estimated_queries = self._estimate_query_count(
            model, model_fields, model_relative=True
        )

        return result

    def _model_field_paths(self, info, model, requested_fields):
        """Unwrap actual GraphQL payload types, independently of selected siblings."""

        def prefixes(graphql_type, path=(), ancestors=()):
            named = get_named_type(graphql_type)
            if named in ancestors:
                return []
            meta = getattr(getattr(named, "graphene_type", None), "_meta", None)
            if getattr(meta, "model", None) is model:
                return [path]
            found = []
            fields = getattr(named, "fields", {})
            if not isinstance(fields, dict):
                return found
            for name in ("items", "edges", "node", "object", "objects"):
                if name in fields:
                    found.extend(
                        prefixes(fields[name].type, (*path, name), (*ancestors, named))
                    )
            return found

        paths = prefixes(getattr(info, "return_type", None))
        if not paths:
            return self._normalize_model_field_paths(requested_fields)
        normalized = set()
        for path in paths:
            prefix = "__".join(path)
            for field_path in requested_fields:
                if not prefix:
                    normalized.add(field_path)
                elif field_path.startswith(prefix + "__"):
                    normalized.add(field_path[len(prefix) + 2 :])
        return normalized

    def _extract_requested_fields(self, info: GraphQLResolveInfo) -> set[str]:
        """Extract requested fields from GraphQL query including nested fields."""
        requested_fields: set[str] = set()
        fragments = getattr(info, "fragments", {}) or {}
        # Nested fragments that repeat each other would otherwise double the work per level.
        seen: set[tuple[str, str]] = set()

        def collect(selection_set, parent_path=""):
            if not selection_set or not getattr(selection_set, "selections", None):
                return

            for selection in selection_set.selections:
                variables = getattr(info, "variable_values", None) or {}
                skip = get_directive_values(GraphQLSkipDirective, selection, variables)
                include = get_directive_values(
                    GraphQLIncludeDirective, selection, variables
                )
                if (skip and skip["if"]) or (include and not include["if"]):
                    continue
                if isinstance(selection, FieldNode):
                    field_name = selection.name.value
                    if field_name.startswith("__"):
                        continue
                    current_path = (
                        f"{parent_path}__{field_name}" if parent_path else field_name
                    )
                    requested_fields.add(current_path)
                    if selection.selection_set:
                        collect(selection.selection_set, current_path)
                elif isinstance(selection, InlineFragmentNode):
                    collect(selection.selection_set, parent_path)
                elif isinstance(selection, FragmentSpreadNode):
                    name = selection.name.value
                    fragment = fragments.get(name)
                    if fragment and (name, parent_path) not in seen:
                        seen.add((name, parent_path))
                        collect(fragment.selection_set, parent_path)

        try:
            for node in info.field_nodes or []:
                if node.selection_set:
                    collect(node.selection_set)
            return requested_fields
        except Exception as e:
            logger.warning(f"Failed to extract requested fields: {e}")
            return set()

    @staticmethod
    def _dedupe_paths(paths: list[str]) -> list[str]:
        seen: set[str] = set()
        unique: list[str] = []
        for path in paths:
            if not path or path in seen:
                continue
            seen.add(path)
            unique.append(path)
        return unique

    def _normalize_model_field_paths(self, requested_fields: set[str]) -> set[str]:
        """
        Normalize extracted GraphQL paths into model-relative field paths.

        Pagination queries expose model fields under an `items` wrapper:
        e.g. `items__orderItems__id`. For relationship analysis we need
        `orderItems__id`.
        """
        normalized: set[str] = set()
        root_fields = {
            field_path.split("__", 1)[0] for field_path in requested_fields if field_path
        }
        is_paginated_result = "items" in root_fields and "pageInfo" in root_fields

        for field_path in requested_fields:
            if not field_path:
                continue

            candidate = field_path

            if is_paginated_result:
                if candidate == "items" or candidate.startswith("pageInfo"):
                    continue
                if candidate.startswith("items__"):
                    candidate = candidate[len("items__") :]

            # Relay-style wrappers
            if candidate in {"edges", "node"}:
                continue
            if candidate.startswith("edges__node__"):
                candidate = candidate[len("edges__node__") :]
            elif candidate.startswith("node__"):
                candidate = candidate[len("node__") :]

            if candidate:
                normalized.add(candidate)

        return normalized

    @staticmethod
    def _resolve_relation_segment(
        current_model: type[models.Model],
        segment: str,
    ) -> tuple[Optional[Any], Optional[type[models.Model]]]:
        """Resolve a single path segment to a relation field and its related model.

        Handles regular relations (FK, O2O, M2M, reverse FK) as well as
        GenericRelation fields from ``django.contrib.contenttypes``.
        """
        try:
            try:
                field = current_model._meta.get_field(segment)
            except FieldDoesNotExist:
                field = current_model._meta.get_field(to_snake_case(segment))
            if getattr(field, "is_relation", False):
                return field, getattr(field, "related_model", None)
            # GenericRelation has is_relation=True on modern Django,
            # but guard against older versions or edge cases.
            if _GenericRelation is not None and isinstance(field, _GenericRelation):
                return field, getattr(field, "related_model", None)
            return None, None
        except FieldDoesNotExist:
            pass

        if hasattr(current_model._meta, "related_objects"):
            for rel in current_model._meta.related_objects:
                if rel.get_accessor_name() in {segment, to_snake_case(segment)}:
                    return rel, rel.related_model

        return None, None

    def _measure_selection(
        self,
        selection_set,
        fragments: dict[str, Any],
        depth: int,
        memo: dict[tuple[str, int], tuple[int, int]],
        variables: Optional[dict[str, Any]] = None,
        active_fragments: Optional[set[str]] = None,
    ) -> tuple[int, int]:
        """Return (deepest level, complexity), guarding cyclic fragments and directives."""
        deepest = complexity = 0
        vars_dict = variables or {}
        active = active_fragments if active_fragments is not None else set()
        for selection in getattr(selection_set, "selections", None) or ():
            skip = get_directive_values(GraphQLSkipDirective, selection, vars_dict)
            include = get_directive_values(GraphQLIncludeDirective, selection, vars_dict)
            if (skip and skip.get("if")) or (include is not None and not include.get("if")):
                continue
            if isinstance(selection, FieldNode):
                within = depth <= self.config.max_query_depth
                deepest = max(deepest, depth)
                complexity += 1 + depth if within else 0
                part = self._measure_selection(
                    selection.selection_set,
                    fragments,
                    depth + 1,
                    memo,
                    vars_dict,
                    active,
                )
            elif isinstance(selection, InlineFragmentNode):
                part = self._measure_selection(
                    selection.selection_set,
                    fragments,
                    depth,
                    memo,
                    vars_dict,
                    active,
                )
            else:
                frag_name = selection.name.value
                if frag_name in active:
                    continue
                key = (frag_name, depth)
                if key not in memo:
                    fragment = fragments.get(frag_name)
                    active.add(frag_name)
                    try:
                        memo[key] = self._measure_selection(
                            getattr(fragment, "selection_set", None),
                            fragments,
                            depth,
                            memo,
                            vars_dict,
                            active,
                        )
                    finally:
                        active.discard(frag_name)
                part = memo[key]
            deepest = max(deepest, part[0])
            complexity += part[1]
        return deepest, complexity

    def _get_select_related_fields(
        self,
        model: type[models.Model],
        requested_fields: set[str],
        *,
        model_relative=False,
    ) -> list[str]:
        """Determine which fields should use select_related, including nested ones."""
        select_related: list[str] = []
        normalized_paths = (
            requested_fields
            if model_relative
            else self._normalize_model_field_paths(requested_fields)
        )

        for field_path in normalized_paths:
            # We only care about potential relationship paths
            current_model = model
            parts = field_path.split("__")
            valid_path = []

            # Check if this path corresponds to a chain of ForeignKeys/OneToOneFields
            is_valid_chain = True
            for part in parts:
                relation, related_model = self._resolve_relation_segment(
                    current_model, part
                )
                if relation is None or related_model is None:
                    is_valid_chain = False
                    break

                # select_related supports forward FK/O2O and reverse O2O relations
                is_single_relation = isinstance(
                    relation, (ForeignKey, OneToOneField)
                ) or bool(getattr(relation, "one_to_one", False))
                if not is_single_relation:
                    is_valid_chain = False
                    break

                valid_path.append(relation.name)
                current_model = related_model

            if is_valid_chain and valid_path:
                select_related.append("__".join(valid_path))

        deduped = self._dedupe_paths(select_related)
        return self._remove_subsumed_paths(deduped)

    @staticmethod
    def _remove_subsumed_paths(paths: list[str]) -> list[str]:
        """Remove shorter paths that are prefixes of longer ones.

        E.g. when both ``author`` and ``author__department`` are present,
        ``author`` is redundant because ``select_related('author__department')``
        already joins the author table.
        """
        if len(paths) <= 1:
            return paths
        # Sort longest first so we check broader paths against narrower ones
        sorted_paths = sorted(paths, key=len, reverse=True)
        kept: list[str] = []
        for path in sorted_paths:
            prefix = path + "__"
            # Keep this path only if no already-kept path starts with it
            if not any(k.startswith(prefix) for k in kept):
                kept.append(path)
        return kept

    def _get_prefetch_related_fields(
        self,
        model: type[models.Model],
        requested_fields: set[str],
        *,
        model_relative=False,
    ) -> list[str]:
        """Determine which fields should use prefetch_related."""
        prefetch_related: list[str] = []
        normalized_paths = (
            requested_fields
            if model_relative
            else self._normalize_model_field_paths(requested_fields)
        )

        for field_path in normalized_paths:
            parts = field_path.split("__")
            current_model = model
            current_path = []
            needs_prefetch = False

            # Traverse the path to find where we hit a ManyToMany or Reverse Relation
            for part in parts:
                if len(current_path) >= self.config.max_prefetch_depth:
                    break
                relation, related_model = self._resolve_relation_segment(
                    current_model, part
                )
                if relation is None or related_model is None:
                    break

                accessor = getattr(relation, "get_accessor_name", None)
                current_path.append(accessor() if callable(accessor) else relation.name)
                is_prefetch_needed = isinstance(relation, ManyToManyField) or bool(
                    getattr(relation, "many_to_many", False)
                    or getattr(relation, "one_to_many", False)
                )
                # GenericRelation always requires prefetch_related
                if not is_prefetch_needed and _GenericRelation is not None:
                    is_prefetch_needed = isinstance(relation, _GenericRelation)
                needs_prefetch = needs_prefetch or is_prefetch_needed
                if needs_prefetch:
                    prefetch_related.append("__".join(current_path))

                current_model = related_model

        return self._remove_subsumed_paths(self._dedupe_paths(prefetch_related))

    def _calculate_depth_and_complexity(
        self, info: GraphQLResolveInfo
    ) -> tuple[int, int]:
        """Calculate the maximum query depth and its complexity score."""
        fragments = getattr(info, "fragments", {}) or {}
        variables = getattr(info, "variable_values", None) or {}
        memo: dict[tuple[str, int], tuple[int, int]] = {}
        try:
            parts = [
                self._measure_selection(
                    getattr(node, "selection_set", None),
                    fragments,
                    1,
                    memo,
                    variables,
                )
                for node in info.field_nodes or []
            ]
        except Exception as e:
            logger.warning(f"Failed to measure query: {e}")
            return 1, 1
        return (
            max((part[0] for part in parts), default=0) or 1,
            sum(part[1] for part in parts),
        )

    def _estimate_query_count(
        self,
        model: type[models.Model],
        requested_fields: set[str],
        *,
        model_relative=False,
    ) -> int:
        """Estimate number of database queries without optimization."""
        query_count = 1  # Base query

        normalized_paths = (
            requested_fields
            if model_relative
            else self._normalize_model_field_paths(requested_fields)
        )
        for field_name in normalized_paths:
            root_field = field_name.split("__", 1)[0]
            relation, _ = self._resolve_relation_segment(model, root_field)
            if relation is not None:
                query_count += 1

        return query_count

    def _get_only_fields(
        self,
        model: type[models.Model],
        requested_fields: set[str],
        *,
        model_relative=False,
    ) -> list[str]:
        """Extract concrete model column names for ``QuerySet.only()``."""
        normalized = (
            requested_fields
            if model_relative
            else self._normalize_model_field_paths(requested_fields)
        )
        if not normalized:
            return []

        try:
            from ...core.meta import get_model_graphql_meta

            graphql_meta = get_model_graphql_meta(model)
            if getattr(graphql_meta, "_operation_guards", None) or getattr(
                graphql_meta, "_field_guards", None
            ):
                return []
            access_cfg = getattr(graphql_meta, "access", None)
            if getattr(access_cfg, "guards", None) or getattr(access_cfg, "operations", None):
                return []
        except Exception:
            pass

        concrete_names: list[str] = []
        pk_name = model._meta.pk.attname if model._meta.pk else "id"
        concrete_names.append(pk_name)

        try:
            from ...extensions.multitenancy import get_tenant_field_config

            tenant_cfg = get_tenant_field_config(model, schema_name=self.schema_name)
            if tenant_cfg and getattr(tenant_cfg, "field_name", None):
                try:
                    t_field = model._meta.get_field(tenant_cfg.field_name)
                    if getattr(t_field, "concrete", False) and hasattr(t_field, "attname"):
                        concrete_names.append(t_field.attname)
                except FieldDoesNotExist:
                    pass
        except Exception:
            pass

        for field_path in normalized:
            parts = field_path.split("__")
            current_model = model
            relation_prefix: list[str] = []
            for idx, part in enumerate(parts):
                try:
                    try:
                        field = current_model._meta.get_field(part)
                    except FieldDoesNotExist:
                        field = current_model._meta.get_field(to_snake_case(part))
                except FieldDoesNotExist:
                    return []

                is_last = idx == len(parts) - 1
                is_single_rel = isinstance(field, (ForeignKey, OneToOneField)) or bool(
                    getattr(field, "one_to_one", False) and getattr(field, "is_relation", False)
                )

                if not getattr(field, "concrete", False):
                    if is_single_rel and not is_last:
                        related_model = getattr(field, "related_model", None)
                        if related_model is None:
                            return []
                        relation_prefix.append(field.name)
                        rel_pk = related_model._meta.pk.attname if related_model._meta.pk else "id"
                        concrete_names.append("__".join([*relation_prefix, rel_pk]))
                        current_model = related_model
                        continue
                    if is_single_rel and is_last:
                        return []
                    break

                if is_single_rel and not is_last:
                    related_model = getattr(field, "related_model", None)
                    if related_model is None:
                        return []
                    concrete_names.append("__".join([*relation_prefix, field.attname]))
                    relation_prefix.append(field.name)
                    rel_pk = related_model._meta.pk.attname if related_model._meta.pk else "id"
                    concrete_names.append("__".join([*relation_prefix, rel_pk]))
                    current_model = related_model
                    continue

                col_name = field.attname
                concrete_names.append(
                    "__".join([*relation_prefix, col_name]) if relation_prefix else col_name
                )
                break

        seen: set[str] = set()
        unique: list[str] = []
        for name in concrete_names:
            if name not in seen:
                seen.add(name)
                unique.append(name)
        return unique
