"""Action execution service for table v3."""

from django.conf import settings
from django.core.exceptions import PermissionDenied
from graphql import GraphQLError

from ....core.meta import get_model_graphql_meta
from ....generators.related_access import get_visible_queryset
from ..cache.store import clear_cache_prefix
from ..errors.handlers import to_error
from ..errors.taxonomy import TableErrorCode
from ..security.access import (
    get_table_permissions,
    resolve_table_model,
    table_mutations_enabled,
)
from ..security.anomaly_detector import detect_action_anomaly
from ..security.audit_logger import log_audit
from ..security.input_validator import validate_payload
from ..security.rate_limiter import is_rate_limited


def execute_table_action(input_data: dict, *, user=None, info=None) -> dict:
    app = input_data["app"]
    model = input_data["model"]
    action_id = input_data["actionId"]
    row_ids = input_data.get("rowIds") or []
    payload = input_data.get("payload") or {}
    user_id = getattr(user, "pk", None)

    if not table_mutations_enabled():
        return {
            "ok": False,
            "actionId": action_id,
            "affectedIds": [],
            "errors": [
                to_error(
                    TableErrorCode.PERMISSION,
                    "Table mutations are disabled",
                    retryable=False,
                )
            ],
        }

    if is_rate_limited(f"{app}:{model}:{user_id or 'anonymous'}"):
        return {
            "ok": False,
            "actionId": action_id,
            "affectedIds": [],
            "errors": [
                to_error(TableErrorCode.RATE_LIMIT, "Rate limit exceeded", retryable=True)
            ],
        }

    validation_errors = validate_payload(payload) if isinstance(payload, dict) else []
    if validation_errors:
        return {
            "ok": False,
            "actionId": action_id,
            "affectedIds": [],
            "errors": [
                to_error(TableErrorCode.VALIDATION, msg) for msg in validation_errors
            ],
        }

    if detect_action_anomaly(action_id, row_ids, payload):
        log_audit(
            "table.anomaly",
            f"{app}.{model}",
            user_id=str(user_id) if user_id else None,
            metadata={"actionId": action_id, "rowCount": len(row_ids)},
        )
        return {
            "ok": False,
            "actionId": action_id,
            "affectedIds": [],
            "errors": [
                to_error(
                    TableErrorCode.PERMISSION,
                    "Anomalous action blocked",
                    retryable=False,
                )
            ],
        }

    try:
        model_cls = resolve_table_model(app, model)
    except LookupError:
        return {
            "ok": False,
            "actionId": action_id,
            "affectedIds": [],
            "errors": [
                to_error(TableErrorCode.VALIDATION, "Unknown model", retryable=False)
            ],
        }

    permissions = get_table_permissions(user, model_cls)
    if not permissions.can_delete:
        return {
            "ok": False,
            "actionId": action_id,
            "affectedIds": [],
            "errors": [
                to_error(
                    TableErrorCode.PERMISSION,
                    "Delete permission required",
                    retryable=False,
                )
            ],
        }

    if action_id != "delete":
        return {
            "ok": False,
            "actionId": action_id,
            "affectedIds": [],
            "errors": [
                to_error(
                    TableErrorCode.VALIDATION,
                    f"Unsupported action '{action_id}'",
                    retryable=False,
                )
            ],
        }

    max_rows = max(1, int(getattr(settings, "RAIL_DJANGO_TABLE_MAX_MUTATION_ROWS", 200)))
    if len(row_ids) > max_rows:
        return {
            "ok": False,
            "actionId": action_id,
            "affectedIds": [],
            "errors": [
                to_error(
                    TableErrorCode.VALIDATION,
                    f"Action exceeds maximum of {max_rows} rows",
                    retryable=False,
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
    graphql_meta = get_model_graphql_meta(model_cls)
    rows = list(qs)
    if info is not None:
        try:
            for row in rows:
                graphql_meta.ensure_operation_access("delete", info=info, instance=row)
        except (GraphQLError, PermissionDenied) as exc:
            return {
                "ok": False,
                "actionId": action_id,
                "affectedIds": [],
                "errors": [
                    to_error(TableErrorCode.PERMISSION, str(exc), retryable=False)
                ],
            }
    deleted_ids = [str(row.pk) for row in rows]
    qs.filter(pk__in=[row.pk for row in rows]).delete()
    clear_cache_prefix(f"table:rows:{app}:{model}")
    log_audit("table.delete", f"{app}.{model}", user_id=str(user_id) if user_id else None)
    return {"ok": True, "actionId": action_id, "affectedIds": deleted_ids, "errors": []}
