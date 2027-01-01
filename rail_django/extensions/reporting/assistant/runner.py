"""Run a checked report form, with the rights of the person who asks."""

from __future__ import annotations

import logging
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, time, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import DatabaseError, OperationalError, connections, transaction
from django.db.models import Avg, Count, F, Func, Max, Min, Q, Sum, TextField
from django.db.models.functions import TruncDay, TruncMonth, TruncQuarter, TruncYear
from django.utils import timezone

from ..types import ReportingError
from .config import assistant_setting
from .spec import GRAINS, MAX_LIMIT, MAX_LIST, Column, Condition, Spec, condition_text, period_bounds, validate_spec

logger = logging.getLogger(__name__)

PREVIEW_ROWS = 200
MAX_PERIODS = 36
TIMEOUT_MS = 10_000
_TRUNC = {"day": TruncDay, "month": TruncMonth, "quarter": TruncQuarter, "year": TruncYear}
_AGGREGATES = {"sum": Sum, "avg": Avg, "min": Min, "max": Max}
_FOLDED_OPS = {"eq", "in", "contains", "starts_with"}
_LOOKUPS = {"eq": "exact", "in": "in", "gt": "gt", "gte": "gte", "lt": "lt", "lte": "lte", "contains": "icontains", "starts_with": "istartswith"}


# Capitals too: a database in the « C » locale does not lower « É ».
_ACCENTS = ("àâäáãåçéèêëíìîïñóòôöõúùûüýÿÀÂÄÁÃÅÇÉÈÊËÍÌÎÏÑÓÒÔÖÕÚÙÛÜÝŸ", "aaaaaaceeeeiiiinooooouuuuyy" * 2)


class _Folded(Func):
    """Lower case without accents, so that « electricite » finds « Électricité »."""

    function = "TRANSLATE"
    template = "TRANSLATE(LOWER((%(expressions)s)::text), '" + _ACCENTS[0] + "', '" + _ACCENTS[1] + "')"
    output_field = TextField()


def _zone() -> ZoneInfo:
    """Days are those of the users, not of the server."""
    return ZoneInfo(assistant_setting("time_zone") or settings.TIME_ZONE)


def _day_range(path: str, kind: str, first: Any, last: Any) -> Q:
    """Days ``first`` to ``last`` included; None leaves a side open."""
    zone, condition = _zone(), Q()
    if kind == "datetime":
        first = datetime.combine(first, time.min, zone) if first else None
        if last:
            return Q(**{f"{path}__lt": datetime.combine(last + timedelta(days=1), time.min, zone)}) & (
                Q(**{f"{path}__gte": first}) if first else condition
            )
    if first:
        condition &= Q(**{f"{path}__gte": first})
    if last:
        condition &= Q(**{f"{path}__lte": last})
    return condition


def _q(condition: Condition, path: str) -> Q:
    target, op, value = condition.target, condition.op, condition.value
    if op == "is_empty":
        empty = Q(**{f"{path}__isnull": True})
        if target.kind == "text" or (target.kind == "choice" and isinstance(target.choices[0][0], str)):
            empty |= Q(**{f"{path}__exact": ""})
        return empty if value else ~empty
    if op == "ne":
        return ~Q(**{f"{path}__exact": value})
    if target.kind in ("date", "datetime"):
        one_day = timedelta(days=1)
        if op == "period":
            first, last = period_bounds(value, timezone.localdate(timezone=_zone()))
        elif op == "between":
            first, last = value
        else:
            first = {"eq": value, "gte": value, "gt": value + one_day}.get(op)
            last = {"eq": value, "lte": value, "lt": value - one_day}.get(op)
        return _day_range(path, target.kind, first, last)
    if op == "between":
        return Q(**{f"{path}__gte": value[0], f"{path}__lte": value[1]})
    return Q(**{f"{path}__{_LOOKUPS[op]}": value})


def _expression(column: Column) -> Any:
    if not column.grain:
        return F(column.field.path)
    options = {"tzinfo": _zone()} if column.field.kind == "datetime" else {}
    return _TRUNC[column.grain](column.field.path, **options)


