"""
Utility functions for field-level permissions.

This module provides helper functions for masking sensitive fields
and other field permission-related utilities.
"""

import json
from typing import (
    TYPE_CHECKING,
    Any,
    Dict,
    Optional,
    Set,
    Type,
)

from datetime import date, datetime, time
from decimal import Decimal

from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import FieldDoesNotExist
from django.db import models
from graphql import GraphQLError

from .types import (
    FieldContext,
    FieldVisibility,
)

if TYPE_CHECKING:
    from django.contrib.auth.models import AbstractUser


_NON_STRING_MASK_FIELD_TYPES = (
    models.DecimalField,
    models.FloatField,
    models.IntegerField,
    models.BigIntegerField,
    models.SmallIntegerField,
    models.PositiveIntegerField,
    models.PositiveSmallIntegerField,
    models.BooleanField,
    models.DateField,
    models.DateTimeField,
    models.TimeField,
    models.DurationField,
)


def _resolve_model_field(
    model_class: Type[models.Model], field_name: str
) -> Optional[models.Field]:
    try:
        return model_class._meta.get_field(field_name)
    except (LookupError, FieldDoesNotExist, AttributeError):
        return None


def _coerce_masked_value(
    *,
    model_class: Type[models.Model],
    field_name: str,
    original_value: Any,
    mask_value: Any,
) -> Any:
    """Coerce mask values so they remain compatible with output field scalars."""
    if mask_value is None:
        return None

    model_field = _resolve_model_field(model_class, field_name)
    if model_field is not None:
        def non_null_placeholder() -> Any:
            if isinstance(model_field, models.DecimalField):
                return Decimal("0")
            if isinstance(model_field, models.FloatField):
                return 0.0
            if isinstance(
                model_field,
                (
                    models.IntegerField,
                    models.BigIntegerField,
                    models.SmallIntegerField,
                    models.PositiveIntegerField,
                    models.PositiveSmallIntegerField,
                ),
            ):
                return 0
            if isinstance(model_field, models.BooleanField):
                return False
            if isinstance(model_field, models.DateField) and not isinstance(
                model_field, models.DateTimeField
            ):
                return date(1970, 1, 1)
            if isinstance(model_field, models.DateTimeField):
                return datetime(1970, 1, 1, 0, 0, 0)
            if isinstance(model_field, models.TimeField):
                return time(0, 0, 0)
            if isinstance(model_field, models.DurationField):
                return 0
            return None

        if model_field.is_relation:
            return None if model_field.null else original_value
        if isinstance(model_field, _NON_STRING_MASK_FIELD_TYPES):
            if model_field.null:
                return None
            return non_null_placeholder()
        return mask_value

    if isinstance(original_value, (Decimal, int, float, bool, date, datetime, time)):
        return None
    return mask_value


def mask_sensitive_fields(
    data: Dict[str, Any],
    user: "AbstractUser",
    model_class: Type[models.Model],
    instance: Optional[models.Model] = None,
) -> Dict[str, Any]:
    """
    Mask sensitive fields in a data dictionary.

    This function iterates through all fields in the data dictionary and
    applies appropriate masking based on the user's permissions and the
    field's visibility settings.

    Args:
        data: Dictionary of field names to values.
        user: The user accessing the data.
        model_class: The Django model class.
        instance: Optional model instance for context-aware masking.

    Returns:
        Dictionary with sensitive fields appropriately masked or removed.

    Example:
        >>> data = {"name": "John", "salary": 50000, "ssn": "123-45-6789"}
        >>> masked = mask_sensitive_fields(data, user, Employee, employee)
        >>> masked
        {"name": "John", "salary": "***CONFIDENTIAL***", "ssn": "12****89"}
    """
    # Import here to avoid circular imports
    from .manager import field_permission_manager

    if user is None:
        return {}

    result = data.copy()

    for field_name, value in data.items():
        context = FieldContext(
            user=user,
            instance=instance,
            field_name=field_name,
            operation_type="read",
            model_class=model_class,
        )

        visibility, mask_value = field_permission_manager.get_field_visibility(context)

        if visibility == FieldVisibility.HIDDEN:
            result.pop(field_name, None)
        elif visibility == FieldVisibility.MASKED:
            result[field_name] = _coerce_masked_value(
                model_class=model_class,
                field_name=field_name,
                original_value=value,
                mask_value=mask_value,
            )
        elif visibility == FieldVisibility.REDACTED and value:
            result[field_name] = redact_value(value)

    return result


