"""
Strict reading of a report form.

The form is hostile input whoever wrote it: the AI, a modified page, or an old saved
report. It only holds names of the catalogue and plain values; everything else is refused.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

from django.conf import settings

from ..types import ReportingError
from .sources import DATES, NUMERIC, ReportSource, SourceField, allowed_sources, readable_fields

MAX_COLUMNS = 12
MAX_MEASURES = 8
MAX_FILTERS = 20
MAX_LIST = 250
MAX_TEXT = 200
MAX_LIMIT = 5000

GRAINS = {"day": "jour", "month": "mois", "quarter": "trimestre", "year": "année"}
FUNCTIONS = {"sum": "somme", "avg": "moyenne", "min": "minimum", "max": "maximum", "count": "nombre"}
PERIODS = {
    "today": "aujourd'hui", "this_week": "cette semaine", "last_week": "la semaine dernière", "this_month": "ce mois", "last_month": "le mois dernier",
    "this_quarter": "ce trimestre", "last_quarter": "le trimestre dernier", "this_year": "cette année",
    "last_year": "l'année dernière", "last_30_days": "les 30 derniers jours", "last_90_days": "les 90 derniers jours",
    "last_12_months": "les 12 derniers mois", "next_30_days": "les 30 prochains jours", "next_90_days": "les 90 prochains jours",
}
_ORDER = {"gt", "gte", "lt", "lte", "between"}
OPERATORS = {
    "text": {"eq", "ne", "in", "contains", "starts_with", "is_empty"},
    "choice": {"eq", "ne", "in", "is_empty"},
    "boolean": {"eq"},
    "number": {"eq", "ne", "in", "is_empty", *_ORDER},
    "money": {"eq", "ne", "in", "is_empty", *_ORDER},
    "date": {"eq", "is_empty", "period", *_ORDER},
    "datetime": {"eq", "is_empty", "period", *_ORDER},
}
OPERATOR_LABELS = {
    "eq": "est", "ne": "n'est pas", "in": "parmi", "contains": "contient", "starts_with": "commence par", "gt": "supérieur à",
    "gte": "à partir de", "lt": "inférieur à", "lte": "jusqu'à", "between": "entre", "period": "pendant",
}


@dataclass(frozen=True)
class Column:
    key: str
    field: SourceField
    grain: str = ""

    @property
    def label(self) -> str:
        return f"{self.field.label} ({GRAINS[self.grain]})" if self.grain else self.field.label

    @property
    def kind(self) -> str:
        if self.grain:
            return "date" if self.grain == "day" else "text"  # « 2026-03 », « 2026 T1 », « 2026 »
        return self.field.kind


@dataclass(frozen=True)
class Measure:
    key: str
    function: str
    field: Optional[SourceField] = None

    @property
    def label(self) -> str:
        return f"{self.field.label} ({FUNCTIONS[self.function]})" if self.field else "Nombre de lignes"

    @property
    def kind(self) -> str:
        return self.field.kind if self.field else "number"


@dataclass(frozen=True)
class Condition:
    target: Any  # SourceField, or Measure for a condition on a total
    op: str
    value: Any


@dataclass(frozen=True)
class Spec:
    source: ReportSource
    columns: list[Column]
    measures: list[Measure] = field(default_factory=list)
    filters: list[Condition] = field(default_factory=list)
    having: list[Condition] = field(default_factory=list)
    sort: list[tuple[str, bool]] = field(default_factory=list)
    limit: Optional[int] = None
    pivot: Optional[Column] = None  # a period shown as columns, with a total and an average
    clean: dict = field(default_factory=dict)


def _shown(raw: Any) -> str:
    """A refused value, short and safe to send back."""
    return str(raw)[:60].encode("utf-8", "replace").decode()


def _is_utf8(text: str) -> bool:
    """False for half a character (« \\ud800 »), which no database accepts."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _object(raw: Any, allowed: set[str], required: set[str], label: str) -> dict:
    if not isinstance(raw, dict):
        raise ReportingError(f"{label} : format invalide.")
    if set(raw) - allowed or required - set(raw):
        raise ReportingError(f"{label} : élément inconnu ou manquant.")
    return raw


