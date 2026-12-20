"""Permission helpers for import operations."""

from __future__ import annotations

from typing import Any

from django.apps import apps
from django.core.exceptions import PermissionDenied
from django.db import models

from ....config_proxy import get_setting
from ....core.meta import get_model_graphql_meta
from ....security.field_permissions import field_permission_manager


def _to_user_id(user: Any) -> str:
    if user is None:
        return ""
    raw_id = getattr(user, "id", None)
    if raw_id is None:
        return ""
    return str(raw_id)


def _graphql_guards_allow_import(user: Any, app_label: str, model_name: str) -> bool:
    try:
        model_cls = apps.get_model(app_label, model_name)
    except LookupError:
        return True
    try:
        graphql_meta = get_model_graphql_meta(model_cls)
    except Exception:
        return False
    describe = getattr(graphql_meta, "describe_operation_guard", None)
    if not callable(describe):
        return True
    guarded_results: list[bool] = []
    for operation in ("create", "update"):
        try:
            state = describe(operation, user=user, instance=None)
        except Exception:
            return False
        if isinstance(state, dict) and state.get("guarded"):
            guarded_results.append(bool(state.get("allowed", False)))
    if not guarded_results:
        return True
    return any(guarded_results)


def _has_permission(user: Any, app_label: str, model_name: str) -> bool:
    """Importing writes records, so viewing them is not enough."""
    if user is None or not getattr(user, "is_authenticated", False):
        return False
    model = model_name.lower()
    has_django_perm = bool(
        user.has_perm(f"{app_label}.add_{model}")
        or user.has_perm(f"{app_label}.change_{model}")
    )
    if not has_django_perm:
        return False
    return _graphql_guards_allow_import(user, app_label, model_name)


def require_import_access(user: Any, app_label: str, model_name: str) -> str:
    """
    Validate import access and return normalized user id.

    Each row is checked again on commit: creating needs the add permission and
    updating needs the change permission.
    """
    if not _has_permission(user, app_label=app_label, model_name=model_name):
        raise PermissionDenied(
            f"User is not allowed to import data for {app_label}.{model_name}."
        )
    return _to_user_id(user)


def require_batch_access(user: Any, batch: Any) -> str:
    """Validate model import access plus batch ownership (or superuser)."""
    user_id = require_import_access(
        user,
        app_label=batch.app_label,
        model_name=batch.model_name,
    )
    if getattr(user, "is_superuser", False):
        return user_id
    owner_id = str(getattr(batch, "uploaded_by_user_id", "") or "")
    if not owner_id or owner_id != user_id:
        raise PermissionDenied("User does not own this import batch.")
    return user_id


def can_import_field(user: Any, model: type[models.Model], field: models.Field) -> bool:
    """Apply the write rules of the normal mutations to an import column."""
    field_config = getattr(get_model_graphql_meta(model), "field_config", None)
    if field.name in (getattr(field_config, "read_only", None) or ()):
        return False
    if not get_setting("security_settings.enable_field_permissions", True):
        return True
    return any(
        field_permission_manager.check_field_permission(
            user, model, field.name, operation_type=operation
        ).can_write
        for operation in ("create", "update")
    )
