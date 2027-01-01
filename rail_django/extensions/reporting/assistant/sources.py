"""
Closed catalogue of what the report assistant may read.

Each project declares its sources in ``<app>/report_sources.py``; they are loaded at
startup. Nothing outside a declared field can be selected, filtered or sorted.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from django.core.exceptions import FieldDoesNotExist, ImproperlyConfigured
from django.db import models

NAME = re.compile(r"^(?!.*__)[a-z][a-z0-9_]{0,59}$")
KINDS = {"text", "number", "money", "date", "datetime", "boolean", "choice"}
NUMERIC = {"number", "money"}
DATES = {"date", "datetime"}


@dataclass(frozen=True)
class SourceField:
    """One readable column. ``path`` is only ever written by a developer."""

    name: str
    label: str
    path: str = ""
    kind: str = ""
    help: str = ""
    choices: tuple[tuple[Any, str], ...] = ()
    # Set by ``ReportSource``: False when ``path`` is an annotation of ``annotate``.
    is_model_path: bool = True


@dataclass(frozen=True)
class ReportSource:
    """
    One table users may question.

    Attributes:
        access: Required. Tells whether this user may use the source at all.
        annotate: Adds computed columns: ``(queryset, user) -> queryset``. It receives
            rows already limited to the user and must not join a to-many relation.
        always_group_by: Columns added to every report, e.g. a currency, so that
            amounts that cannot be added together never are.
        examples: Typical requests of the users with the right form: ``(request, form)``.
            The AI learns from them; one that uses a hidden column is left out.
    """

    code: str
    title: str
    model: type[models.Model]
    scopes: tuple[str, ...]
    access: Callable[[Any], bool]
    fields: tuple[SourceField, ...]
    description: str = ""
    annotate: Optional[Callable[[models.QuerySet, Any], models.QuerySet]] = None
    always_group_by: tuple[str, ...] = ()
    examples: tuple[tuple[str, dict], ...] = ()
    by_name: dict[str, SourceField] = field(default_factory=dict, compare=False)


_sources: dict[str, ReportSource] = {}


def _model_field(model: type[models.Model], path: str) -> Optional[models.Field]:
    """Follow a declared path; None when it is an annotation."""
    parts = path.split("__")
    current, found = model, None
    for index, part in enumerate(parts):
        try:
            found = current._meta.get_field(part)
        except FieldDoesNotExist:
            if index == 0 and len(parts) == 1:
                return None
            raise ImproperlyConfigured(f"{model.__name__}: unknown path '{path}'.")
        if found.many_to_many or found.one_to_many:
            # It would repeat the record, multiply its amounts and skip the other
            # table's own row limits.
            raise ImproperlyConfigured(f"{model.__name__}: '{path}' crosses a to-many relation.")
        if index < len(parts) - 1:
            if found.related_model is None:
                raise ImproperlyConfigured(f"{model.__name__}: unknown path '{path}'.")
            current = found.related_model
    if found.is_relation:
        raise ImproperlyConfigured(f"{model.__name__}: '{path}' is a relation, name one of its columns.")
    return found


def _kind_of(column: models.Field) -> str:
    if column.choices:
        return "choice"
    if isinstance(column, models.BooleanField):
        return "boolean"
    if isinstance(column, models.DateTimeField):
        return "datetime"
    if isinstance(column, models.DateField):
        return "date"
    if isinstance(column, models.DecimalField):
        return "money"
    if isinstance(column, (models.IntegerField, models.FloatField)):
        return "number"
    if isinstance(column, (models.CharField, models.TextField)):
        return "text"
    raise ImproperlyConfigured(f"Type of '{column.name}' is not supported in a report.")


def _resolve(source: ReportSource, item: SourceField) -> SourceField:
    if not NAME.fullmatch(item.name):
        raise ImproperlyConfigured(f"{source.code}: invalid column name '{item.name}'.")
    path = item.path or item.name
    column = _model_field(source.model, path)
    if column is None and not (source.annotate and item.kind):
        raise ImproperlyConfigured(f"{source.code}: '{path}' is not a column; a computed one needs `annotate` and a kind.")
    kind = item.kind or _kind_of(column)
    choices = item.choices or (tuple(column.flatchoices) if column is not None and kind == "choice" else ())
    if kind not in KINDS or (kind == "choice" and not choices):
        raise ImproperlyConfigured(f"{source.code}: invalid kind for '{item.name}'.")
    return SourceField(
        name=item.name, label=item.label, path=path, kind=kind, help=item.help,
        choices=tuple((value, str(text)) for value, text in choices), is_model_path=column is not None,
    )


def register_source(source: ReportSource) -> ReportSource:
    """Check a source and add it to the catalogue. Any doubt stops the startup."""
    if not NAME.fullmatch(source.code) or not source.scopes:
        raise ImproperlyConfigured(f"Report source '{source.code}': invalid code or no scope.")
    if not callable(source.access):
        raise ImproperlyConfigured(f"Report source '{source.code}' needs an `access` rule.")
    if not callable(getattr(source.model, "filter_reporting_queryset", None)):
        raise ImproperlyConfigured(
            f"Report source '{source.code}': {source.model.__name__} needs `filter_reporting_queryset(queryset, user)`."
        )
    by_name = {item.name: _resolve(source, item) for item in source.fields}
    if len(by_name) != len(source.fields) or not by_name:
        raise ImproperlyConfigured(f"Report source '{source.code}': no column, or a name used twice.")
    if not set(source.always_group_by) <= set(by_name):
        raise ImproperlyConfigured(f"Report source '{source.code}': unknown column in `always_group_by`.")
    resolved = ReportSource(
        **{name: getattr(source, name) for name in ("code", "title", "model", "scopes", "access", "description", "annotate", "always_group_by", "examples")},
        fields=tuple(by_name.values()), by_name=by_name,
    )
    _sources[source.code] = resolved
    return resolved


def readable_fields(source: ReportSource, user: Any) -> dict[str, SourceField]:
    """Declared columns minus those the project's field permissions hide from this user."""
    from rail_django.security.field_permissions.utils import is_path_readable

    return {
        name: item for name, item in source.by_name.items()
        if not item.is_model_path or is_path_readable(user, source.model, item.path)
    }


def allowed_sources(user: Any, scope: str) -> dict[str, ReportSource]:
    """Sources of this scope the user may question right now."""
    if not user or not getattr(user, "is_authenticated", False) or not user.is_active:
        return {}
    return {
        code: source for code, source in _sources.items()
        if scope in source.scopes and source.access(user) is True
        # Without its compulsory columns, amounts would be mixed: no source at all.
        and set(source.always_group_by) <= set(readable_fields(source, user))
    }


__all__ = ["ReportSource", "SourceField", "allowed_sources", "readable_fields", "register_source"]