def _list(raw: Any, maximum: int, label: str) -> list:
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > maximum:
        raise ReportingError(f"{label} : liste invalide ({maximum} éléments au plus).")
    return raw


def _name(raw: Any, known: Any, label: str) -> str:
    if not isinstance(raw, str) or raw not in known:
        raise ReportingError(f"{label} : « {_shown(raw)} » n'est pas disponible.")
    return raw


def _scalar(raw: Any, kind: str, choices: tuple, label: str) -> Any:
    """One value of the right type, or a refusal."""
    if kind in NUMERIC:
        try:
            number = None if isinstance(raw, bool) or not isinstance(raw, (int, float, str)) else Decimal(str(raw)[:40])
        except InvalidOperation:
            number = None
        if number is None or not number.is_finite() or abs(number) >= Decimal("1e15"):
            raise ReportingError(f"{label} : nombre invalide.")
        return number
    if kind in DATES:
        try:
            day = date.fromisoformat(raw)
        except (TypeError, ValueError):
            raise ReportingError(f"{label} : date invalide (AAAA-MM-JJ).") from None
        # The day after the last date of the calendar does not exist.
        if not 1900 <= day.year <= 2200:
            raise ReportingError(f"{label} : année invalide (1900 à 2200).")
        return day
    if kind == "boolean":
        if not isinstance(raw, bool):
            raise ReportingError(f"{label} : vrai ou faux attendu.")
        return raw
    if kind == "choice":
        for value, _ in choices:
            if type(raw) is type(value) and raw == value:
                return value
        raise ReportingError(f"{label} : valeur inconnue « {_shown(raw)} ».")
    if not isinstance(raw, str) or not raw.strip() or len(raw) > MAX_TEXT or "\x00" in raw or not _is_utf8(raw):
        raise ReportingError(f"{label} : texte invalide.")
    return raw.strip()


def _condition(target: Any, op: Any, raw: Any, *, label: str) -> Condition:
    kind, choices = target.kind, getattr(target, "choices", ())
    if not isinstance(op, str) or op not in OPERATORS[kind]:
        raise ReportingError(f"{label} : comparaison non permise.")
    if op == "is_empty":
        value = _scalar(raw, "boolean", (), label)
    elif op == "period":
        value = _name(raw, PERIODS, "Période")
    elif op in ("in", "between"):
        items = _list(raw, MAX_LIST, label)
        value = [_scalar(item, kind, choices, label) for item in items]
        if not value or (op == "between" and (len(value) != 2 or value[0] > value[1])):
            raise ReportingError(f"{label} : liste de valeurs invalide.")
    else:
        value = _scalar(raw, kind, choices, label)
    return Condition(target, op, value)


def _plain(value: Any) -> Any:
    """JSON form of a checked value, for storage."""
    if isinstance(value, list):
        return [_plain(item) for item in value]
    if isinstance(value, date):
        return value.isoformat()
    return str(value) if isinstance(value, Decimal) else value


