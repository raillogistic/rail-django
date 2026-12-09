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
from django.db.models import Count
from graphene.utils.str_converters import to_camel_case

try:
    from django.contrib.contenttypes.fields import GenericRelation
    from django.contrib.contenttypes.models import ContentType
except ImportError:  # contenttypes not installed
    GenericRelation = None
    ContentType = None

logger = logging.getLogger(__name__)

RELATION_COUNTS_ATTR = "_rail_relation_counts"


def get_cached_relation_count(instance: Any, accessor: str) -> Optional[int]:
    """Return the batched count for ``accessor`` if the page resolver loaded it."""
    cached = getattr(instance, RELATION_COUNTS_ATTR, None)
    if cached is None:
        return None
    return cached.get(accessor)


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
