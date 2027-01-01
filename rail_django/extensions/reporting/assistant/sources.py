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
FORBIDDEN_FIELD_NAMES = frozenset({
    "rib",
    "iban",
    "password",
    "api_key",
    "smtp_password",
    "host_password",
    "fcm_token",
})
_NON_TABULAR_FIELD_TYPES = (models.FileField, models.BinaryField, models.JSONField)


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
    # Optional: who may read this column, when fewer people than its source.
    access: Optional[Callable[[Any], bool]] = None
    # Opt-in: allows authorized/local AI to inspect DISTINCT text labels (never amounts/secrets).
    inspectable: bool = False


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
    ignored_fields: tuple[str, ...] = ()
    by_name: dict[str, SourceField] = field(default_factory=dict, compare=False)

    @classmethod
    def from_model(
        cls,
        *,
        code: str,
        title: str,
        model: type[models.Model],
        scopes: tuple[str, ...],
        access: Callable[[Any], bool],
        fields: tuple[Any, ...],
        description: str = "",
        annotate: Optional[Callable[[models.QuerySet, Any], models.QuerySet]] = None,
        always_group_by: tuple[str, ...] = (),
        examples: tuple[tuple[str, dict], ...] = (),
        ignored_fields: tuple[str, ...] = (),
        field_labels: Optional[dict[str, str]] = None,
        field_help: Optional[dict[str, str]] = None,
        inspectable_fields: tuple[str, ...] = (),
    ) -> "ReportSource":
        """Build a source from explicit field names/paths, inheriting model metadata."""
        labels = field_labels or {}
        helps = field_help or {}
        inspectable_set = set(inspectable_fields)
        resolved_fields: list[SourceField] = []
        for entry in fields:
            if isinstance(entry, SourceField):
                resolved_fields.append(
                    SourceField(
                        name=entry.name,
                        label=entry.label or labels.get(entry.name, ""),
                        path=entry.path,
                        kind=entry.kind,
                        help=entry.help or helps.get(entry.name, ""),
                        choices=entry.choices,
                        is_model_path=entry.is_model_path,
                        access=entry.access,
                        inspectable=entry.inspectable or entry.name in inspectable_set,
                    )
                )
                continue
            if isinstance(entry, str):
                name, path = entry, entry
            elif isinstance(entry, tuple) and len(entry) == 2 and all(isinstance(part, str) for part in entry):
                name, path = entry
            else:
                raise ImproperlyConfigured(f"{code}: invalid field entry {entry!r} in from_model().")
            column = _model_field(model, path)
            if column is None:
                raise ImproperlyConfigured(f"{code}: '{path}' is not a model field; use SourceField with kind for computed columns.")
            label = labels.get(name) or _default_label(column)
            help_text = helps.get(name) or str(getattr(column, "help_text", "") or "").strip()
            resolved_fields.append(
                SourceField(name=name, label=label, path=path, help=help_text, inspectable=name in inspectable_set)
            )
        declared_names = {item.name for item in resolved_fields}
        unknown_inspectable = inspectable_set - declared_names
        if unknown_inspectable:
            raise ImproperlyConfigured(f"{code}: unknown field(s) in `inspectable_fields`: {sorted(unknown_inspectable)}.")
        return cls(
            code=code,
            title=title,
            model=model,
            scopes=scopes,
            access=access,
            fields=tuple(resolved_fields),
            description=description,
            annotate=annotate,
            always_group_by=always_group_by,
            examples=examples,
            ignored_fields=tuple(ignored_fields),
        )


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


def _default_label(column: models.Field) -> str:
    text = str(getattr(column, "verbose_name", "") or column.name).strip()
    if not text:
        return column.name
    return text[0].upper() + text[1:] if text[0].islower() else text


def _is_forbidden_path(name: str, path: str) -> bool:
    if name.lower() in FORBIDDEN_FIELD_NAMES:
        return True
    return any(segment.lower() in FORBIDDEN_FIELD_NAMES for segment in path.split("__"))


