"""Strict validation, read-only dry-run counting, and safe value inspection."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, Optional

from django.db.models import Q
from graphene.utils.str_converters import to_camel_case, to_snake_case

from ....core.meta import get_model_graphql_meta
from ....generators.filters import (
    FilterSecurityError,
    get_nested_filter_applicator,
    validate_filter_complexity,
)
from ....generators.queries.ordering import normalize_ordering_specs
from ....generators.related_access import get_visible_queryset
from ....security.field_permissions import check_paths_readable, check_where_readable
from ...reporting.assistant.runner import _read_only
from .config import TableAiError
from .schema_context import (
    ModelAiContext,
    _unwrap_input_type,
    _where_field_map,
    is_forbidden_path,
    is_forbidden_segment,
)

MAX_LIST_VALUES = 250
MAX_TEXT_LEN = 200
MAX_ORDER_BY = 4
MAX_INSPECT_FIELDS = 4
MAX_INSPECT_LIMIT = 120
DEFAULT_INSPECT_LIMIT = 80
SAMPLE_FIELDS_LIMIT = 6
SAMPLE_VALUES_PER_FIELD = 15

_DISALLOWED_OPERATORS = frozenset({"regex", "iregex"})

_OPERATOR_LABELS = {
    "eq": "=",
    "neq": "≠",
    "gt": ">",
    "gte": "≥",
    "lt": "<",
    "lte": "≤",
    "contains": "contient",
    "icontains": "contient",
    "startsWith": "commence par",
    "istartsWith": "commence par",
    "endsWith": "finit par",
    "iendsWith": "finit par",
    "in": "dans",
    "notIn": "hors de",
    "between": "entre",
    "isNull": "est vide",
    "today": "aujourd'hui",
    "yesterday": "hier",
    "thisWeek": "cette semaine",
    "pastWeek": "semaine dernière",
    "thisMonth": "ce mois-ci",
    "pastMonth": "mois dernier",
    "thisYear": "cette année",
    "pastYear": "année dernière",
    "year": "année",
    "month": "mois",
    "day": "jour",
}


@dataclass(frozen=True)
class ValidatedTableSearch:
    where: dict[str, Any]
    order_by: list[str]
    presets: list[str]
    quick: Optional[str]
    match_count: int
    summary: str


def _clean_scalar(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, str):
        cleaned = value.replace("\x00", "").strip()
        if len(cleaned) > MAX_TEXT_LEN:
            raise TableAiError(f"Valeur de filtre trop longue (max {MAX_TEXT_LEN} caractères).")
        return cleaned
    if isinstance(value, list):
        if len(value) > MAX_LIST_VALUES:
            raise TableAiError(f"Trop de valeurs dans une liste (max {MAX_LIST_VALUES}).")
        return [_clean_scalar(v) for v in value]
    raise TableAiError("Type de valeur non pris en charge dans le filtre.")


def _normalize_where_recursive(
    raw: Any,
    where_input_type: Any,
    *,
    depth: int = 0,
    max_depth: int = 4,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return ``(camel_where_for_frontend, snake_where_for_applicator)``."""
    if raw is None:
        return {}, {}
    if not isinstance(raw, dict):
        raise TableAiError("Le filtre 'where' doit être un objet JSON.")
    if depth > max_depth:
        raise TableAiError("Filtre trop imbriqué.")

    field_map = _where_field_map(where_input_type)
    camel_out: dict[str, Any] = {}
    snake_out: dict[str, Any] = {}

    for raw_key, raw_val in raw.items():
        if not isinstance(raw_key, str) or not raw_key.strip():
            raise TableAiError("Clé de filtre vide.")
        key = raw_key.strip()
        if raw_val is None:
            continue

        if key in ("AND", "OR"):
            if not isinstance(raw_val, list):
                raise TableAiError(f"'{key}' doit contenir une liste de conditions.")
            c_items: list[dict[str, Any]] = []
            s_items: list[dict[str, Any]] = []
            for item in raw_val:
                c_child, s_child = _normalize_where_recursive(
                    item, where_input_type, depth=depth + 1, max_depth=max_depth
                )
                if c_child:
                    c_items.append(c_child)
                    s_items.append(s_child)
            if c_items:
                camel_out[key] = c_items
                snake_out[key] = s_items
            continue

        if key == "NOT":
            c_child, s_child = _normalize_where_recursive(
                raw_val, where_input_type, depth=depth + 1, max_depth=max_depth
            )
            if c_child:
                camel_out["NOT"] = c_child
                snake_out["NOT"] = s_child
            continue

        if is_forbidden_path(key):
            raise TableAiError(f"Le champ « {key} » ne peut pas être utilisé dans un filtre.")

        entry = field_map.get(key) or field_map.get(to_camel_case(key)) or field_map.get(to_snake_case(key))
        if entry is None:
            raise TableAiError(f"Champ de filtre inconnu : « {key} ».")

        camel_key, field_obj = entry
        snake_key = "in_" if camel_key == "in" else to_snake_case(camel_key)

        if camel_key == "quick":
            cleaned = _clean_scalar(raw_val)
            if isinstance(cleaned, str) and cleaned:
                camel_out["quick"] = cleaned
                snake_out["quick"] = cleaned
            continue

        if camel_key == "include":
            raise TableAiError("Le filtre 'include' n'est pas autorisé.")

        input_cls = _unwrap_input_type(field_obj)
        nested_meta = getattr(input_cls, "_meta", None)
        nested_fields = getattr(nested_meta, "fields", None)

        if nested_fields:
            # Distinguish nested WhereInput (has AND/OR/NOT) vs operator InputObjectType
            if "AND" in nested_fields or "OR" in nested_fields:
                c_nested, s_nested = _normalize_where_recursive(
                    raw_val, input_cls, depth=depth + 1, max_depth=max_depth
                )
                if c_nested:
                    camel_out[camel_key] = c_nested
                    snake_out[snake_key] = s_nested
            else:
                if not isinstance(raw_val, dict):
                    raise TableAiError(
                        f"Le filtre sur « {camel_key} » doit être un objet d'opérateurs (ex: {{\"eq\": ...}})."
                    )
                op_map = _where_field_map(input_cls)
                c_ops: dict[str, Any] = {}
                s_ops: dict[str, Any] = {}
                for raw_op, op_val in raw_val.items():
                    if not isinstance(raw_op, str) or op_val is None:
                        continue
                    op_entry = (
                        op_map.get(raw_op)
                        or op_map.get(to_camel_case(raw_op))
                        or op_map.get(to_snake_case(raw_op))
                        or (op_map.get("in_") if raw_op == "in" else None)
                    )
                    if op_entry is None:
                        raise TableAiError(f"Opérateur « {raw_op} » inconnu pour « {camel_key} ».")
                    camel_op, _ = op_entry
                    if camel_op in _DISALLOWED_OPERATORS:
                        raise TableAiError(f"L'opérateur « {camel_op} » n'est pas autorisé.")
                    snake_op = "in_" if camel_op == "in" else to_snake_case(camel_op)
                    cleaned_val = _clean_scalar(op_val)
                    if camel_op in ("in", "notIn") and not isinstance(cleaned_val, list):
                        cleaned_val = [cleaned_val]
                    if camel_op == "between" and (not isinstance(cleaned_val, list) or len(cleaned_val) != 2):
                        raise TableAiError(f"L'opérateur 'between' sur « {camel_key} » exige exactement 2 valeurs.")
                    c_ops[camel_op] = cleaned_val
                    s_ops[snake_op] = cleaned_val
                if c_ops:
                    camel_out[camel_key] = c_ops
                    snake_out[snake_key] = s_ops
        else:
            cleaned = _clean_scalar(raw_val)
            camel_out[camel_key] = cleaned
            snake_out[snake_key] = cleaned

    return camel_out, snake_out


