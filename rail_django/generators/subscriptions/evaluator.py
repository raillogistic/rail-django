"""
Filter evaluation logic for subscriptions.
"""

import copy
import logging
import re
from datetime import timedelta
from typing import Any, Callable, Optional

from django.db import models
from django.utils import timezone

from ..filters.security import FilterSecurityError, validate_regex_pattern
from .utils import _coerce_date

logger = logging.getLogger(__name__)

_DATE_SUFFIXES = ("today", "yesterday", "this_week", "past_week", "this_month", "past_month", "this_year", "past_year")


def _coerce_model_value(value: Any) -> Any:
    if isinstance(value, models.Model): return value.pk
    return value


def _coerce_expected(value: Any) -> Any:
    if isinstance(value, models.Model): return value.pk
    if isinstance(value, (list, tuple, set)):
        coerced = [item.pk if isinstance(item, models.Model) else item for item in value]
        return tuple(coerced) if isinstance(value, tuple) else coerced
    return value


def _compare_value(value: Any, lookup: str, expected: Any) -> bool:
    value = _coerce_model_value(value)
    expected = _coerce_expected(expected)
    if lookup == "exact": return value == expected
    if lookup == "iexact":
        if value is None or expected is None: return False
        return str(value).lower() == str(expected).lower()
    if lookup in {"contains", "icontains"}:
        if value is None or expected is None: return False
        haystack, needle = str(value), str(expected)
        if lookup == "icontains": haystack, needle = haystack.lower(), needle.lower()
        return needle in haystack
    if lookup in {"startswith", "istartswith"}:
        if value is None or expected is None: return False
        haystack, needle = str(value), str(expected)
        if lookup == "istartswith": haystack, needle = haystack.lower(), needle.lower()
        return haystack.startswith(needle)
    if lookup in {"endswith", "iendswith"}:
        if value is None or expected is None: return False
        haystack, needle = str(value), str(expected)
        if lookup == "iendswith": haystack, needle = haystack.lower(), needle.lower()
        return haystack.endswith(needle)
    if lookup == "in":
        if expected is None: return False
        try: return value in expected
        except Exception: return False
    if lookup == "isnull": return bool(expected) == (value is None)
    if lookup in {"gt", "gte", "lt", "lte"}:
        if value is None or expected is None: return False
        if lookup == "gt": return value > expected
        if lookup == "gte": return value >= expected
        if lookup == "lt": return value < expected
        return value <= expected
    if lookup == "range":
        if value is None or expected is None: return False
        try: lower, upper = expected
        except Exception: return False
        return lower <= value <= upper
    if lookup == "year": return getattr(value, "year", None) == expected
    if lookup == "month": return getattr(value, "month", None) == expected
    if lookup == "day": return getattr(value, "day", None) == expected
    if lookup in {"regex", "iregex"}:
        if value is None or expected is None: return False
        pattern = validate_regex_pattern(str(expected))
        flags = re.IGNORECASE if lookup == "iregex" else 0
        try: return re.search(pattern, str(value), flags) is not None
        except Exception: return False
    if lookup in {"has_key", "has_keys", "has_any_keys"}:
        if not isinstance(value, dict): return False
        if lookup == "has_key": return expected in value
        if lookup == "has_keys": return all(key in value for key in (expected or []))
        return any(key in value for key in (expected or []))
    if lookup == "week_day":
        date_value = _coerce_date(value)
        if date_value is None or expected is None: return False
        try: expected_day = int(expected)
        except (TypeError, ValueError): return False
        return ((date_value.isoweekday() % 7) + 1) == expected_day
    if lookup in {"today", "yesterday", "this_week", "past_week", "this_month", "past_month", "this_year", "past_year"}:
        if not expected: return True
        date_value = _coerce_date(value)
        if date_value is None: return False
        today = timezone.localdate()
        if lookup == "today": return date_value == today
        if lookup == "yesterday": return date_value == (today - timedelta(days=1))
        if lookup in {"this_week", "past_week"}:
            this_week_start = today - timedelta(days=today.weekday())
            if lookup == "this_week": return this_week_start <= date_value <= (this_week_start + timedelta(days=6))
            return (this_week_start - timedelta(days=7)) <= date_value <= (this_week_start - timedelta(days=1))
        if lookup in {"this_month", "past_month"}:
            this_month_start = today.replace(day=1)
            if lookup == "this_month":
                if today.month == 12: next_start = today.replace(year=today.year + 1, month=1, day=1)
                else: next_start = today.replace(month=today.month + 1, day=1)
                return this_month_start <= date_value <= (next_start - timedelta(days=1))
            if this_month_start.month == 1: past_start = this_month_start.replace(year=this_month_start.year - 1, month=12, day=1)
            else: past_start = this_month_start.replace(month=this_month_start.month - 1, day=1)
            return past_start <= date_value <= (this_month_start - timedelta(days=1))
        if lookup in {"this_year", "past_year"}:
            this_year_start = today.replace(month=1, day=1)
            if lookup == "this_year": return this_year_start <= date_value <= today.replace(month=12, day=31)
            past_start = this_year_start.replace(year=this_year_start.year - 1)
            return past_start <= date_value <= (this_year_start - timedelta(days=1))
    return False