def _rows_of(spec: Spec, user: Any) -> Any:
    """The records this user may see, filtered."""
    source, model = spec.source, spec.source.model
    # A visibility rule may join several tables and repeat a record: keep only its key,
    # or every total would be multiplied.
    visible = model.filter_reporting_queryset(model._default_manager.all(), user)
    queryset = model._default_manager.filter(pk__in=visible.order_by().values("pk"))
    if source.annotate:
        queryset = source.annotate(queryset, user)
    for index, condition in enumerate(spec.filters):
        path = condition.target.path
        if condition.target.kind == "text" and condition.op in _FOLDED_OPS and connections[queryset.db].vendor == "postgresql":
            path = f"_folded{index}"
            queryset = queryset.alias(**{path: _Folded(F(condition.target.path))})
            fold = str.maketrans(*_ACCENTS)
            value = condition.value
            value = [v.lower().translate(fold) for v in value] if isinstance(value, list) else value.lower().translate(fold)
            condition = replace(condition, value=value)
        queryset = queryset.filter(_q(condition, path))
    return queryset.order_by()


@contextmanager
def _read_only(alias: str):
    """Time limit and, on PostgreSQL, a transaction the database itself keeps read-only."""
    with transaction.atomic(using=alias):
        if connections[alias].vendor == "postgresql":
            with connections[alias].cursor() as cursor:
                cursor.execute(f"SET LOCAL statement_timeout = {TIMEOUT_MS}")
                cursor.execute("SET LOCAL transaction_read_only = on")
        yield
        # Nothing to keep; it also puts both settings back for the caller's transaction.
        transaction.set_rollback(True, using=alias)


def _fetch(spec: Spec, user: Any, maximum: int) -> list[dict]:
    queryset = _rows_of(spec, user)
    # Short names of ours: a label can never collide with a column of the table.
    names = {item.key: f"r{index}" for index, item in enumerate([*spec.columns, *spec.measures])}
    selected = {names[column.key]: _expression(column) for column in spec.columns}
    measures = {
        names[m.key]: _AGGREGATES[m.function](m.field.path) if m.field else Count("pk") for m in spec.measures
    }
    if measures and not selected:
        with _read_only(queryset.db):
            rows = [queryset.aggregate(**measures)]
    else:
        queryset = queryset.values(**selected)
        if measures:
            queryset = queryset.annotate(**measures)
        for condition in spec.having:
            queryset = queryset.filter(_q(condition, names[condition.target.key]))
        sort = spec.sort or [(m.key, True) for m in spec.measures[:1]]
        ordering = [F(names[key]).desc(nulls_last=True) if desc else F(names[key]).asc(nulls_last=True) for key, desc in sort]
        # A complete order, so the same report is always cut at the same row.
        ordering += [names[c.key] for c in spec.columns if c.key not in dict(sort)] + ([] if measures else ["pk"])
        with _read_only(queryset.db):
            rows = list(queryset.order_by(*ordering)[:maximum])
    return [{key: row[name] for key, name in names.items()} for row in rows]


def _display(value: Any, item: Any) -> Any:
    """Labels instead of codes, local dates, two decimals."""
    if value is None:
        return None
    grain = getattr(item, "grain", "")
    if isinstance(value, datetime):
        value = timezone.localtime(value, _zone()).replace(tzinfo=None, microsecond=0) if timezone.is_aware(value) else value
        if grain:
            value = value.date()
    if grain and grain != "day":
        return {"month": f"{value:%Y-%m}", "quarter": f"{value:%Y} T{(value.month + 2) // 3}", "year": f"{value:%Y}"}[grain]
    if item.kind == "choice":
        return dict(item.field.choices).get(value, value)
    if isinstance(value, float) or item.kind == "money" or getattr(item, "function", "") == "avg":
        return Decimal(str(value)).quantize(Decimal("0.01"))
    return value


def _total(spec: Spec, rows: list[list]) -> list | None:
    """Sum of the amounts shown; none when they must not be added together."""
    items = [*spec.columns, *spec.measures]
    if len(rows) < 2:
        return None
    if spec.source.always_group_by:
        forced_indices = [
            i for i, item in enumerate(items)
            if item in spec.columns and item.field.name in spec.source.always_group_by
        ]
        # Allow totals when every row shares a single forced group value (e.g., all DZD).
        if not forced_indices or len({tuple(row[i] for i in forced_indices) for row in rows}) > 1:
            return None
    summed = [
        item.function in ("sum", "count") if item in spec.measures else not spec.measures and item.kind == "money" for item in items
    ]
    return [sum(row[i] or 0 for row in rows) if add else None for i, add in enumerate(summed)] if any(summed) else None