def _resolve(source: ReportSource, item: SourceField) -> SourceField:
    if not NAME.fullmatch(item.name):
        raise ImproperlyConfigured(f"{source.code}: invalid column name '{item.name}'.")
    path = item.path or item.name
    if _is_forbidden_path(item.name, path):
        raise ImproperlyConfigured(f"{source.code}: forbidden field '{path}'.")
    column = _model_field(source.model, path)
    if column is None and not (source.annotate and item.kind):
        raise ImproperlyConfigured(f"{source.code}: '{path}' is not a column; a computed one needs `annotate` and a kind.")
    kind = item.kind or _kind_of(column)
    choices = item.choices or (tuple(column.flatchoices) if column is not None and kind == "choice" else ())
    if kind not in KINDS or (kind == "choice" and not choices):
        raise ImproperlyConfigured(f"{source.code}: invalid kind for '{item.name}'.")
    if item.inspectable and kind != "text":
        raise ImproperlyConfigured(f"{source.code}: only text fields may be inspectable ('{item.name}' is {kind}).")
    return SourceField(
        name=item.name, label=item.label, path=path, kind=kind, help=item.help,
        choices=tuple((value, str(text)) for value, text in choices), is_model_path=column is not None,
        access=item.access, inspectable=bool(item.inspectable),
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
    concrete_names = {f.name for f in source.model._meta.concrete_fields}
    unknown_ignored = set(source.ignored_fields) - concrete_names
    if unknown_ignored:
        raise ImproperlyConfigured(
            f"Report source '{source.code}': unknown field(s) in `ignored_fields`: {sorted(unknown_ignored)}."
        )
    by_name = {item.name: _resolve(source, item) for item in source.fields}
    if len(by_name) != len(source.fields) or not by_name:
        raise ImproperlyConfigured(f"Report source '{source.code}': no column, or a name used twice.")
    if not set(source.always_group_by) <= set(by_name):
        raise ImproperlyConfigured(f"Report source '{source.code}': unknown column in `always_group_by`.")
    resolved = ReportSource(
        **{
            name: getattr(source, name)
            for name in ("code", "title", "model", "scopes", "access", "description", "annotate", "always_group_by", "examples", "ignored_fields")
        },
        fields=tuple(by_name.values()), by_name=by_name,
    )
    _sources[source.code] = resolved
    return resolved


def _is_auto_ignored(column: models.Field) -> bool:
    return (
        column.primary_key
        or bool(getattr(column, "parent_link", False))
        or bool(getattr(column, "auto_now", False))
        or bool(getattr(column, "auto_now_add", False))
        or isinstance(column, _NON_TABULAR_FIELD_TYPES)
        or column.name.lower() in FORBIDDEN_FIELD_NAMES
    )


def unlisted_model_fields(source: ReportSource) -> set[str]:
    """Concrete non-technical model fields neither declared in `fields` nor listed in `ignored_fields`."""
    covered = set(source.ignored_fields) | {
        item.path.split("__")[0] for item in source.fields if item.is_model_path
    }
    return {
        column.name
        for column in source.model._meta.concrete_fields
        if not _is_auto_ignored(column) and column.name not in covered
    }


def readable_fields(source: ReportSource, user: Any) -> dict[str, SourceField]:
    """Declared columns minus those the project's field permissions hide from this user."""
    from rail_django.security.field_permissions.utils import is_path_readable

    return {
        name: item for name, item in source.by_name.items()
        if (item.access is None or item.access(user) is True) and (not item.is_model_path or is_path_readable(user, source.model, item.path))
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


__all__ = [
    "FORBIDDEN_FIELD_NAMES",
    "ReportSource",
    "SourceField",
    "allowed_sources",
    "readable_fields",
    "register_source",
    "unlisted_model_fields",
]