def _normalize_fixed_where(fixed_where: Any, where_input_type: Any) -> dict[str, Any]:
    if not isinstance(fixed_where, dict) or not fixed_where:
        return {}
    try:
        _, snake = _normalize_where_recursive(fixed_where, where_input_type)
        return snake
    except TableAiError:
        return {}


def _validate_order_by(context: ModelAiContext, raw_order_by: Any) -> tuple[list[str], list[str]]:
    if not raw_order_by:
        return [], []
    if isinstance(raw_order_by, str):
        raw_order_by = [raw_order_by]
    if not isinstance(raw_order_by, list):
        raise TableAiError("'orderBy' doit être une liste de champs.")

    allowed_by_lower = {name.lower(): name for name in context.sortable_fields}
    allowed_by_snake = {to_snake_case(name).lower(): name for name in context.sortable_fields}

    camel_order: list[str] = []
    snake_order: list[str] = []
    for entry in raw_order_by[:MAX_ORDER_BY]:
        if not isinstance(entry, str) or not entry.strip():
            continue
        token = entry.strip()
        desc = token.startswith("-")
        raw_field = token[1:] if desc else token
        raw_field = raw_field.replace(".", "__")
        if is_forbidden_path(raw_field):
            raise TableAiError(f"Impossible de trier par « {raw_field} ».")
        canonical = (
            allowed_by_lower.get(raw_field.lower())
            or allowed_by_snake.get(to_snake_case(raw_field).lower())
        )
        if not canonical:
            raise TableAiError(f"Champ de tri inconnu ou non autorisé : « {raw_field} ».")
        prefix = "-" if desc else ""
        camel_token = f"{prefix}{canonical}"
        snake_token = f"{prefix}{to_snake_case(canonical)}"
        if camel_token not in camel_order:
            camel_order.append(camel_token)
            snake_order.append(snake_token)
    return camel_order, snake_order


