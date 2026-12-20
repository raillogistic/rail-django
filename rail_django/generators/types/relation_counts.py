"""
Batch loading for generated ``<relation>_count`` fields.

Each count field resolves per row, so a page of N rows with K count columns ran
N*K ``COUNT(*)`` queries. List and page resolvers call
:func:`prefetch_relation_counts` once per page instead: one grouped query per
requested count field, cached on each instance for the count resolvers to read.
"""

import logging
from typing import Any, Callable, Iterable, Optional

from django.db import models
from django.db.models import Avg, Count, Max, Min, Sum
from graphene.utils.str_converters import to_camel_case, to_snake_case
from graphql import (
    FragmentSpreadNode,
    GraphQLIncludeDirective,
    GraphQLSkipDirective,
    InlineFragmentNode,
    get_directive_values,
)

try:
    from django.contrib.contenttypes.fields import GenericRelation
    from django.contrib.contenttypes.models import ContentType
except ImportError:  # contenttypes not installed
    GenericRelation = None
    ContentType = None

logger = logging.getLogger(__name__)

RELATION_COUNTS_ATTR = "_rail_relation_counts"
RELATION_STATS_ATTR = "_rail_relation_stats"


def get_cached_relation_count(instance: Any, accessor: str) -> Optional[int]:
    """Return the batched count for ``accessor`` if the page resolver loaded it."""
    cached = getattr(instance, RELATION_COUNTS_ATTR, None)
    if cached is None:
        return None
    return cached.get(accessor)


def get_cached_relation_stats(instance: Any, accessor: str) -> Optional[dict[str, Any]]:
    """Return the batched stats dict for ``accessor`` if the page resolver loaded it."""
    cached = getattr(instance, RELATION_STATS_ATTR, None)
    if cached is None:
        return None
    return cached.get(accessor)


def _collect_selection_names(
    selection_set: Any,
    info: Any,
    *,
    seen_fragments: Optional[set[str]] = None,
) -> set[str]:
    """Extract direct child field names (snake_case) from a GraphQL selection set."""
    if selection_set is None:
        return set()
    fragments = getattr(info, "fragments", None) or {}
    variables = getattr(info, "variable_values", None) or {}
    visited = seen_fragments if seen_fragments is not None else set()
    names: set[str] = set()

    for selection in getattr(selection_set, "selections", None) or ():
        skip = get_directive_values(GraphQLSkipDirective, selection, variables)
        include = get_directive_values(GraphQLIncludeDirective, selection, variables)
        if (skip and skip.get("if")) or (include is not None and not include.get("if")):
            continue
        if isinstance(selection, InlineFragmentNode):
            names.update(
                _collect_selection_names(
                    selection.selection_set, info, seen_fragments=visited
                )
            )
        elif isinstance(selection, FragmentSpreadNode):
            frag_name = selection.name.value
            if frag_name in visited:
                continue
            fragment = fragments.get(frag_name)
            if fragment is not None:
                visited.add(frag_name)
                try:
                    names.update(
                        _collect_selection_names(
                            getattr(fragment, "selection_set", None),
                            info,
                            seen_fragments=visited,
                        )
                    )
                finally:
                    visited.discard(frag_name)
        else:
            raw_name = getattr(getattr(selection, "name", None), "value", None)
            if raw_name and not raw_name.startswith("__"):
                names.add(to_snake_case(raw_name))
    return names


