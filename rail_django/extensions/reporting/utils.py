"""
Utility functions for the BI reporting module.

This module contains helper functions for query expression building,
formula evaluation, filter normalization, and JSON serialization.
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Iterable, Optional, Sequence
from uuid import UUID

from django.db.models import ExpressionWrapper, F, FloatField, Q, Value
from django.db.models.functions import Cast, NullIf
from django.utils.encoding import force_str
from django.utils.functional import Promise

from .types import (
    FilterSpec,
    ReportingError,
    SAFE_BUILTINS,
    SAFE_EXPR_NODES,
    SAFE_QUERY_BUILTINS,
    SAFE_QUERY_EXPR_NODES,
    safe_pow,
)


def _safe_query_expression(formula: str, *, allowed_names: set[str]) -> Any:
    """
    Build a Django ORM expression from a simple arithmetic formula.

    Supported:
    - arithmetic operators: +, -, *, /, %, **
    - variables: any name in `allowed_names` (resolved as `F(name)`)
    - constants: numbers / booleans / nulls
    - function calls: COALESCE(...), GREATEST(...), LEAST(...), NULLIF(...)
    - ternary: `x if cond else y`
    """

    try:
        tree = ast.parse(formula, mode="eval")
    except Exception as exc:
        raise ReportingError(f"Expression invalide '{formula}': {exc}") from exc

    for node in ast.walk(tree):
        if not isinstance(node, SAFE_QUERY_EXPR_NODES):
            raise ReportingError(
                f"Expression non supportee dans '{formula}': {node.__class__.__name__}"
            )

    def build(node: ast.AST) -> Any:
        if isinstance(node, ast.Expression):
            return build(node.body)
        if isinstance(node, ast.Num):  # pragma: no cover (py<3.8)
            return Value(node.n)
        if isinstance(node, ast.Constant):
            return Value(node.value)
        if isinstance(node, ast.Name):
            if node.id in SAFE_QUERY_BUILTINS:
                return node.id  # Will be resolved as function in ast.Call
            if node.id not in allowed_names:
                raise ReportingError(
                    f"Variable non autorisee '{node.id}' dans '{formula}'."
                )
            return F(node.id)
        if isinstance(node, ast.UnaryOp):
            if isinstance(node.op, ast.USub):
                return -build(node.operand)
            if isinstance(node.op, ast.UAdd):
                return +build(node.operand)
        if isinstance(node, ast.Call):
            func_name = getattr(node.func, "id", None)
            if func_name not in SAFE_QUERY_BUILTINS:
                raise ReportingError(
                    f"Fonction non autorisee '{func_name}' dans '{formula}'."
                )
            args = [build(arg) for arg in node.args]
            return SAFE_QUERY_BUILTINS[func_name](*args)
        if isinstance(node, ast.IfExp):
            from django.db.models import Case, When, BooleanField
            from django.db.models.lookups import Exact

            test = build(node.test)
            # Ensure it is a valid condition by wrapping it in Exact(..., True)
            # if it's just an F() object or a value.
            if not getattr(test, "conditional", False):
                test = Exact(test, True)

            body = build(node.body)
            orelse = build(node.orelse)
            return Case(When(condition=test, then=body), default=orelse)
        if isinstance(node, ast.BinOp):
            left = build(node.left)
            right = build(node.right)
            if isinstance(node.op, ast.Add):
                return left + right
            if isinstance(node.op, ast.Sub):
                return left - right
            if isinstance(node.op, ast.Mult):
                return left * right
            if isinstance(node.op, ast.Mod):
                return left % right
            if isinstance(node.op, ast.Pow):
                return left**right
            if isinstance(node.op, ast.Div):
                # Databases truncate 1 / 2 to 0 and may fail on a division by zero.
                return ExpressionWrapper(
                    Cast(left, FloatField()) / NullIf(right, Value(0)),
                    output_field=FloatField(),
                )
        raise ReportingError(
            f"Expression non supportee dans '{formula}': {node.__class__.__name__}"
        )

    return build(tree)


def _safe_formula_eval(formula: str, context: dict[str, Any]) -> Any:
    """
    Evaluate simple arithmetic/boolean/functional expressions without builtins.

    Supports function calls from SAFE_BUILTINS (IF, COALESCE, ROUND, etc.)
    and ternary expressions (x if cond else y).
    """

    try:
        tree = ast.parse(formula, mode="eval")
    except Exception as exc:
        raise ReportingError(f"Expression invalide '{formula}': {exc}") from exc

    for node in ast.walk(tree):
        if not isinstance(node, SAFE_EXPR_NODES):
            raise ReportingError(
                f"Expression non supportee dans '{formula}': {node.__class__.__name__}"
            )
        if isinstance(node, ast.Name) and node.id not in context and node.id not in SAFE_BUILTINS:
            context[node.id] = 0

    def evaluate(node: ast.AST) -> Any:
        if isinstance(node, ast.Expression):
            return evaluate(node.body)

        if isinstance(node, ast.Num):  # pragma: no cover (py<3.8)
            return node.n
        if isinstance(node, ast.Constant):
            return node.value

        if isinstance(node, ast.Name):
            if node.id in SAFE_BUILTINS:
                return SAFE_BUILTINS[node.id]
            return context[node.id]

        if isinstance(node, ast.UnaryOp):
            if isinstance(node.op, ast.USub):
                return -evaluate(node.operand)
            if isinstance(node.op, ast.Not):
                return not evaluate(node.operand)
            if isinstance(node.op, ast.UAdd):
                return +evaluate(node.operand)

        if isinstance(node, ast.Call):
            func = evaluate(node.func)
            if not callable(func):
                raise ReportingError(
                    f"'{getattr(node.func, 'id', '?')}' n'est pas une fonction dans '{formula}'."
                )
            args = [evaluate(arg) for arg in node.args]
            kwargs = {kw.arg: evaluate(kw.value) for kw in node.keywords if kw.arg}
            try:
                return func(*args, **kwargs)
            except Exception as exc:
                raise ReportingError(
                    f"Erreur d'execution de '{getattr(node.func, 'id', '?')}' dans '{formula}': {exc}"
                ) from exc

        if isinstance(node, ast.IfExp):
            test = evaluate(node.test)
            return evaluate(node.body) if test else evaluate(node.orelse)

        if isinstance(node, ast.BinOp):
            left = evaluate(node.left)
            right = evaluate(node.right)
            if isinstance(node.op, ast.Add):
                return left + right
            if isinstance(node.op, ast.Sub):
                return left - right
            if isinstance(node.op, ast.Mult):
                if isinstance(left, str) or isinstance(right, str):
                    raise ReportingError(f"Multiplication de texte dans '{formula}'.")
                return left * right
            if isinstance(node.op, ast.Div):
                return left / right
            if isinstance(node.op, ast.Mod):
                return left % right
            if isinstance(node.op, ast.Pow):
                return safe_pow(left, right)

        if isinstance(node, ast.Compare):
            left = evaluate(node.left)
            comparisons: list[bool] = []
            for op, comparator in zip(node.ops, node.comparators):
                right = evaluate(comparator)
                if isinstance(op, ast.Eq):
                    comparisons.append(left == right)
                elif isinstance(op, ast.NotEq):
                    comparisons.append(left != right)
                elif isinstance(op, ast.Lt):
                    comparisons.append(left < right)
                elif isinstance(op, ast.LtE):
                    comparisons.append(left <= right)
                elif isinstance(op, ast.Gt):
                    comparisons.append(left > right)
                elif isinstance(op, ast.GtE):
                    comparisons.append(left >= right)
                else:  # pragma: no cover - guarded by SAFE_EXPR_NODES
                    raise ReportingError(
                        f"Expression non supportee dans '{formula}': {op.__class__.__name__}"
                    )
                left = right
            return all(comparisons)

        if isinstance(node, ast.BoolOp):
            values = [evaluate(v) for v in node.values]
            if not values:
                return False
            if isinstance(node.op, ast.And):
                result = values[0]
                for value in values[1:]:
                    if not result:
                        return result
                    result = value
                return result
            if isinstance(node.op, ast.Or):
                result = values[0]
                for value in values[1:]:
                    if result:
                        return result
                    result = value
                return result

        raise ReportingError(
            f"Expression non supportee dans '{formula}': {node.__class__.__name__}"
        )

    try:
        return evaluate(tree)
    except (ArithmeticError, TypeError, ValueError) as exc:
        # One row without a divisor must not break the whole report.
        raise ReportingError(f"Calcul impossible dans '{formula}': {exc}") from exc


def _to_filter_list(
    raw_filters: Optional[Iterable[dict[str, Any]]],
) -> list[FilterSpec]:
    if not raw_filters:
        return []

    normalized: list[FilterSpec] = []
    for item in raw_filters:
        if not isinstance(item, dict):
            continue
        field_name = item.get("field")
        lookup = item.get("lookup") or "exact"
        value = item.get("value")
        connector = item.get("connector") or "and"
        negate = bool(item.get("negate") or item.get("not"))
        if not field_name:
            continue
        normalized.append(
            FilterSpec(
                field=str(field_name),
                lookup=str(lookup),
                value=value,
                connector=str(connector).lower(),
                negate=negate,
            )
        )
    return normalized


def _to_ordering(ordering: Optional[Iterable[str]]) -> list[str]:
    if ordering is None:
        return []
    if isinstance(ordering, str):
        ordering = [ordering]
    return [str(value) for value in ordering if value]


def _coerce_int(value: Any, *, default: int) -> int:
    """
    Coerce a GraphQL input value to an integer.

    The reporting extension is consumed through the auto-generated GraphQL
    schema, where action form inputs can reach the backend as strings even when
    declared as numbers. This helper makes BI preview/render endpoints tolerant
    to that behavior.
    """

    if value is None:
        return default

    if isinstance(value, bool):
        return default

    if isinstance(value, int):
        return value

    if isinstance(value, float):
        return int(value)

    if isinstance(value, str):
        cleaned = value.strip()
        if cleaned == "":
            return default
        try:
            return int(cleaned)
        except ValueError:
            try:
                return int(float(cleaned))
            except ValueError as exc:
                raise ReportingError(
                    f"Limite invalide '{value}'. Valeur attendue: entier."
                ) from exc

    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ReportingError(
            f"Limite invalide '{value}'. Valeur attendue: entier."
        ) from exc


def _stable_json_dumps(value: Any) -> str:
    """
    Serialize a Python object to JSON in a stable way.

    Used to build deterministic cache keys for BI queries.
    """

    return json.dumps(
        value,
        sort_keys=True,
        ensure_ascii=False,
        default=str,
        separators=(",", ":"),
    )


def _hash_query_payload(payload: Any) -> str:
    """Return a short stable hash for a query spec/payload."""

    digest = hashlib.sha256(_stable_json_dumps(payload).encode("utf-8")).hexdigest()
    return digest[:24]


_IDENTIFIER_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _safe_identifier(value: Any, *, fallback: str) -> str:
    """
    Normalize user-provided names (JSON) into a Python/Django-friendly identifier.

    `annotate(**{name: ...})` and `values(**{name: ...})` require keyword-safe keys.
    """

    raw = str(value or "").strip()
    candidate = raw.replace("__", "_")
    candidate = re.sub(r"[^A-Za-z0-9_]", "_", candidate)
    candidate = re.sub(r"_+", "_", candidate).strip("_")
    if not candidate:
        candidate = fallback
    if candidate[0].isdigit():
        candidate = f"{fallback}_{candidate}"
    if not _IDENTIFIER_PATTERN.match(candidate):
        candidate = fallback
    return candidate


def _combine_q(conditions: Sequence[Q], *, op: str) -> Optional[Q]:
    if not conditions:
        return None
    op = (op or "and").lower()
    combined = conditions[0]
    for condition in conditions[1:]:
        combined = (combined | condition) if op == "or" else (combined & condition)
    return combined


def _json_sanitize(value: Any) -> Any:
    """
    Convert values to JSON-serializable primitives.

    The reporting engine returns dict payloads as GraphQL Generic scalars.
    Graphene-Django serializes the full response with `json.dumps(...)` (no
    DjangoJSONEncoder), so we must ensure all nested values are compatible with
    the standard library encoder (including lazy translations).
    """

    if value is None or isinstance(value, (str, int, float, bool)):
        return value

    if isinstance(value, Promise):
        return force_str(value)

    if isinstance(value, (datetime, date)):
        return value.isoformat()

    if isinstance(value, Decimal):
        try:
            return float(value)
        except Exception:
            return str(value)

    if isinstance(value, UUID):
        return str(value)

    if isinstance(value, dict):
        return {
            str(_json_sanitize(key)): _json_sanitize(item)
            for key, item in value.items()
        }

    if isinstance(value, (list, tuple, set)):
        return [_json_sanitize(item) for item in value]

    return force_str(value)


__all__ = [
    "_safe_query_expression",
    "_safe_formula_eval",
    "_to_filter_list",
    "_to_ordering",
    "_coerce_int",
    "_stable_json_dumps",
    "_hash_query_payload",
    "_safe_identifier",
    "_combine_q",
    "_json_sanitize",
]