def redact_value(value: Any) -> str:
    """
    Redact a value by keeping first and last characters visible.

    This function partially censors a value by showing only the first
    two and last two characters, with asterisks in between.

    Args:
        value: The value to redact.

    Returns:
        Redacted string with partial visibility.

    Example:
        >>> redact_value("1234567890")
        "12******90"
        >>> redact_value("abc")
        "****"
    """
    if isinstance(value, str) and len(value) > 4:
        return value[:2] + "*" * (len(value) - 4) + value[-2:]
    return "****"


def filter_visible_fields(
    fields: Dict[str, Any],
    user: "AbstractUser",
    model_class: Type[models.Model],
    instance: Optional[models.Model] = None,
) -> Set[str]:
    """
    Get the set of field names that are visible to a user.

    This function returns only the names of fields that the user
    is allowed to see (i.e., not hidden).

    Args:
        fields: Dictionary of field names to values.
        user: The user accessing the data.
        model_class: The Django model class.
        instance: Optional model instance for context-aware checks.

    Returns:
        Set of field names that are visible to the user.

    Example:
        >>> fields = {"name": "John", "salary": 50000, "password": "secret"}
        >>> visible = filter_visible_fields(fields, user, Employee)
        >>> visible
        {"name", "salary"}  # password is hidden
    """
    from .manager import field_permission_manager

    if user is None:
        return set()

    visible_fields: Set[str] = set()

    for field_name in fields.keys():
        context = FieldContext(
            user=user,
            instance=instance,
            field_name=field_name,
            operation_type="read",
            model_class=model_class,
        )

        visibility, _ = field_permission_manager.get_field_visibility(context)

        if visibility != FieldVisibility.HIDDEN:
            visible_fields.add(field_name)

    return visible_fields


def get_readable_fields(
    user: "AbstractUser",
    model_class: Type[models.Model],
    instance: Optional[models.Model] = None,
) -> Set[str]:
    """
    Get all field names that a user can read from a model.

    This function examines all fields on a model and returns the names
    of those that the user has at least READ access to.

    Args:
        user: The user accessing the data.
        model_class: The Django model class.
        instance: Optional model instance for context-aware checks.

    Returns:
        Set of field names the user can read.

    Example:
        >>> readable = get_readable_fields(user, Employee)
        >>> readable
        {"id", "name", "department", "hire_date"}
    """
    from .manager import field_permission_manager
    from .types import FieldAccessLevel

    if user is None:
        return set()

    readable_fields: Set[str] = set()

    for field in model_class._meta.get_fields():
        if field.name.startswith("_"):
            continue

        context = FieldContext(
            user=user,
            instance=instance,
            field_name=field.name,
            operation_type="read",
            model_class=model_class,
        )

        access_level = field_permission_manager.get_field_access_level(context)

        if access_level in [
            FieldAccessLevel.READ,
            FieldAccessLevel.WRITE,
            FieldAccessLevel.ADMIN,
        ]:
            readable_fields.add(field.name)

    return readable_fields


def get_writable_fields(
    user: "AbstractUser",
    model_class: Type[models.Model],
    instance: Optional[models.Model] = None,
) -> Set[str]:
    """
    Get all field names that a user can write to on a model.

    This function examines all fields on a model and returns the names
    of those that the user has WRITE or ADMIN access to.

    Args:
        user: The user accessing the data.
        model_class: The Django model class.
        instance: Optional model instance for context-aware checks.

    Returns:
        Set of field names the user can write to.

    Example:
        >>> writable = get_writable_fields(user, Employee)
        >>> writable
        {"name", "department"}  # User can modify these fields
    """
    from .manager import field_permission_manager
    from .types import FieldAccessLevel

    if user is None:
        return set()

    writable_fields: Set[str] = set()

    for field in model_class._meta.get_fields():
        if field.name.startswith("_"):
            continue

        context = FieldContext(
            user=user,
            instance=instance,
            field_name=field.name,
            operation_type="write",
            model_class=model_class,
        )

        access_level = field_permission_manager.get_field_access_level(context)

        if access_level in [FieldAccessLevel.WRITE, FieldAccessLevel.ADMIN]:
            writable_fields.add(field.name)

    return writable_fields


