"""
Ordering helpers for query generation.
"""

import logging
from typing import Any, List, Optional, Tuple, Type

from django.core.exceptions import FieldDoesNotExist
from django.db import models
from django.db.models import Count

from ...config_proxy import get_setting
from ..introspector import ModelIntrospector

logger = logging.getLogger(__name__)

DEFAULT_ORDERING_FALLBACK = ["-pk"]


def get_default_ordering(
    ordering_config, model: Optional[type[models.Model]] = None
) -> list[str]:
    if ordering_config and getattr(ordering_config, "default", None):
        return list(ordering_config.default)
    if model is not None and getattr(getattr(model, "_meta", None), "pk", None) is not None:
        return [f"-{model._meta.pk.name}"]
    return list(DEFAULT_ORDERING_FALLBACK)


def apply_count_annotations_for_ordering(
    queryset: models.QuerySet,
    model: type,
    order_by: list[str],
) -> tuple[models.QuerySet, list[str]]:
    """
    Annotate queryset for any order_by fields that request <relation>_count or <relation>__count.
    Supports forward ManyToMany and reverse relations using accessor names.
    Returns updated queryset and a possibly transformed order_by list.
    """
    from ..filters.applicator.field_applicator import relation_aggregate

    relations = {}
    columns = {field.name for field in model._meta.concrete_fields}
    for field in model._meta.get_fields():
        if getattr(field, "many_to_many", False) or getattr(field, "one_to_many", False):
            accessor = getattr(field, "get_accessor_name", None)
            relations[accessor() if accessor else field.name] = field.name
            relations[field.name] = field.name

    new_order_by: list[str] = []
    for spec in order_by or []:
        name = spec.lstrip("-")
        base = name[: -len("_count")].rstrip("_") if name.endswith("_count") else None
        if base in relations and name not in columns:
            # A subquery per count: joined counts would multiply each other.
            alias = f"{base}_count"
            queryset = queryset.annotate(
                **{alias: relation_aggregate(model, Count(relations[base]))}
            )
            spec = f"-{alias}" if spec.startswith("-") else alias
        new_order_by.append(spec)

    return queryset, new_order_by


def _validate_unconfigured_ordering_spec(
    model: type[models.Model], spec: str, max_depth: int
) -> None:
    path = spec.lstrip("-")
    if not path or path == "?":
        raise ValueError(f"Unsupported ordering field: {spec}")
    segments = path.split("__")
    if len(segments) - 1 > max_depth:
        raise ValueError(
            f"Ordering path '{spec}' exceeds maximum relation depth ({max_depth})."
        )
    current_model = model
    for idx, segment in enumerate(segments):
        is_last = idx == len(segments) - 1
        if is_last and segment.endswith("_count"):
            return
        try:
            field = current_model._meta.get_field(segment)
        except FieldDoesNotExist:
            if len(segments) == 1:
                try:
                    introspector = ModelIntrospector.for_model(current_model)
                    if segment in introspector.properties:
                        return
                except Exception:
                    pass
            return
        if getattr(field, "many_to_many", False) or getattr(field, "one_to_many", False):
            raise ValueError(
                f"Ordering across to-many relation '{spec}' is not allowed."
            )
        if not is_last:
            related_model = getattr(field, "related_model", None)
            if related_model is None:
                return
            current_model = related_model


def normalize_ordering_specs(
    order_by: Optional[list[str]],
    ordering_config,
    schema_name: Optional[str] = None,
    model: Optional[type[models.Model]] = None,
) -> list[str]:
    """
    Apply default ordering and validate specs against GraphQLMeta configuration.
    """
    normalized = [spec for spec in (order_by or []) if spec]
    if not normalized:
        normalized = get_default_ordering(ordering_config, model=model)

    allowed = getattr(ordering_config, "allowed", None) or []
    if allowed and normalized:
        invalid = [spec for spec in normalized if spec.lstrip("-") not in allowed]
        if invalid:
            raise ValueError(
                f"Unsupported ordering fields for {schema_name or 'default'}: {', '.join(invalid)}"
            )
    elif normalized:
        default_specs = set(getattr(ordering_config, "default", None) or [])
        max_depth = int(
            get_setting("query_settings.max_ordering_depth", 2, schema_name=schema_name)
            or 2
        )
        for spec in normalized:
            if spec in default_specs:
                continue
            if spec.lstrip("-") == "?":
                raise ValueError(
                    f"Random ordering ('?') is not allowed for {schema_name or 'default'}."
                )
            if model is not None:
                _validate_unconfigured_ordering_spec(model, spec, max_depth)

    return normalized


def split_order_specs(
    model: type[models.Model], order_by: list[str]
) -> tuple[list[str], list[str]]:
    """Split order_by specs into DB fields and property-based fields."""
    if not order_by:
        return [], []
    try:
        introspector = ModelIntrospector.for_model(model)
        prop_names = set(introspector.properties.keys())
    except (AttributeError, TypeError) as e:
        logger.debug(f"Could not introspect model {model.__name__} for properties: {e}")
        prop_names = set()
    db_specs: list[str] = []
    prop_specs: list[str] = []
    for spec in order_by:
        name = spec[1:] if spec.startswith("-") else spec
        if name in prop_names:
            prop_specs.append(spec)
        else:
            db_specs.append(spec)
    return db_specs, prop_specs


def safe_prop_value(obj: Any, prop_name: str):
    """Return a comparable key for property sorting, nulls last."""
    try:
        val = getattr(obj, prop_name)
    except AttributeError:
        val = None
    if val is None:
        return (1, None)
    # If value is not directly comparable, fall back to string representation
    try:
        _ = val < val  # type check to ensure comparable
        return (0, val)
    except TypeError:
        return (0, str(val))


def apply_property_ordering(
    items: list[Any], prop_specs: list[str]
) -> list[Any]:
    """Apply stable multi-key sort on a Python list based on property specs (nulls always last)."""
    if not prop_specs:
        return items
    # Stable sort: apply from last to first
    for spec in reversed(prop_specs):
        desc = spec.startswith("-")
        name = spec[1:] if desc else spec
        try:
            non_nulls = []
            nulls = []
            for obj in items:
                key = safe_prop_value(obj, name)
                if key[0] == 1:
                    nulls.append(obj)
                else:
                    non_nulls.append(obj)
            non_nulls.sort(key=lambda o: safe_prop_value(o, name), reverse=desc)
            items[:] = [*non_nulls, *nulls]
        except TypeError as e:
            # If sorting fails due to incompatible types, skip this spec
            logger.debug(f"Property ordering failed for '{name}': {e}")
            continue
    return items
