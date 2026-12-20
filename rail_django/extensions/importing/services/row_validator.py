"""Row-level validation and issue generation for import batches."""

from __future__ import annotations

import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Count, Q
from django.utils import timezone

from ....generators.related_access import get_visible_queryset
from ..constants import ImportIssueCode
from ..models import (
    ImportBatch,
    ImportIssue,
    ImportIssueSeverity,
    ImportIssueStage,
    ImportRow,
    ImportRowAction,
    ImportRowStatus,
)
from ..types import ImportTemplateDescriptor

FK_WITH_LABEL_PATTERN = re.compile(r"^\s*(?P<identifier>[^|]+?)\s*\|\s*.+$")


_LOOKUP_GROUP = 200
_TRUE_VALUES = {"1", "true", "yes", "y", "on", "oui", "vrai", "o"}
_FALSE_VALUES = {"0", "false", "no", "n", "off", "non", "faux"}


def _to_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    normalized = str(value).strip().lower()
    if normalized in _TRUE_VALUES:
        return True
    if normalized in _FALSE_VALUES:
        return False
    raise ValueError(f"'{value}' is not a yes/no value.")


def _is_fk_field(field: Any) -> bool:
    return bool(
        getattr(field, "is_relation", False)
        and getattr(field, "many_to_one", False)
        and not getattr(field, "many_to_many", False)
    )


def _coerce_value(value: Any, field) -> Any:
    internal_type = field.get_internal_type()
    if value in ("", None):
        if getattr(field, "null", False):
            return None
        if field.has_default():
            return field.get_default()
        if internal_type in {
            "CharField",
            "TextField",
            "SlugField",
            "EmailField",
            "URLField",
            "FilePathField",
        }:
            return ""
        return None
    try:
        if internal_type in {"IntegerField", "AutoField", "BigIntegerField", "PositiveIntegerField"}:
            if isinstance(value, float) and not value.is_integer():
                raise ValueError("A whole number is required.")
            return int(value)
        if internal_type in {"FloatField"}:
            return float(value)
        if internal_type in {"DecimalField"}:
            return str(Decimal(str(value)))
        if internal_type in {"BooleanField", "NullBooleanField"}:
            return _to_bool(value)
        if internal_type in {"ForeignKey", "OneToOneField"}:
            target_field = getattr(field, "target_field", None)
            if target_field is None:
                return value
            normalized_fk_value = value
            if isinstance(value, str):
                match = FK_WITH_LABEL_PATTERN.match(value)
                if match:
                    normalized_fk_value = match.group("identifier").strip()
            return _coerce_value(normalized_fk_value, target_field)
        if internal_type == "DateField" and isinstance(value, str):
            return date.fromisoformat(value).isoformat()
        if internal_type == "DateTimeField" and isinstance(value, str):
            return datetime.fromisoformat(value).isoformat()
    except (ValueError, TypeError, InvalidOperation):
        raise
    return value


def _row_error(
    *,
    batch: ImportBatch,
    row: ImportRow,
    row_number: int,
    code: str,
    message: str,
    field_path: str | None = None,
    stage: str = ImportIssueStage.PARSE,
) -> ImportIssue:
    return ImportIssue(
        batch=batch,
        row=row,
        row_number=row_number,
        field_path=field_path,
        code=code,
        severity=ImportIssueSeverity.ERROR,
        message=message,
        stage=stage,
    )


def _importable_names(descriptor: ImportTemplateDescriptor) -> set[str]:
    return {
        column["name"]
        for column in descriptor["required_columns"] + descriptor["optional_columns"]
    }


def _field_problem(
    field: Any, value: Any, checked: dict[tuple[str, Any], str | None]
) -> str | None:
    """Run the model field's own checks: choices, length, format, existing relation."""
    if value in ("", None) or field.primary_key:
        return None
    key = (field.name, value)
    if key not in checked:
        try:
            field.clean(value, None)
            checked[key] = None
        except ValidationError as exc:
            checked[key] = " ".join(exc.messages)
    return checked[key]


