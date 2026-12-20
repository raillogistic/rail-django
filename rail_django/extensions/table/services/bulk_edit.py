"""Bulk edit service."""

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from graphql import GraphQLError

from ....core.meta import get_model_graphql_meta
from ....generators.related_access import get_visible_queryset
from ..cache.store import clear_cache_prefix
from ..errors.handlers import to_error
from ..errors.taxonomy import TableErrorCode
from ..security.access import (
    get_table_permissions,
    get_writable_table_fields,
    resolve_table_model,
    table_mutations_enabled,
)
from ..security.input_validator import validate_payload
from ..security.rate_limiter import is_rate_limited


def _max_bulk_rows() -> int:
    return max(1, int(getattr(settings, "RAIL_DJANGO_TABLE_MAX_MUTATION_ROWS", 200)))


def preview_bulk_edit(
    app: str,
    model: str,
    row_ids: list,
    changes: dict,
    *,
    user=None,
    info=None,
) -> dict:
    model_cls = resolve_table_model(app, model)
    if not get_table_permissions(user, model_cls).can_update:
        return {
            "ok": False,
            "affectedCount": 0,
            "previewChanges": [],
            "errors": [to_error(TableErrorCode.PERMISSION, "Update permission required")],
        }
    row_ids = list(row_ids or [])
    if len(row_ids) > _max_bulk_rows():
        return {
            "ok": False,
            "affectedCount": 0,
            "previewChanges": [],
            "errors": [
                to_error(
                    TableErrorCode.VALIDATION,
                    f"Bulk edit exceeds maximum of {_max_bulk_rows()} rows",
                )
            ],
        }
    schema_name = getattr(getattr(info, "context", None), "schema_name", "default")
    base_qs = (
        get_visible_queryset(info, model_cls, schema_name=schema_name, operation="list")
        if info is not None
        else model_cls.objects.all()
    )
    qs = base_qs.filter(pk__in=row_ids)
    writable_fields = get_writable_table_fields(user, model_cls)
    previews = []
    for row in qs:
        for field, new_value in (changes or {}).items():
            if field not in writable_fields:
                continue
            previews.append(
                {
                    "rowId": str(row.pk),
                    "field": field,
                    "oldValue": str(getattr(row, field, "")),
                    "newValue": str(new_value),
                    "warnings": [],
                }
            )
    return {"ok": True, "affectedCount": len(previews), "previewChanges": previews, "errors": []}


@transaction.atomic
def apply_bulk_edit(
    app: str, model: str, row_ids: list, changes: dict, *, user=None, info=None
) -> dict:
    """Apply the same changes to every row, or to none of them."""
    if not table_mutations_enabled():
        return {
            "ok": False,
            "affectedCount": 0,
            "previewChanges": [],
            "errors": [to_error(TableErrorCode.PERMISSION, "Table mutations are disabled")],
        }

    user_id = getattr(user, "pk", None)
    if is_rate_limited(f"{app}:{model}:{user_id or 'anonymous'}"):
        return {
            "ok": False,
            "affectedCount": 0,
            "previewChanges": [],
            "errors": [
                to_error(TableErrorCode.RATE_LIMIT, "Rate limit exceeded", retryable=True)
            ],
        }

    row_ids = list(row_ids or [])
    if len(row_ids) > _max_bulk_rows():
        return {
            "ok": False,
            "affectedCount": 0,
            "previewChanges": [],
            "errors": [
                to_error(
                    TableErrorCode.VALIDATION,
                    f"Bulk edit exceeds maximum of {_max_bulk_rows()} rows",
                )
            ],
        }

    if isinstance(changes, dict):
        validation_errors = validate_payload(changes)
        if validation_errors:
            return {
                "ok": False,
                "affectedCount": 0,
                "previewChanges": [],
                "errors": [
                    to_error(TableErrorCode.VALIDATION, msg) for msg in validation_errors
                ],
            }

    model_cls = resolve_table_model(app, model)
    permissions = get_table_permissions(user, model_cls)
    if not permissions.can_update:
        return {
            "ok": False,
            "affectedCount": 0,
            "previewChanges": [],
            "errors": [to_error(TableErrorCode.PERMISSION, "Update permission required")],
        }

    writable_fields = get_writable_table_fields(user, model_cls)
    valid_changes = {
        field: value
        for field, value in (changes or {}).items()
        if field in writable_fields
    }
    if not valid_changes:
        return {
            "ok": False,
            "affectedCount": 0,
            "previewChanges": [],
            "errors": [to_error(TableErrorCode.VALIDATION, "No writable fields were provided")],
        }

    schema_name = getattr(getattr(info, "context", None), "schema_name", "default")
    base_qs = (
        get_visible_queryset(info, model_cls, schema_name=schema_name, operation="list")
        if info is not None
        else model_cls.objects.all()
    )
    qs = base_qs.filter(pk__in=row_ids)
    graphql_meta = get_model_graphql_meta(model_cls)
    rows_to_save = []
    try:
        from django.db import models as django_models
        from django.db.models.signals import post_save, pre_save

        for row in qs:
            if info is not None:
                graphql_meta.ensure_operation_access("update", info=info, instance=row)
            for field, new_value in valid_changes.items():
                # Relations arrive as ids.
                setattr(row, model_cls._meta.get_field(field).attname, new_value)
            row.full_clean()
            rows_to_save.append(row)

        use_bulk_update = (
            bool(rows_to_save)
            and model_cls.save is django_models.Model.save
            and not pre_save._live_receivers(model_cls)[0]
            and not post_save._live_receivers(model_cls)[0]
        )
        update_field_names = list(valid_changes)
        if use_bulk_update:
            model_cls.objects.bulk_update(
                rows_to_save, update_field_names, batch_size=500
            )
        else:
            for row in rows_to_save:
                row.save(update_fields=update_field_names)
        count = len(rows_to_save)
    except (GraphQLError, PermissionDenied) as exc:
        transaction.set_rollback(True)
        return {
            "ok": False,
            "affectedCount": 0,
            "previewChanges": [],
            "errors": [to_error(TableErrorCode.PERMISSION, str(exc))],
        }
    except ValidationError as exc:
        transaction.set_rollback(True)
        return {
            "ok": False,
            "affectedCount": 0,
            "previewChanges": [],
            "errors": [to_error(TableErrorCode.VALIDATION, " ".join(exc.messages))],
        }
    except IntegrityError:
        # full_clean checks each row against the database, not rows of the same edit
        # against each other: two rows given one unique value end here.
        transaction.set_rollback(True)
        return {
            "ok": False,
            "affectedCount": 0,
            "previewChanges": [],
            "errors": [
                to_error(
                    TableErrorCode.VALIDATION,
                    "The change breaks a database rule, for example a value that must be unique.",
                )
            ],
        }
    clear_cache_prefix(f"table:rows:{app}:{model}")
    return {"ok": True, "affectedCount": count, "previewChanges": [], "errors": []}