def extract_selected_stats_fields(
    info: Any,
    stats_field_name: Optional[str] = None,
) -> tuple[bool, set[str]]:
    """
    Inspect ``info.field_nodes`` for selected ``<relation>_stats`` subfields.

    Returns ``(has_filters_arg, selected_snake_field_names)``.
    When ``stats_field_name`` is ``None``, inspects the current resolver's node.
    """
    field_nodes = getattr(info, "field_nodes", None) or []
    if not field_nodes:
        return False, set()

    if stats_field_name is None:
        node = field_nodes[0]
        has_filters = any(
            getattr(getattr(arg, "name", None), "value", None) == "filters"
            for arg in (getattr(node, "arguments", None) or ())
        )
        return has_filters, _collect_selection_names(
            getattr(node, "selection_set", None), info
        )

    targets = {stats_field_name, to_camel_case(stats_field_name)}
    fragments = getattr(info, "fragments", None) or {}
    variables = getattr(info, "variable_values", None) or {}
    selected: set[str] = set()
    has_filters = False
    visited: set[str] = set()

    def walk(selection_set: Any) -> None:
        nonlocal has_filters
        if selection_set is None:
            return
        for selection in getattr(selection_set, "selections", None) or ():
            skip = get_directive_values(GraphQLSkipDirective, selection, variables)
            include = get_directive_values(GraphQLIncludeDirective, selection, variables)
            if (skip and skip.get("if")) or (include is not None and not include.get("if")):
                continue
            if isinstance(selection, InlineFragmentNode):
                walk(selection.selection_set)
            elif isinstance(selection, FragmentSpreadNode):
                frag_name = selection.name.value
                if frag_name in visited:
                    continue
                frag = fragments.get(frag_name)
                if frag is not None:
                    visited.add(frag_name)
                    try:
                        walk(getattr(frag, "selection_set", None))
                    finally:
                        visited.discard(frag_name)
            else:
                name = getattr(getattr(selection, "name", None), "value", None)
                if name in targets:
                    if any(
                        getattr(getattr(arg, "name", None), "value", None) == "filters"
                        for arg in (getattr(selection, "arguments", None) or ())
                    ):
                        has_filters = True
                    selected.update(
                        _collect_selection_names(
                            getattr(selection, "selection_set", None), info
                        )
                    )
                elif getattr(selection, "selection_set", None) is not None and name in {
                    "items",
                    "edges",
                    "node",
                }:
                    walk(selection.selection_set)

    for root_node in field_nodes:
        walk(getattr(root_node, "selection_set", None))
    return has_filters, selected


def build_stats_annotations(
    readable_fields: list[str],
    selected_fields: Optional[set[str]] = None,
) -> dict[str, Any]:
    """Build Django aggregate dict containing only selected stats fields."""
    annotations: dict[str, Any] = {}
    compute_all = not selected_fields
    if compute_all or "total_count" in selected_fields:
        annotations["total_count"] = Count("pk")

    agg_factories = (
        ("_sum", lambda fname: Sum(fname)),
        ("_avg", lambda fname: Avg(fname)),
        ("_min", lambda fname: Min(fname)),
        ("_max", lambda fname: Max(fname)),
        ("_count", lambda fname: Count(fname)),
        ("_distinct_count", lambda fname: Count(fname, distinct=True)),
    )
    for nf_name in readable_fields:
        for suffix, factory in agg_factories:
            key = f"{nf_name}{suffix}"
            if compute_all or key in selected_fields:
                annotations[key] = factory(nf_name)
    return annotations


def normalize_stats_result(
    aggregate_values: dict[str, Any],
    readable_fields: list[str],
    selected_fields: Optional[set[str]] = None,
) -> dict[str, Any]:
    """Normalize count/sum None values to 0 on stats dicts."""
    result = dict(aggregate_values)
    compute_all = not selected_fields
    if compute_all or "total_count" in selected_fields:
        result["total_count"] = result.get("total_count") or 0
    for nf_name in readable_fields:
        for suffix in ("_sum", "_count", "_distinct_count"):
            key = f"{nf_name}{suffix}"
            if compute_all or key in selected_fields:
                result[key] = result.get(key) or 0
    return result


def _count_accessor(field: Any) -> Optional[str]:
    """Attribute name of a to-many relation (the ``<name>_count`` prefix), else None."""
    if GenericRelation is not None and isinstance(field, GenericRelation):
        return field.name
    if field.auto_created and (field.one_to_many or field.many_to_many):
        return field.get_accessor_name()
    if field.many_to_many and not field.auto_created:
        return field.name
    return None


def _grouped_count_source(
    field: Any, model: type[models.Model], rows: list[models.Model], db: str
) -> tuple[models.QuerySet, str, Callable[[Any], Any]]:
    """
    Describe how to count a to-many ``field`` for ``rows`` from the related side.

    Returns ``(related queryset limited to rows, lookup back to the parent,
    parent key getter)``. The queryset starts from the related model's default
    manager, like the related manager the per-row resolver uses.
    """
    if GenericRelation is not None and isinstance(field, GenericRelation):
        content_type = ContentType.objects.db_manager(db).get_for_model(
            model, for_concrete_model=field.for_concrete_model
        )
        lookup = field.object_id_field_name
        queryset = field.related_model._default_manager.using(db).filter(
            **{
                field.content_type_field_name: content_type,
                f"{lookup}__in": [row.pk for row in rows],
            }
        )
        return queryset, lookup, lambda row: row.pk

    if field.auto_created:
        # Reverse FK / reverse M2M: group by the forward field on the related model.
        lookup = field.field.name
        key_attr = (
            field.field.target_field.attname
            if field.one_to_many
            else model._meta.pk.attname
        )
    else:
        lookup = field.related_query_name()
        key_attr = model._meta.pk.attname

    queryset = field.related_model._default_manager.using(db).filter(
        **{f"{lookup}__in": rows}
    )
    return queryset, lookup, lambda row: getattr(row, key_attr)