def _validate_presets(context: ModelAiContext, raw_presets: Any) -> list[str]:
    if not raw_presets:
        return []
    if isinstance(raw_presets, str):
        raw_presets = [raw_presets]
    if not isinstance(raw_presets, list):
        raise TableAiError("'presets' doit être une liste.")
    valid = {name for name, _ in context.presets}
    out: list[str] = []
    for item in raw_presets:
        if not isinstance(item, str) or not item.strip():
            continue
        name = item.strip()
        if name not in valid:
            raise TableAiError(f"Préréglage inconnu : « {name} ».")
        if name not in out:
            out.append(name)
    return out


def _describe_where(context: ModelAiContext, where: dict[str, Any]) -> list[str]:
    labels: dict[str, str] = {f.graphql_name: f.label for f in context.fields}
    choice_labels: dict[str, dict[str, str]] = {
        f.graphql_name: dict(f.choices) for f in context.fields if f.choices
    }
    for rel in context.relations:
        labels[rel.filter_key] = rel.label
        if rel.none_key:
            labels[rel.none_key] = f"sans {rel.label.lower()}"
        if rel.count_key:
            labels[rel.count_key] = f"nb {rel.label.lower()}"
        for sub in rel.subfields:
            labels[f"{rel.filter_key}.{sub.graphql_name}"] = f"{rel.label} ({sub.label.lower()})"
            if sub.choices:
                choice_labels[f"{rel.filter_key}.{sub.graphql_name}"] = dict(sub.choices)

    parts: list[str] = []

    def walk(node: dict[str, Any], prefix: str = "") -> None:
        if len(parts) >= 8:
            return
        for key, val in node.items():
            if key in ("AND", "OR") and isinstance(val, list):
                for child in val:
                    if isinstance(child, dict):
                        walk(child, prefix)
                continue
            if key == "NOT" and isinstance(val, dict):
                walk(val, prefix)
                continue
            if key == "quick" and isinstance(val, str):
                parts.append(f"Recherche « {val} »")
                continue
            full_key = f"{prefix}.{key}" if prefix else key
            if isinstance(val, dict):
                has_op = any(k in _OPERATOR_LABELS for k in val.keys())
                if has_op:
                    field_label = labels.get(full_key, labels.get(key, key))
                    c_map = choice_labels.get(full_key, choice_labels.get(key, {}))
                    for op, op_val in val.items():
                        op_text = _OPERATOR_LABELS.get(op, op)
                        if op in ("today", "yesterday", "thisWeek", "pastWeek", "thisMonth", "pastMonth", "thisYear", "pastYear"):
                            if op_val:
                                parts.append(f"{field_label} : {op_text}")
                        elif op == "isNull":
                            parts.append(f"{field_label} : {'vide' if op_val else 'renseigné'}")
                        elif op in ("in", "notIn") and isinstance(op_val, list):
                            shown = [c_map.get(str(v), str(v)) for v in op_val[:3]]
                            extra = f" (+{len(op_val) - 3})" if len(op_val) > 3 else ""
                            parts.append(f"{field_label} {op_text} {', '.join(shown)}{extra}")
                        elif op == "between" and isinstance(op_val, list) and len(op_val) == 2:
                            parts.append(f"{field_label} entre {op_val[0]} et {op_val[1]}")
                        else:
                            pretty = c_map.get(str(op_val), str(op_val))
                            parts.append(f"{field_label} {op_text} « {pretty} »" if isinstance(op_val, str) else f"{field_label} {op_text} {pretty}")
                else:
                    walk(val, full_key)

    walk(where)
    return parts