def _validate_row_values(
    *,
    batch: ImportBatch,
    row_number: int,
    edited_values: dict[str, Any],
    descriptor: ImportTemplateDescriptor,
    model,
    stage: str,
    checked: dict[tuple[str, Any], str | None] | None = None,
) -> tuple[dict[str, Any], list[ImportIssue]]:
    """``checked`` remembers field checks, so repeated values are validated once."""
    checked = {} if checked is None else checked
    importable = _importable_names(descriptor)
    required_fields = {column["name"] for column in descriptor["required_columns"]}
    field_map = {field.name: field for field in model._meta.fields}
    pk_name = model._meta.pk.name
    normalized_values: dict[str, Any] = {}
    issues: list[ImportIssue] = []

    temp_row = ImportRow(batch=batch, row_number=row_number, edited_values=edited_values, action=ImportRowAction.CREATE)

    for required in required_fields:
        value = edited_values.get(required)
        field = field_map.get(required)
        if value in ("", None) and field is not None and _is_fk_field(field):
            value = edited_values.get(f"{required}_id")
        if value in ("", None):
            issues.append(
                _row_error(
                    batch=batch,
                    row=temp_row,
                    row_number=row_number,
                    code=ImportIssueCode.MISSING_REQUIRED_COLUMN,
                    field_path=required,
                    message=f"Field '{required}' is required.",
                    stage=stage,
                )
            )

    for key, raw_value in edited_values.items():
        normalized_key = key
        field = field_map.get(key)
        if field is None and key.endswith("_id"):
            fk_name = key[:-3]
            fk_field = field_map.get(fk_name)
            if fk_field is not None and _is_fk_field(fk_field):
                field = fk_field
                normalized_key = fk_name
        if field is None:
            normalized_values[normalized_key] = raw_value
            continue
        if field.name == pk_name and raw_value in ("", None):
            normalized_values[normalized_key] = None
            continue
        if (
            raw_value not in ("", None)
            and field.editable
            and field.name != pk_name
            and field.name not in importable
        ):
            issues.append(
                _row_error(
                    batch=batch,
                    row=temp_row,
                    row_number=row_number,
                    code=ImportIssueCode.PERMISSION_DENIED,
                    field_path=normalized_key,
                    message=f"You cannot import the column '{normalized_key}'.",
                    stage=stage,
                )
            )
            continue
        try:
            coerced_value = _coerce_value(raw_value, field)
            if coerced_value is None and not getattr(field, "null", False):
                raise ValueError(f"Field '{normalized_key}' cannot be empty.")
            problem = _field_problem(field, coerced_value, checked)
            if problem:
                raise ValueError(problem)
            normalized_values[normalized_key] = coerced_value
        except (ValueError, TypeError, InvalidOperation) as exc:
            issues.append(
                _row_error(
                    batch=batch,
                    row=temp_row,
                    row_number=row_number,
                    code=ImportIssueCode.INVALID_FIELD_VALUE,
                    field_path=normalized_key,
                    message=f"Invalid value for '{normalized_key}': {exc}",
                    stage=stage,
                )
            )

    return normalized_values, issues


def find_targets(
    model,
    matching_key_fields: list[str],
    payloads: list[dict[str, Any]],
    *,
    info: Any = None,
    schema_name: str = "default",
) -> list[tuple[str | None, str, str | None]]:
    """
    Return ``(matching_key, action, target_record_id)`` for each payload.

    Existing records are looked up in groups instead of one query per row.
    """
    fields = []
    for name in matching_key_fields:
        field = model._meta.get_field(name)
        fields.append(getattr(field, "target_field", field))

    def typed(values) -> tuple[Any, ...] | None:
        try:
            return tuple(field.to_python(v) for field, v in zip(fields, values))
        except ValidationError:
            return None  # Already reported as an invalid value.

    keys = []
    for payload in payloads:
        values = [payload.get(name) for name in matching_key_fields]
        complete = all(value not in ("", None) for value in values)
        keys.append((values, typed(values)) if complete else (None, None))

    wanted = list({key for _values, key in keys if key is not None})
    existing: dict[tuple[Any, ...], str] = {}
    base_qs = (
        get_visible_queryset(info, model, schema_name=schema_name, operation="list")
        if info is not None
        else model.objects.all()
    )
    for start in range(0, len(wanted), _LOOKUP_GROUP):
        condition = Q()
        for key in wanted[start : start + _LOOKUP_GROUP]:
            condition |= Q(**dict(zip(matching_key_fields, key)))
        rows = base_qs.filter(condition).order_by("-pk")
        for pk, *values in rows.values_list("pk", *matching_key_fields):
            existing[tuple(values)] = str(pk)

    targets = []
    for values, key in keys:
        target_id = existing.get(key) if key is not None else None
        targets.append(
            (
                "|".join(str(value) for value in values) if values else None,
                ImportRowAction.UPDATE if target_id else ImportRowAction.CREATE,
                target_id,
            )
        )
    return targets


def sync_row_issue_state(batch: ImportBatch) -> None:
    """Recompute row issue counts and statuses from current issues table."""
    error_counts = dict(
        ImportIssue.objects.filter(
            batch=batch, row__isnull=False, severity=ImportIssueSeverity.ERROR
        )
        .order_by()
        .values_list("row")
        .annotate(Count("id"))
    )
    changed = []
    for row in batch.rows.all():
        error_count = error_counts.get(row.pk, 0)
        status = ImportRowStatus.INVALID if error_count else ImportRowStatus.VALID
        if (row.issue_count, row.status) != (error_count, status):
            row.issue_count, row.status = error_count, status
            row.updated_at = timezone.now()
            changed.append(row)
    ImportRow.objects.bulk_update(
        changed, ["issue_count", "status", "updated_at"], batch_size=500
    )