def validate_spec(raw: Any, user: Any, scope: str, sources: Optional[dict[str, ReportSource]] = None) -> Spec:
    """
    Return the checked form, or raise ``ReportingError`` with a message for the user.

    ``sources``: what ``allowed_sources`` just returned for this user and scope, when the
    caller already has it.
    """
    raw = _object(raw, {"source", "columns", "measures", "filters", "having", "sort", "limit", "pivot"}, {"source"}, "Demande")
    sources = allowed_sources(user, scope) if sources is None else sources
    source = sources[_name(raw["source"], sources, "Données")]
    fields = readable_fields(source, user)

    columns: dict[str, Column] = {}
    # The period shown as columns is a grouping too, even when the form forgets to repeat it.
    listed, pivoted = _list(raw.get("columns"), MAX_COLUMNS, "Colonnes"), raw.get("pivot")
    if isinstance(pivoted, str) and not any(str(item).partition(".")[0] == pivoted.partition(".")[0] for item in listed):
        listed = [*listed, pivoted]
    for item in [*listed, *source.always_group_by]:
        name, _, grain = item.partition(".") if isinstance(item, str) else (item, "", "")
        target = fields[_name(name, fields, "Colonne")]
        if grain and (grain not in GRAINS or target.kind not in DATES):
            raise ReportingError(f"Colonne : « {_shown(item)} » n'est pas disponible.")
        key = f"{name}_{grain}" if grain else name
        columns.setdefault(key, Column(key, target, grain))

    measures: dict[str, Measure] = {}
    for item in _list(raw.get("measures"), MAX_MEASURES, "Calculs"):
        item = _object(item, {"field", "function"}, {"function"}, "Calcul")
        function = _name(item["function"], FUNCTIONS, "Calcul")
        if item.get("field") is None:
            if function != "count":
                raise ReportingError("Calcul : colonne manquante.")
            measure = Measure("count", "count")
        else:
            target = fields[_name(item["field"], fields, "Colonne")]
            if function == "count":
                raise ReportingError("Calcul : « count » compte les lignes, sans colonne.")
            if target.kind not in NUMERIC and not (function in ("min", "max") and target.kind == "date"):
                raise ReportingError(f"Calcul impossible sur « {target.label} ».")
            measure = Measure(f"{target.name}_{function}", function, target)
        if measure.key in columns:
            raise ReportingError("Calcul : nom déjà utilisé.")
        measures[measure.key] = measure
    if not columns and not measures:
        raise ReportingError("Choisissez au moins une colonne ou un calcul.")

    filters = []
    for item in _list(raw.get("filters"), MAX_FILTERS, "Filtres"):
        item = _object(item, {"field", "op", "value"}, {"field", "op", "value"}, "Filtre")
        target = fields[_name(item["field"], fields, "Colonne")]
        filters.append(_condition(target, item["op"], item["value"], label=f"Filtre « {target.label} »"))
    having = []
    if raw.get("having") and not columns:
        raise ReportingError("Un filtre sur total demande un regroupement.")
    for item in _list(raw.get("having"), MAX_MEASURES, "Filtres sur totaux"):
        item = _object(item, {"measure", "op", "value"}, {"measure", "op", "value"}, "Filtre sur total")
        target = measures[_name(item["measure"], measures, "Calcul")]
        having.append(_condition(target, item["op"], item["value"], label=f"Filtre « {target.label} »"))

    sort = []
    for item in _list(raw.get("sort"), MAX_COLUMNS, "Tri"):
        item = _object(item, {"by", "direction"}, {"by"}, "Tri")
        direction = _name(item.get("direction", "asc"), {"asc", "desc"}, "Sens du tri")
        sort.append((_name(item["by"], {**columns, **measures}, "Tri"), direction == "desc"))

    limit = raw.get("limit")
    if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_LIMIT):
        raise ReportingError(f"Nombre de lignes : de 1 à {MAX_LIMIT}.")

    pivot = None
    if raw.get("pivot") is not None:
        pivot = columns.get(_name(raw["pivot"], {f"{c.field.name}.{c.grain}" for c in columns.values() if c.grain}, "Période en colonnes").replace(".", "_"))
        if pivot.grain == "day" or len(measures) != 1 or next(iter(measures.values())).function not in ("sum", "count") or having:
            raise ReportingError("Période en colonnes : un mois, un trimestre ou une année, une seule somme ou un seul nombre, sans filtre sur total.")

    return Spec(
        source, list(columns.values()), list(measures.values()), filters, having, sort, limit, pivot,
        clean={
            "source": source.code,
            "columns": [f"{c.field.name}.{c.grain}" if c.grain else c.field.name for c in columns.values()],
            "measures": [{"function": m.function, **({"field": m.field.name} if m.field else {})} for m in measures.values()],
            "filters": [{"field": c.target.name, "op": c.op, "value": _plain(c.value)} for c in filters],
            "having": [{"measure": c.target.key, "op": c.op, "value": _plain(c.value)} for c in having],
            "sort": [{"by": key, "direction": "desc" if desc else "asc"} for key, desc in sort],
            "limit": limit,
            **({"pivot": f"{pivot.field.name}.{pivot.grain}"} if pivot else {}),
        },
    )