def validate_field_access(
    user: "AbstractUser",
    model_class: Type[models.Model],
    field_names: Set[str],
    operation: str = "read",
    instance: Optional[models.Model] = None,
) -> Dict[str, bool]:
    """
    Validate access to multiple fields at once.

    This function checks whether a user has access to each of the
    specified fields and returns a dictionary indicating access status.

    Args:
        user: The user accessing the data.
        model_class: The Django model class.
        field_names: Set of field names to check.
        operation: Type of operation (read, write, create, update, delete).
        instance: Optional model instance for context-aware checks.

    Returns:
        Dictionary mapping field names to access status (True/False).

    Example:
        >>> fields = {"name", "salary", "ssn"}
        >>> access = validate_field_access(user, Employee, fields)
        >>> access
        {"name": True, "salary": True, "ssn": False}
    """
    from .manager import field_permission_manager
    from .types import FieldAccessLevel

    if user is None:
        return {field: False for field in field_names}

    result: Dict[str, bool] = {}

    required_level = (
        FieldAccessLevel.WRITE
        if operation in ["write", "create", "update", "delete"]
        else FieldAccessLevel.READ
    )

    for field_name in field_names:
        context = FieldContext(
            user=user,
            instance=instance,
            field_name=field_name,
            operation_type=operation,
            model_class=model_class,
        )

        access_level = field_permission_manager.get_field_access_level(context)

        from .types import ACCESS_LEVEL_HIERARCHY

        result[field_name] = (
            ACCESS_LEVEL_HIERARCHY[access_level]
            >= ACCESS_LEVEL_HIERARCHY[required_level]
        )

    return result


def apply_field_masks(
    queryset_values: list[Dict[str, Any]],
    user: "AbstractUser",
    model_class: Type[models.Model],
) -> list[Dict[str, Any]]:
    """
    Apply field masking to a list of queryset value dictionaries.

    This is a convenience function for applying masking to the results
    of a QuerySet.values() call.

    Args:
        queryset_values: List of dictionaries from QuerySet.values().
        user: The user accessing the data.
        model_class: The Django model class.

    Returns:
        List of dictionaries with appropriate fields masked.

    Example:
        >>> employees = list(Employee.objects.values("name", "salary", "ssn"))
        >>> masked = apply_field_masks(employees, user, Employee)
    """
    return [
        mask_sensitive_fields(record, user, model_class) for record in queryset_values
    ]


def is_field_sensitive(field_name: str) -> bool:
    """
    Check if a field name matches common sensitive field patterns.

    This is a quick check based on field naming conventions without
    requiring the full permission manager context.

    Args:
        field_name: Name of the field to check.

    Returns:
        True if the field name suggests sensitive data.

    Example:
        >>> is_field_sensitive("password")
        True
        >>> is_field_sensitive("username")
        False
    """
    sensitive_patterns = {
        "password",
        "token",
        "secret",
        "key",
        "hash",
        "ssn",
        "social_security",
        "credit_card",
        "bank_account",
        "api_key",
        "private_key",
        "auth_token",
        "refresh_token",
        "access_token",
    }

    field_lower = field_name.lower()
    return any(pattern in field_lower for pattern in sensitive_patterns)


def create_field_context(
    user: "AbstractUser",
    field_name: str,
    model_class: Type[models.Model],
    instance: Optional[models.Model] = None,
    operation_type: str = "read",
    request_context: Optional[Dict[str, Any]] = None,
) -> FieldContext:
    """
    Factory function to create a FieldContext instance.

    This is a convenience function for creating FieldContext objects
    with sensible defaults.

    Args:
        user: The user accessing the field.
        field_name: Name of the field being accessed.
        model_class: The Django model class.
        instance: Optional model instance.
        operation_type: Type of operation (read, write, etc.).
        request_context: Additional request context.

    Returns:
        Configured FieldContext instance.

    Example:
        >>> context = create_field_context(
        ...     user=request.user,
        ...     field_name="salary",
        ...     model_class=Employee,
        ...     operation_type="read",
        ... )
    """
    return FieldContext(
        user=user,
        instance=instance,
        field_name=field_name,
        operation_type=operation_type,
        request_context=request_context,
        model_class=model_class,
    )


_TO_MANY_FILTER_SUFFIXES = ("_rel", "_some", "_every", "_none")
_VALUE_FILTER_SUFFIXES = ("_cond_agg", "_agg", "_count", "_trunc", "_extract")


def _resolve_relation_or_field(
    model_class: Type[models.Model], name: str
) -> Optional[Any]:
    field = _resolve_model_field(model_class, name)
    if field is not None:
        return field
    for relation in model_class._meta.related_objects:
        if relation.get_accessor_name() == name:
            return relation
    return None


def _user_can_traverse_related_model(
    user: Any, related_model: Type[models.Model]
) -> bool:
    """Verify the user has model-level read access to a traversed relation target."""
    if getattr(user, "is_superuser", False):
        return True
    try:
        from rail_django.config_proxy import get_setting
        from rail_django.core.meta import get_model_graphql_meta

        if not get_setting("security_settings.enable_authorization", True):
            return True
        if not get_setting("query_settings.require_model_permissions", True):
            return True
        graphql_meta = get_model_graphql_meta(related_model)
        guards = getattr(graphql_meta, "_operation_guards", None) or {}
        if "list" in guards or "*" in guards:
            return True
        if not user or not getattr(user, "is_authenticated", False):
            return False
        codename = str(
            get_setting("query_settings.model_permission_codename", "view") or ""
        ).strip()
        if not codename:
            return True
        perm = f"{related_model._meta.app_label}.{codename}_{related_model._meta.model_name}"
        has_perm = getattr(user, "has_perm", None)
        return bool(callable(has_perm) and has_perm(perm))
    except Exception:
        return False