def _build_summary(
    context: ModelAiContext,
    where: dict[str, Any],
    order_by: list[str],
    presets: list[str],
    quick: Optional[str],
) -> str:
    parts: list[str] = []
    if presets:
        parts.append("Préréglages : " + ", ".join(presets))
    if quick:
        parts.append(f"Recherche « {quick} »")
    parts.extend(_describe_where(context, where))
    if order_by:
        field_labels = {f.graphql_name: f.label for f in context.fields}
        sort_bits = []
        for token in order_by[:2]:
            desc = token.startswith("-")
            name = token[1:] if desc else token
            label = field_labels.get(name, name.replace("__", " · "))
            sort_bits.append(f"{label} ({'décroissant' if desc else 'croissant'})")
        parts.append("Tri : " + ", ".join(sort_bits))
    return " · ".join(parts) if parts else f"Tous les {context.verbose_name_plural.lower()}"


def _visible_qs(
    model_cls: Any,
    user: Any,
    *,
    request: Any = None,
    schema_name: str = "default",
):
    ctx = request if request is not None else SimpleNamespace(user=user, schema_name=schema_name)
    model_camel = to_camel_case(model_cls._meta.model_name)
    info = SimpleNamespace(
        context=ctx,
        field_name=f"{model_camel}Page",
        variable_values={},
        operation=None,
    )
    return get_visible_queryset(info, model_cls, schema_name=schema_name)