def period_bounds(period: str, today: date) -> tuple[date, date]:
    """First and last day, both included."""
    month = today.replace(day=1)
    if period == "today":
        return today, today
    if period == "this_month":
        return month, (month + timedelta(days=31)).replace(day=1) - timedelta(days=1)
    if period in ("this_week", "last_week"):
        # FIRST_DAY_OF_WEEK: 0 is Sunday, as in Django.
        start = today - timedelta(days=(today.isoweekday() - settings.FIRST_DAY_OF_WEEK) % 7 + (7 if period == "last_week" else 0))
        return start, start + timedelta(days=6)
    if period in ("this_quarter", "last_quarter"):
        start = month.replace(month=(today.month - 1) // 3 * 3 + 1)
        if period == "last_quarter":
            end = start - timedelta(days=1)
            return end.replace(month=end.month - 2, day=1), end
        return start, (start + timedelta(days=92)).replace(day=1) - timedelta(days=1)
    if period in ("next_30_days", "next_90_days"):
        return today, today + timedelta(days=29 if period == "next_30_days" else 89)
    if period == "last_month":
        end = month - timedelta(days=1)
        return end.replace(day=1), end
    if period == "last_12_months":
        return today - timedelta(days=364), today
    if period in ("last_30_days", "last_90_days"):
        return today - timedelta(days=29 if period == "last_30_days" else 89), today
    year = today.year - (period == "last_year")
    return date(year, 1, 1), date(year, 12, 31)


def _value_text(condition: Condition) -> str:
    labels = dict(getattr(condition.target, "choices", ()) or ())

    def one(value: Any) -> str:
        if isinstance(value, bool):
            return "oui" if value else "non"
        if isinstance(value, date):
            return value.strftime("%d/%m/%Y")
        return labels.get(value, str(value))

    if condition.op == "period":
        return PERIODS[condition.value]
    if isinstance(condition.value, list):
        return (" et " if condition.op == "between" else ", ").join(one(value) for value in condition.value)
    return one(condition.value)


def condition_text(condition: Condition) -> str:
    if condition.op == "is_empty":
        return f"{condition.target.label} {'vide' if condition.value else 'renseigné'}"
    return f"{condition.target.label} {OPERATOR_LABELS[condition.op]} {_value_text(condition)}"


def describe(spec: Spec) -> list[str]:
    """What the server will really run, in French. Never written by the AI."""
    lines = [f"Données : {spec.source.title}"]
    if spec.columns:
        lines.append(f"{'Regroupé par' if spec.measures else 'Colonnes'} : {', '.join(c.label for c in spec.columns)}")
    if spec.measures:
        lines.append(f"Calculs : {', '.join(m.label for m in spec.measures)}")
    if spec.pivot:
        lines.append(f"Présentation : {spec.pivot.label} en colonnes, puis total et moyenne par {GRAINS[spec.pivot.grain]} affiché")
    for condition in [*spec.filters, *spec.having]:
        lines.append(f"Filtre : {condition_text(condition)}")
    labels = {item.key: item.label for item in [*spec.columns, *spec.measures]}
    if spec.sort:
        lines.append("Tri : " + ", ".join(f"{labels[key]} ({'décroissant' if desc else 'croissant'})" for key, desc in spec.sort))
    if spec.limit:
        lines.append(f"Limité aux {spec.limit} premières lignes")
    return lines


__all__ = ["Spec", "condition_text", "describe", "period_bounds", "validate_spec"]
