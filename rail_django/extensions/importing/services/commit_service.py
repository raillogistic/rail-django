"""Atomic commit service for create/update apply operations."""

from __future__ import annotations

from typing import Any

from django.apps import apps
from django.contrib.auth.hashers import make_password
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from ....core.meta import get_model_graphql_meta
from ....core.security import get_authz_manager, get_input_validator
from ....core.settings import MutationGeneratorSettings
from ....generators.mutations.errors import (
    build_integrity_errors,
    build_validation_errors,
)
from ....generators.nested import NestedOperationHandler
from ....generators.pipeline import PipelineBuilder
from ....generators.pipeline.context import MutationContext
from ....generators.pipeline.tenant_applicator import TenantApplicator
from ....generators.related_access import get_visible_queryset
from ..constants import ImportIssueCode
from ..models import (
    ImportBatch,
    ImportBatchStatus,
    ImportIssue,
    ImportIssueSeverity,
    ImportIssueStage,
    ImportRowAction,
    ImportRowStatus,
)
from ..types import ImportTemplateDescriptor
from .errors import ImportServiceError


def _lookup_payload(row) -> dict[str, Any]:
    if isinstance(row.normalized_values, dict):
        return row.normalized_values
    if isinstance(row.edited_values, dict):
        return row.edited_values
    return {}


def _is_fk_field(field: Any) -> bool:
    return bool(field.many_to_one or field.one_to_one)


def _mutation_pipelines(model, info, schema_name: str) -> dict[str, Any]:
    """
    Build the pipelines of the normal create and update mutations.

    Imported rows then follow the same permissions, operation guards, tenant rules
    and model validation. ``info`` is None for server-side imports, which run trusted.
    """
    settings = MutationGeneratorSettings.from_schema(schema_name)
    builder = PipelineBuilder(settings)
    authorization = get_authz_manager(schema_name).settings
    if info is None:
        builder.require_authentication(False).skip_step("operation_guard")
    if (
        info is None
        or not getattr(authorization, "enable_authorization", True)
        or not getattr(settings, "require_model_permissions", True)
    ):
        builder.require_model_permissions(False)
    parts = {
        "nested_handler": NestedOperationHandler(settings, schema_name=schema_name),
        "input_validator": get_input_validator(schema_name),
        "tenant_applicator": TenantApplicator(schema_name, settings=settings),
    }
    return {
        "create": builder.build_create_pipeline(model, **parts),
        "update": builder.build_update_pipeline(model, **parts),
    }


def _save_row(pipeline, info, model, operation, payload, row_number, instance_id=None):
    """Create or update one record, reporting any refusal as an import error."""
    ctx = MutationContext(
        info=info,
        model=model,
        operation=operation,
        raw_input=dict(payload),
        input_data=dict(payload),
        instance_id=instance_id,
        graphql_meta=get_model_graphql_meta(model),
    )
    try:
        errors = pipeline.execute(ctx).errors
    except ValidationError as exc:
        errors = build_validation_errors(exc)
    except IntegrityError as exc:
        errors = build_integrity_errors(model, exc)
    if errors:
        raise ImportServiceError(
            ImportIssueCode.UNKNOWN_ERROR,
            f"Commit failed: {'; '.join(error.message for error in errors)}",
            row_number=row_number,
            field_path=errors[0].field,
        )


def _normalize_non_null_value_for_commit(
    *,
    field: Any,
    value: Any,
    action: str,
    field_name: str,
    row_number: int,
) -> tuple[bool, Any]:
    """
    Return `(skip_assignment, normalized_value)` for commit assignment safety.

    - CREATE + None on non-null field with default: skip assignment so DB/model default applies.
    - UPDATE + None on non-null field: skip assignment to preserve existing value.
    - Non-null field without default on CREATE and None: raise validation-like import error.
    """
    if value is not None:
        return False, value
    if getattr(field, "null", False):
        return False, value
    if action == ImportRowAction.CREATE and field.has_default():
        return True, None
    if action == ImportRowAction.UPDATE:
        return True, None
    raise ImportServiceError(
        ImportIssueCode.INVALID_FIELD_VALUE,
        f"Field '{field_name}' cannot be empty.",
        row_number=row_number,
        field_path=field_name,
    )