def _prefetch_fk_checks(
    model: Any,
    rows: list[ImportRow],
    checked: dict[tuple[str, Any], str | None],
) -> None:
    """Batch FK existence lookups across rows to avoid N+1 per-row SELECT queries."""
    fk_fields = [field for field in model._meta.fields if _is_fk_field(field)]
    if not fk_fields or not rows:
        return

    for field in fk_fields:
        target_field = getattr(field, "target_field", None) or field.related_model._meta.pk
        target_name = getattr(target_field, "attname", "pk")
        raw_candidates: list[Any] = []
        for row in rows:
            edited = row.edited_values or {}
            raw = edited.get(field.name)
            if raw in ("", None):
                raw = edited.get(f"{field.name}_id")
            if raw in ("", None):
                continue
            try:
                coerced = target_field.to_python(raw)
                raw_candidates.append(coerced)
            except (ValidationError, TypeError, ValueError):
                continue

        unique_vals = list(dict.fromkeys(raw_candidates))
        if not unique_vals:
            continue

        # Same rule as ForeignKey.validate: the row must also match limit_choices_to.
        allowed = field.related_model._default_manager.complex_filter(
            field.get_limit_choices_to()
        )
        existing: set[Any] = set()
        for start in range(0, len(unique_vals), 500):
            chunk = unique_vals[start : start + 500]
            existing.update(
                allowed.filter(**{f"{target_name}__in": chunk}).values_list(
                    target_name, flat=True
                )
            )

        for val in unique_vals:
            key = (field.name, val)
            if key in checked:
                continue
            if val in existing:
                try:
                    field.run_validators(val)
                    checked[key] = None
                except ValidationError as exc:
                    checked[key] = " ".join(exc.messages)
            else:
                checked[key] = (
                    f"{field.related_model._meta.verbose_name} instance with "
                    f"{target_name} {val!r} does not exist."
                )


def _evaluate_rows(
    *,
    batch: ImportBatch,
    rows: list[ImportRow],
    descriptor: ImportTemplateDescriptor,
    stage: str,
    info: Any = None,
    schema_name: str = "default",
) -> list[ImportIssue]:
    """Set the validated values, target and status of each row, without saving."""
    model = apps.get_model(batch.app_label, batch.model_name)
    checked: dict[tuple[str, Any], str | None] = {}
    _prefetch_fk_checks(model, rows, checked)
    issues: list[ImportIssue] = []
    for row in rows:
        row.normalized_values, row_issues = _validate_row_values(
            batch=batch,
            row_number=row.row_number,
            edited_values=row.edited_values or {},
            descriptor=descriptor,
            model=model,
            stage=stage,
            checked=checked,
        )
        row.issue_count = len(row_issues)
        row.status = ImportRowStatus.INVALID if row_issues else ImportRowStatus.VALID
        for issue in row_issues:
            issue.row = row
        issues.extend(row_issues)

    targets = find_targets(
        model,
        descriptor["matching_key_fields"],
        [row.normalized_values for row in rows],
        info=info,
        schema_name=schema_name,
    )
    for row, (matching_key, action, target_id) in zip(rows, targets):
        row.matching_key, row.action, row.target_record_id = (
            matching_key,
            action,
            target_id,
        )
    return issues


@transaction.atomic
def stage_parsed_rows(
    *,
    batch: ImportBatch,
    parsed_rows: list[dict[str, Any]],
    descriptor: ImportTemplateDescriptor,
    info: Any = None,
    schema_name: str = "default",
) -> list[ImportIssue]:
    """Replace staged rows with parsed rows and generate parse-stage issues."""
    batch.rows.all().delete()
    batch.issues.all().delete()

    rows = [
        ImportRow(
            batch=batch, row_number=index, source_values=payload, edited_values=payload
        )
        for index, payload in enumerate(parsed_rows, start=2)
    ]
    issues = _evaluate_rows(
        batch=batch,
        rows=rows,
        descriptor=descriptor,
        stage=ImportIssueStage.PARSE,
        info=info,
        schema_name=schema_name,
    )
    ImportRow.objects.bulk_create(rows, batch_size=500)
    ImportIssue.objects.bulk_create(issues, batch_size=500)
    return list(ImportIssue.objects.filter(batch=batch).order_by("row_number", "created_at"))


@transaction.atomic
def validate_patched_rows(
    *,
    batch: ImportBatch,
    descriptor: ImportTemplateDescriptor,
    row_numbers: list[int],
    info: Any = None,
    schema_name: str = "default",
) -> list[ImportIssue]:
    """Revalidate edited rows and replace edit-stage issues."""
    rows = list(batch.rows.filter(row_number__in=row_numbers).order_by("row_number"))
    # The whole row is checked again, so what the first parse reported is obsolete too.
    ImportIssue.objects.filter(batch=batch, row__in=rows).delete()

    issues = _evaluate_rows(
        batch=batch,
        rows=rows,
        descriptor=descriptor,
        stage=ImportIssueStage.EDIT,
        info=info,
        schema_name=schema_name,
    )
    for row in rows:
        row.updated_at = timezone.now()
    ImportRow.objects.bulk_update(
        rows,
        [
            "normalized_values",
            "matching_key",
            "action",
            "target_record_id",
            "status",
            "issue_count",
            "updated_at",
        ],
        batch_size=500,
    )
    ImportIssue.objects.bulk_create(issues, batch_size=500)
    sync_row_issue_state(batch)
    return issues