def validate_and_dry_run(
    context: ModelAiContext,
    raw_payload: dict[str, Any],
    user: Any,
    *,
    request: Any = None,
    fixed_where: Optional[dict[str, Any]] = None,
    schema_name: str = "default",
) -> ValidatedTableSearch:
    camel_where, snake_where = _normalize_where_recursive(
        raw_payload.get("where"), context.where_input_type
    )
    camel_order, snake_order = _validate_order_by(context, raw_payload.get("orderBy"))
    presets = _validate_presets(context, raw_payload.get("presets"))
    raw_quick = raw_payload.get("quick")
    quick: Optional[str] = None
    if isinstance(raw_quick, str) and raw_quick.strip():
        if not context.supports_quick:
            raise TableAiError("La recherche texte rapide n'est pas activée sur cette table.")
        quick = raw_quick.replace("\x00", "").strip()[:MAX_TEXT_LEN]

    if not camel_where and not camel_order and not presets and not quick:
        raise TableAiError("Aucun critère de recherche ou de tri n'a été produit.")

    # Security checks identical to GraphQL queries & /api/v1/export/
    try:
        if snake_where:
            validate_filter_complexity(snake_where)
            check_where_readable(user, context.model_cls, snake_where)
        if snake_order:
            check_paths_readable(
                user,
                context.model_cls,
                [token.lstrip("-") for token in snake_order],
            )
    except FilterSecurityError as exc:
        raise TableAiError(f"Filtre trop complexe ou non autorisé : {exc}") from exc
    except Exception as exc:
        raise TableAiError(f"Accès refusé sur un champ du filtre : {exc}") from exc

    # Dry-run execution inside read-only transaction to catch ORM errors & count matches
    applicator = get_nested_filter_applicator(schema_name)
    graphql_meta = get_model_graphql_meta(context.model_cls)
    qs = _visible_qs(context.model_cls, user, request=request, schema_name=schema_name)

    fixed_snake = _normalize_fixed_where(fixed_where, context.where_input_type)
    combined_where: dict[str, Any] = {}
    if fixed_snake and snake_where:
        combined_where = {"AND": [fixed_snake, snake_where]}
    elif fixed_snake:
        combined_where = dict(fixed_snake)
    elif snake_where:
        combined_where = dict(snake_where)
    if quick:
        combined_where = {**combined_where, "quick": quick}

    try:
        effective_where = combined_where
        if presets:
            effective_where = applicator.apply_presets(
                effective_where, presets, context.model_cls
            )
        if effective_where:
            ctx = request if request is not None else SimpleNamespace(user=user, schema_name=schema_name)
            qs = applicator.apply_where_filter(
                qs,
                effective_where,
                model=context.model_cls,
                user=user,
                info=SimpleNamespace(context=ctx),
            )
        if snake_order:
            ordering_cfg = getattr(graphql_meta, "ordering", None)
            normalized = normalize_ordering_specs(
                snake_order, ordering_cfg, schema_name=schema_name, model=context.model_cls
            )
            if normalized:
                qs = qs.order_by(*normalized)
        with _read_only(qs.db):
            match_count = qs.distinct().count()
    except TableAiError:
        raise
    except Exception as exc:
        raise TableAiError(f"Filtre invalide pour la base de données : {exc}") from exc

    summary = _build_summary(context, camel_where, camel_order, presets, quick)
    return ValidatedTableSearch(
        where=camel_where,
        order_by=camel_order,
        presets=presets,
        quick=quick,
        match_count=match_count,
        summary=summary,
    )