def _periods(found: set[str], grain: str) -> list[str]:
    """Every period from the first to the last, so that an empty month counts in the average."""
    size = {"month": 12, "quarter": 4, "year": 1}[grain]

    def number(text: str) -> int:
        return int(text[:4]) * size + (int(text[5:].lstrip("T")) - 1 if size > 1 else 0)

    def text(value: int) -> str:
        year, rest = divmod(value, size)
        return {"month": f"{year:04d}-{rest + 1:02d}", "quarter": f"{year:04d} T{rest + 1}", "year": f"{year:04d}"}[grain]

    numbers = [number(item) for item in found]
    if numbers and max(numbers) - min(numbers) >= MAX_PERIODS:
        raise ReportingError(f"Trop de colonnes : {MAX_PERIODS} périodes au plus. Ajoutez un filtre de date.")
    return [text(value) for value in range(min(numbers), max(numbers) + 1)] if numbers else []


def _pivoted(spec: Spec, rows: list[list]) -> tuple[list[dict], list[list], list | None]:
    """Columns, rows and total with one column per period, then the total and the average."""
    at, measure = spec.columns.index(spec.pivot), spec.measures[0]
    kept = [index for index in range(len(spec.columns)) if index != at]
    periods = _periods({row[at] for row in rows if row[at]}, spec.pivot.grain)
    undated = [None] if any(row[at] is None for row in rows) else []
    cells: dict[tuple, dict] = {}
    for row in rows:
        line = cells.setdefault(tuple(row[index] for index in kept), {})
        line[row[at]] = line.get(row[at], 0) + (row[-1] or 0)

    def figures(line: dict) -> list:
        dated = sum(line.get(period, 0) for period in periods)
        average = (Decimal(dated) / len(periods)).quantize(Decimal("0.01")) if periods else None
        return [*(line.get(period, 0) for period in [*periods, *undated]), sum(line.values()), average]

    lines = [[*key, *figures(line)] for key, line in sorted(cells.items(), key=lambda item: str(item[0]))]
    places = {spec.columns[index].key: place for place, index in enumerate(kept)}
    for key, descending in reversed(spec.sort or [(measure.key, True)]):
        place = places.get(key, -2)  # the measure, or the period itself: by total
        present = [line for line in lines if line[place] is not None]
        lines = sorted(present, key=lambda line: line[place], reverse=descending) + [line for line in lines if line[place] is None]

    forced = [places[column.key] for column in spec.columns if column.key in places and column.field.name in spec.source.always_group_by]
    total = None
    if len(lines) > 1 and len({tuple(line[place] for place in forced) for line in lines}) == 1:
        whole: dict = {}
        for line in cells.values():
            for period, value in line.items():
                whole[period] = whole.get(period, 0) + value
        total = [*[None] * len(kept), *figures(whole)]
    columns = [
        *({"key": spec.columns[index].key, "label": spec.columns[index].label, "kind": spec.columns[index].kind} for index in kept),
        *({"key": f"{spec.pivot.key}:{period}", "label": period or "Sans date", "kind": measure.kind} for period in [*periods, *undated]),
        {"key": measure.key, "label": "Total", "kind": measure.kind},
        {"key": f"{measure.key}:average", "label": f"Moyenne par {GRAINS[spec.pivot.grain]}", "kind": measure.kind},
    ]
    return columns, lines, total


def empty_reason(spec: Spec, user: Any) -> str:
    """Why a report is empty: the filters that match no record at all, tried one by one."""
    alone = []
    try:
        for condition in spec.filters[:8]:
            queryset = _rows_of(replace(spec, filters=[condition]), user)
            with _read_only(queryset.db):
                if not queryset.exists():
                    alone.append(condition)
    except DatabaseError:  # only an explanation: the empty report stays valid
        return ""
    if alone:
        return "Aucune donnée ne correspond à : " + " ; ".join(condition_text(item) for item in alone) + "."
    if len(spec.filters) > 1:
        return "Chaque filtre trouve des données, mais aucune ligne ne les remplit tous à la fois. Retirez-en un."
    return ""