def is_path_readable(
    user: Optional["AbstractUser"], model_class: Type[models.Model], path: str
) -> bool:
    """
    Check that every field of a ``a__b__c`` path is fully visible to a user.

    Filtering, sorting or grouping on a hidden or masked field reveals its value,
    so those inputs need the same check as the output.
    """
    from rail_django.config_proxy import get_setting

    from .manager import field_permission_manager

    if not get_setting("security_settings.enable_field_permissions", True):
        return True
    if user is None:
        user = AnonymousUser()

    current_model = model_class
    for part in path.lstrip("-").replace(".", "__").split("__"):
        visibility, _ = field_permission_manager.get_field_visibility(
            FieldContext(
                user=user,
                field_name=part,
                operation_type="read",
                model_class=current_model,
            )
        )
        # Masks do not apply to superusers; hidden fields stay hidden for everyone.
        if visibility == FieldVisibility.HIDDEN or (
            visibility != FieldVisibility.VISIBLE
            and not getattr(user, "is_superuser", False)
        ):
            return False
        field = _resolve_relation_or_field(current_model, part)
        related_model = getattr(field, "related_model", None)
        if related_model is None:
            # What follows is a lookup or a transform, not another field.
            return True
        if not _user_can_traverse_related_model(user, related_model):
            return False
        current_model = related_model
    return True


def check_paths_readable(
    user: Optional["AbstractUser"], model_class: Type[models.Model], paths: Any
) -> None:
    """Raise when a filter, sort or group path uses a field the user cannot read."""
    for path in paths or []:
        if isinstance(path, str) and path:
            name = path.lstrip("-")
            if name.endswith("_count") and _resolve_model_field(model_class, name) is None:
                name = name[: -len("_count")].rstrip("_")
            if not is_path_readable(user, model_class, name):
                raise GraphQLError(f"Field not available: {path.lstrip('-')}")


def check_where_readable(
    user: Optional["AbstractUser"], model_class: Type[models.Model], where: Any
) -> None:
    """Raise when a ``where`` input filters on a field the user cannot read."""
    if isinstance(where, str):
        try:
            where = json.loads(where)
        except ValueError:
            return  # The filter applicator rejects malformed JSON itself.
    if isinstance(where, (list, tuple)):
        for item in where:
            check_where_readable(user, model_class, item)
        return
    if not isinstance(where, dict):
        return

    def related_model(name: Any) -> Type[models.Model]:
        relation = _resolve_relation_or_field(model_class, str(name or ""))
        return getattr(relation, "related_model", None) or model_class

    for key, value in where.items():
        if value is None or key in ("quick", "include", "instance_in", "history_type_in"):
            continue
        if key in ("AND", "OR", "NOT"):
            check_where_readable(user, model_class, value)
        elif key == "search":
            fields = value.get("fields") if isinstance(value, dict) else None
            check_paths_readable(
                user, model_class, [fields] if isinstance(fields, str) else fields
            )
        elif key == "_compare":
            check_paths_readable(
                user, model_class, [value.get("left"), value.get("right")]
            )
        elif key == "_window":
            check_paths_readable(user, model_class, value.get("partition_by"))
            check_paths_readable(user, model_class, value.get("order_by"))
        elif key in ("_subquery", "_exists"):
            relation = value.get("relation")
            check_paths_readable(user, model_class, [relation])
            target = related_model(relation)
            check_paths_readable(user, target, [value.get("field")])
            check_paths_readable(user, target, value.get("order_by"))
            check_where_readable(user, target, value.get("filter"))
        elif _resolve_relation_or_field(model_class, key) is not None or hasattr(
            model_class, key
        ):
            check_paths_readable(user, model_class, [key])
        else:
            name = key
            for suffix in _TO_MANY_FILTER_SUFFIXES + _VALUE_FILTER_SUFFIXES:
                if key.endswith(suffix):
                    name = key[: -len(suffix)]
                    break
            check_paths_readable(user, model_class, [name])
            if key.endswith(_TO_MANY_FILTER_SUFFIXES):
                check_where_readable(user, related_model(name), value)
            elif key.endswith("_agg") and isinstance(value, dict):
                target = related_model(name)
                check_paths_readable(user, target, [value.get("field")])
                check_where_readable(user, target, value.get("filter"))