def _read_expected(instance: models.Model, name: str, lookup: str, expected: Any) -> Any:
    """Convert a filter value to the type of the field ("5" -> 5 for an id)."""
    if lookup in {"isnull", "regex", "iregex", "has_key", "has_keys", "has_any_keys"}:
        return expected
    if lookup in {"year", "month", "day", "week_day", "hour"}:
        return int(expected)
    field = instance._meta.get_field(instance._meta.pk.name if name == "pk" else name)
    field = getattr(field, "target_field", field)
    if isinstance(expected, (list, tuple, set)):
        return [field.to_python(item) for item in expected]
    return field.to_python(expected)


def _evaluate_operator(instance: models.Model, name: str, op: str, expected: Any, lookup: Optional[str]) -> bool:
    value = getattr(instance, name)
    if lookup in _DATE_SUFFIXES:
        return _compare_value(value, lookup, expected)
    if lookup == "between":
        low, high = _read_expected(instance, name, lookup, expected)
        return _compare_value(value, "range", (low, high))
    if lookup == "date":
        return _coerce_date(value) == models.DateField().to_python(expected)
    if lookup == "neq":
        return value is not None and not _compare_value(value, "exact", _read_expected(instance, name, lookup, expected))
    if lookup == "not_in":
        return value is not None and not _compare_value(value, "in", _read_expected(instance, name, lookup, expected))
    if lookup is None:
        raise ValueError(f"Filter {name}.{op} cannot be checked on a deleted record")
    return _compare_value(value, lookup, _read_expected(instance, name, lookup, expected))


def _evaluate_where(instance: models.Model, where: dict[str, Any], lookup_for: Callable[[str], Optional[str]]) -> bool:
    """
    Evaluate a GraphQL ``where`` input on a record that is no longer in the database.

    Own fields and forward relations are supported. Anything else (related lists,
    aggregates) raises: those rows may be gone too.
    """
    for key, condition in where.items():
        if condition is None: continue
        if key == "AND": matched = all(_evaluate_where(instance, item, lookup_for) for item in condition)
        elif key == "OR": matched = not condition or any(_evaluate_where(instance, item, lookup_for) for item in condition)
        elif key == "NOT": matched = not _evaluate_where(instance, condition, lookup_for)
        else:
            name = key.removesuffix("_rel")
            field = instance._meta.get_field(instance._meta.pk.name if name in {"id", "pk"} else name)
            if field.auto_created and field.is_relation or field.many_to_many:
                raise ValueError(f"Filter {key} cannot be checked on a deleted record")
            if field.is_relation and (key != name or not all(map(lookup_for, condition))):
                related = getattr(instance, field.name)
                matched = related is not None and _evaluate_where(related, condition, lookup_for)
            else:
                matched = all(
                    _evaluate_operator(instance, field.name, op, expected, lookup_for(op))
                    for op, expected in condition.items() if expected is not None
                )
        if not matched: return False
    return True


def _matches_filters(instance: models.Model, model: type[models.Model], filters: Optional[dict[str, Any]], nested_filter_applicator: Any, *, use_db: bool) -> bool:
    if not filters: return True
    filters = copy.deepcopy(filters)
    try:
        if use_db:
            queryset = model._default_manager.filter(pk=instance.pk)
            return nested_filter_applicator.apply_where_filter(queryset, filters, model).exists()
        return _evaluate_where(instance, filters, nested_filter_applicator._get_lookup_for_operator)
    except Exception as exc:
        logger.warning("Subscription filter evaluation failed for %s: %s", model.__name__, exc)
        return False