def run_spec(spec: Spec, user: Any, *, maximum: int = PREVIEW_ROWS) -> dict:
    """Return the columns, rows and total of a report, at most ``maximum`` rows."""
    wanted = min(spec.limit or maximum, maximum)
    try:
        # One row more tells whether something was left out.
        found = _fetch(spec, user, (MAX_LIMIT if spec.pivot else wanted) + 1)
    except OperationalError as exc:
        logger.warning("Report assistant: query stopped (%s)", exc)
        raise ReportingError("Cette demande est trop lourde. Ajoutez un filtre, par exemple une période.") from exc
    except DatabaseError as exc:
        logger.exception("Report assistant: query failed")
        raise ReportingError("Cet état n'a pas pu être calculé.") from exc
    items = [*spec.columns, *spec.measures]
    if spec.pivot:
        if len(found) > MAX_LIMIT:
            raise ReportingError("Cette demande est trop lourde. Ajoutez un filtre, par exemple une période.")
        columns, rows, total = _pivoted(spec, [[_display(row[item.key], item) for item in items] for row in found])
        truncated = len(rows) > wanted and wanted != spec.limit
        # A total that counts rows left out would not match the table.
        return {"columns": columns, "rows": rows[:wanted], "total": total if len(rows) <= wanted else None, "truncated": truncated}
    rows = [[_display(row[item.key], item) for item in items] for row in found[:wanted]]
    truncated = len(found) > wanted and wanted != spec.limit
    return {
        "columns": [{"key": item.key, "label": item.label, "kind": item.kind} for item in items],
        "rows": rows,
        "total": None if truncated else _total(spec, rows),
        "truncated": truncated,
    }


def inspect_values(
    raw: Any,
    user: Any,
    scope: str,
    sources: dict[str, Any],
    *,
    maximum: int = MAX_LIST,
) -> dict:
    """Return DISTINCT non-empty text labels for 1–2 inspectable fields under the caller's rights."""
    if not isinstance(raw, dict):
        raise ReportingError("Demande d'inspection invalide.")
    unknown = set(raw) - {"action", "source", "fields", "filters", "message"}
    if unknown or not isinstance(raw.get("source"), str):
        raise ReportingError("Demande d'inspection invalide.")
    field_names = raw.get("fields")
    if not isinstance(field_names, list) or not (1 <= len(field_names) <= 3) or not all(isinstance(f, str) for f in field_names):
        raise ReportingError("L'inspection attend 1 à 3 colonnes consultables.")
    source = sources.get(raw["source"])
    if source is None:
        raise ReportingError(f"Données : « {raw['source']} » n'est pas disponible.")
    from .sources import readable_fields

    readable = readable_fields(source, user)
    for name in field_names:
        item = readable.get(name)
        if item is None or not item.inspectable:
            raise ReportingError(f"La colonne « {name} » ne peut pas être consultée.")
    spec = validate_spec(
        {"source": source.code, "columns": field_names, "filters": raw.get("filters") or []},
        user,
        scope,
        sources,
    )
    queryset = _rows_of(spec, user)
    paths = [col.field.path for col in spec.columns]
    non_empty = Q()
    for path in paths:
        non_empty |= (~Q(**{f"{path}__isnull": True}) & ~Q(**{f"{path}__exact": ""}))
    queryset = queryset.filter(non_empty)
    try:
        with _read_only(queryset.db):
            found = list(queryset.values_list(*paths).distinct().order_by(*paths)[: maximum + 1])
    except OperationalError as exc:
        logger.warning("Report assistant: inspect stopped (%s)", exc)
        raise ReportingError("La consultation des valeurs est trop lourde. Ajoutez un filtre.") from exc
    except DatabaseError as exc:
        logger.exception("Report assistant: inspect failed")
        raise ReportingError("Les valeurs n'ont pas pu être consultées.") from exc

    truncated = len(found) > maximum
    trimmed = found[:maximum]
    values = [row[0] for row in trimmed] if len(paths) == 1 else [list(row) for row in trimmed]
    return {
        "source": source.code,
        "fields": field_names,
        "values": values,
        "count": len(values),
        "truncated": truncated,
    }


__all__ = ["PREVIEW_ROWS", "empty_reason", "inspect_values", "run_spec"]