@transaction.atomic
def commit_batch(
    *,
    batch: ImportBatch,
    descriptor: ImportTemplateDescriptor,
    info: Any = None,
) -> dict[str, int]:
    """
    Commit valid rows atomically. Any failure aborts all writes.

    ``info`` is the GraphQL resolve info of the importing user.
    """
    # Two clicks on "commit" must not create every record twice.
    locked = ImportBatch.objects.select_for_update().get(pk=batch.pk)
    if locked.status == ImportBatchStatus.COMMITTED:
        raise ImportServiceError(
            ImportIssueCode.UNKNOWN_ERROR, "Batch is already committed."
        )
    if locked.invalid_rows > 0:
        raise ImportServiceError(
            ImportIssueCode.UNKNOWN_ERROR,
            "Batch still contains invalid rows.",
        )

    model = apps.get_model(locked.app_label, locked.model_name)
    matching_key_fields = descriptor["matching_key_fields"]
    importable = {
        column["name"]
        for column in descriptor["required_columns"] + descriptor["optional_columns"]
    }
    schema_name = getattr(getattr(info, "context", None), "schema_name", None)
    pipelines = _mutation_pipelines(model, info, schema_name or "default")

    valid_rows = list(locked.rows.filter(status=ImportRowStatus.VALID).order_by("row_number"))
    create_count = 0
    update_count = 0

    update_rows = [row for row in valid_rows if row.action == ImportRowAction.UPDATE]
    prefetched_targets: dict[int, str | None] = {}
    if update_rows:
        from .row_validator import find_targets

        resolved_targets = find_targets(
            model,
            matching_key_fields,
            [_lookup_payload(row) for row in update_rows],
            info=info,
            schema_name=schema_name or "default",
        )
        for row, (_key, _action, tid) in zip(update_rows, resolved_targets):
            prefetched_targets[row.pk] = tid

    try:
        for row in valid_rows:
            payload = _lookup_payload(row)
            values: dict[str, Any] = {}
            for field_name, value in payload.items():
                if field_name not in importable:
                    continue
                skip_assignment, value = _normalize_non_null_value_for_commit(
                    field=model._meta.get_field(field_name),
                    value=value,
                    action=row.action,
                    field_name=field_name,
                    row_number=row.row_number,
                )
                if skip_assignment:
                    continue
                if field_name == "password" and hasattr(model, "set_password"):
                    value = make_password(value)
                if value is not None and _is_fk_field(model._meta.get_field(field_name)):
                    value = {"connect": value}
                values[field_name] = value

            if row.action != ImportRowAction.UPDATE:
                _save_row(
                    pipelines["create"], info, model, "create", values, row.row_number
                )
                create_count += 1
                continue

            lookup = {field: payload.get(field) for field in matching_key_fields}
            if any(value in ("", None) for value in lookup.values()):
                raise ImportServiceError(
                    ImportIssueCode.RECORD_NOT_FOUND,
                    "Missing update matching key values.",
                    row_number=row.row_number,
                )
            target_id = prefetched_targets.get(row.pk)
            if target_id is None:
                visible_qs = (
                    get_visible_queryset(
                        info,
                        model,
                        schema_name=schema_name or "default",
                        operation="list",
                    )
                    if info is not None
                    else model.objects.all()
                )
                target_id = (
                    visible_qs.filter(**lookup).values_list("pk", flat=True).first()
                )
            if target_id is None:
                raise ImportServiceError(
                    ImportIssueCode.RECORD_NOT_FOUND,
                    "No existing record matches update key.",
                    row_number=row.row_number,
                )
            _save_row(
                pipelines["update"],
                info,
                model,
                "update",
                values,
                row.row_number,
                instance_id=str(target_id),
            )
            update_count += 1
    except Exception as exc:
        if isinstance(exc, ImportServiceError):
            raise
        raise ImportServiceError(
            ImportIssueCode.UNKNOWN_ERROR,
            f"Commit failed: {exc}",
        ) from exc

    locked.rows.filter(id__in=[row.id for row in valid_rows]).update(status=ImportRowStatus.COMMITTED)
    committed_rows = create_count + update_count
    locked.status = ImportBatchStatus.COMMITTED
    locked.committed_rows = committed_rows
    locked.create_rows = create_count
    locked.update_rows = update_count
    locked.committed_at = timezone.now()
    locked.submitted_at = timezone.now()
    locked.save(
        update_fields=[
            "status",
            "committed_rows",
            "create_rows",
            "update_rows",
            "committed_at",
            "submitted_at",
            "updated_at",
        ]
    )

    ImportIssue.objects.filter(batch=locked, stage=ImportIssueStage.COMMIT).delete()
    return {
        "total_rows": locked.total_rows,
        "committed_rows": committed_rows,
        "create_rows": create_count,
        "update_rows": update_count,
        "skipped_rows": max(0, batch.total_rows - committed_rows),
    }