def inspect_model_values(
    context: ModelAiContext,
    raw_payload: dict[str, Any],
    user: Any,
    *,
    request: Any = None,
    fixed_where: Optional[dict[str, Any]] = None,
    schema_name: str = "default",
) -> dict[str, Any]:
    """Read-only distinct text value inspection strictly scoped to the caller's visible rows."""
    raw_fields = raw_payload.get("fields")
    if isinstance(raw_fields, str):
        raw_fields = [raw_fields]
    if not isinstance(raw_fields, list) or len(raw_fields) == 0:
        raise TableAiError(f"Choisissez entre 1 et {MAX_INSPECT_FIELDS} champs consultables.")
    raw_fields = raw_fields[:MAX_INSPECT_FIELDS]

    by_key: dict[str, Any] = {}
    for alias, target in context.inspectable_paths.items():
        by_key[alias] = target
        by_key[alias.lower()] = target
        by_key[target.orm_path] = target
        by_key[target.graphql_path] = target

    targets = []
    for raw_name in raw_fields:
        if not isinstance(raw_name, str) or not raw_name.strip():
            raise TableAiError("Nom de champ consultable invalide.")
        key = raw_name.strip()
        if is_forbidden_path(key):
            raise TableAiError(f"Le champ « {key} » ne peut pas être consulté.")
        target = by_key.get(key) or by_key.get(key.lower()) or by_key.get(key.replace("__", "."))
        if target is None:
            raise TableAiError(f"Le champ « {key} » n'est pas consultable.")
        if target not in targets:
            targets.append(target)

    search = raw_payload.get("search")
    search_text = search.replace("\x00", "").strip()[:MAX_TEXT_LEN] if isinstance(search, str) else ""
    raw_limit = raw_payload.get("limit")
    try:
        limit = int(raw_limit) if raw_limit is not None else DEFAULT_INSPECT_LIMIT
    except (TypeError, ValueError):
        limit = DEFAULT_INSPECT_LIMIT
    limit = max(1, min(limit, MAX_INSPECT_LIMIT))

    qs = _visible_qs(context.model_cls, user, request=request, schema_name=schema_name)
    fixed_snake = _normalize_fixed_where(fixed_where, context.where_input_type)
    if fixed_snake:
        applicator = get_nested_filter_applicator(schema_name)
        qs = applicator.apply_where_filter(qs, fixed_snake, context.model_cls)

    results: dict[str, list[str]] = {}
    truncated = False

    with _read_only(qs.db):
        for target in targets:
            path = target.orm_path
            sub_qs = qs.exclude(**{f"{path}__isnull": True}).exclude(**{path: ""})
            if search_text:
                sub_qs = sub_qs.filter(**{f"{path}__icontains": search_text})
            raw_vals = list(
                sub_qs.values_list(path, flat=True).distinct().order_by(path)[: limit + 1]
            )
            if len(raw_vals) > limit:
                truncated = True
                raw_vals = raw_vals[:limit]
            cleaned = [str(v).strip()[:120] for v in raw_vals if v is not None and str(v).strip()]
            results[target.alias] = cleaned

    return {"values": results, "truncated": truncated}


def sample_data_context(
    context: ModelAiContext,
    user: Any,
    *,
    request: Any = None,
    fixed_where: Optional[dict[str, Any]] = None,
    schema_name: str = "default",
) -> dict[str, list[str]]:
    """Small read-only categorical & entity-name sample to ground prompt enhancement in live data.

    Skips fields with static Django ``choices`` because those codes/labels are already in the schema.
    Prioritizes relation display fields (department, supplier, project, category, lines.description).
    """
    candidates = [
        t for t in context.inspectable_paths.values()
        if not t.has_choices
    ]
    candidates.sort(
        key=lambda t: (
            0 if (not t.is_to_many and t.is_categorical) else (1 if not t.is_to_many else 2),
            t.priority,
            t.alias,
        )
    )
    selected = candidates[:SAMPLE_FIELDS_LIMIT]
    if not selected:
        return {}

    qs = _visible_qs(context.model_cls, user, request=request, schema_name=schema_name)
    fixed_snake = _normalize_fixed_where(fixed_where, context.where_input_type)
    if fixed_snake:
        try:
            applicator = get_nested_filter_applicator(schema_name)
            qs = applicator.apply_where_filter(qs, fixed_snake, context.model_cls)
        except Exception:
            pass

    sample: dict[str, list[str]] = {}
    try:
        with _read_only(qs.db):
            for target in selected:
                path = target.orm_path
                vals = list(
                    qs.exclude(**{f"{path}__isnull": True})
                    .exclude(**{path: ""})
                    .values_list(path, flat=True)
                    .distinct()
                    .order_by(path)[:SAMPLE_VALUES_PER_FIELD]
                )
                cleaned = [str(v).strip()[:80] for v in vals if v is not None and str(v).strip()]
                if cleaned:
                    sample[f"{target.alias} ({target.label})"] = cleaned
    except Exception:
        return {}
    return sample


__all__ = [
    "ValidatedTableSearch",
    "inspect_model_values",
    "sample_data_context",
    "validate_and_dry_run",
]