def prefetch_relation_counts(
    instances: Iterable[Any],
    info: Any,
    model: type[models.Model],
    analyzer: Any,
    apply_tenant_scope: Callable[..., models.QuerySet],
) -> None:
    """
    Load every requested ``<relation>_count`` field for ``instances`` in bulk.

    Relations whose grouped query fails are skipped: their count resolver then
    falls back to its own per-row query, so behaviour never changes.
    """
    rows = [
        row
        for row in instances
        if isinstance(row, models.Model) and row.pk is not None
    ]
    if not rows:
        return

    requested = {
        path
        for path in analyzer._model_field_paths(
            info, model, analyzer._extract_requested_fields(info)
        )
        if "__" not in path
    }
    if not requested:
        return

    db = rows[0]._state.db
    for field in model._meta.get_fields(include_hidden=False):
        if not getattr(field, "is_relation", False):
            continue
        accessor = _count_accessor(field)
        if accessor is None:
            continue
        count_name = f"{accessor}_count"
        if count_name not in requested and to_camel_case(count_name) not in requested:
            continue
        try:
            queryset, lookup, parent_key = _grouped_count_source(field, model, rows, db)
            queryset = apply_tenant_scope(
                queryset, info, queryset.model, operation="read"
            )
            counts = {
                str(key): total
                for key, total in queryset.order_by()
                .values(lookup)
                .annotate(_rail_total=Count("pk", distinct=True))
                .values_list(lookup, "_rail_total")
            }
        except Exception:
            logger.debug(
                "Batched count skipped for %s.%s",
                model.__name__,
                getattr(field, "name", field),
                exc_info=True,
            )
            continue

        for row in rows:
            cache = row.__dict__.setdefault(RELATION_COUNTS_ATTR, {})
            cache[accessor] = counts.get(str(parent_key(row)), 0)

    prefetch_relation_stats(rows, info, model, analyzer, apply_tenant_scope)


def prefetch_relation_stats(
    rows: list[models.Model],
    info: Any,
    model: type[models.Model],
    analyzer: Any,
    apply_tenant_scope: Callable[..., models.QuerySet],
) -> None:
    """Batch-load requested ``<relation>_stats`` aggregates for parent rows."""
    if not rows:
        return
    requested = {
        path
        for path in analyzer._model_field_paths(
            info, model, analyzer._extract_requested_fields(info)
        )
        if "__" not in path
    }
    if not requested:
        return

    from .objects import _is_numeric_model_field, _readable_fields

    db = rows[0]._state.db
    for field in model._meta.get_fields(include_hidden=False):
        if not getattr(field, "is_relation", False):
            continue
        accessor = _count_accessor(field)
        if accessor is None:
            continue
        stats_name = f"{accessor}_stats"
        if stats_name not in requested and to_camel_case(stats_name) not in requested:
            continue
        has_filters, selected_fields = extract_selected_stats_fields(
            info, stats_field_name=stats_name
        )
        if has_filters:
            continue
        related_model = getattr(field, "related_model", None)
        if related_model is None:
            continue
        numeric_field_names = [
            f.name
            for f in related_model._meta.get_fields()
            if _is_numeric_model_field(f)
        ]
        readable = _readable_fields(info, related_model, numeric_field_names)
        annotations = build_stats_annotations(readable, selected_fields or None)
        if not annotations:
            continue
        try:
            queryset, lookup, parent_key = _grouped_count_source(field, model, rows, db)
            queryset = apply_tenant_scope(
                queryset, info, queryset.model, operation="read"
            )
            grouped = list(queryset.order_by().values(lookup).annotate(**annotations))
        except Exception:
            logger.debug(
                "Batched stats skipped for %s.%s",
                model.__name__,
                getattr(field, "name", field),
                exc_info=True,
            )
            continue

        by_parent = {str(entry.pop(lookup)): entry for entry in grouped}
        empty_defaults = normalize_stats_result({}, readable, selected_fields or None)
        for row in rows:
            raw = by_parent.get(str(parent_key(row)))
            stats_dict = (
                normalize_stats_result(raw, readable, selected_fields or None)
                if raw is not None
                else dict(empty_defaults)
            )
            cache = row.__dict__.setdefault(RELATION_STATS_ATTR, {})
            cache[accessor] = stats_dict
