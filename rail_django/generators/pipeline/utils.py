"""
Shared utility functions for mutation pipeline steps.

These functions are extracted from the original mutations_crud.py to eliminate
code duplication and provide reusable building blocks for pipeline steps.
"""

from typing import Any, Optional, TYPE_CHECKING

from django.core.exceptions import ValidationError
from django.db import connections, router

from ...security.field_permissions.defaults import apply_restricted_field_defaults

if TYPE_CHECKING:
    from django.db import models


def sanitize_input_data(input_data: dict[str, Any]) -> dict[str, Any]:
    """
    Sanitize input data to handle special characters.

    - Converts ID to string if present (handles UUID objects)
    - Handles double quote escaping
    - Recursively processes nested structures

    Args:
        input_data: The input data to sanitize

    Returns:
        Dict with sanitized data
    """
    result = input_data.copy()

    if "id" in result and not isinstance(result["id"], str):
        result["id"] = str(result["id"])

    def sanitize_value(value):
        if isinstance(value, str):
            # Handle double quotes by escaping them properly
            return value.replace('""', '"')
        if isinstance(value, dict):
            return {k: sanitize_value(v) for k, v in value.items()}
        if isinstance(value, list):
            return [sanitize_value(item) for item in value]
        return value

    return {k: sanitize_value(v) for k, v in result.items()}


def normalize_enum_inputs(
    input_data: dict[str, Any], model: type["models.Model"]
) -> dict[str, Any]:
    """
    Normalize GraphQL Enum inputs to their underlying Django field values.

    GraphQL enums come through as objects with a 'value' attribute.
    This function extracts the underlying values for storage in Django.

    Args:
        input_data: Input payload from GraphQL mutation
        model: Django model being mutated

    Returns:
        Dict with enum values normalized to their underlying values

    Example:
        >>> normalized = normalize_enum_inputs({'status': StatusEnum.ACTIVE}, Book)
        >>> isinstance(normalized['status'], str)
        True
    """
    normalized = input_data.copy()

    # Build mapping of choice fields for the model
    choice_fields = {
        f.name: f
        for f in model._meta.get_fields()
        if hasattr(f, "choices") and getattr(f, "choices", None)
    }

    def normalize_value(value: Any) -> Any:
        # Graphene enum may come through as an object with a 'value' attribute
        if hasattr(value, "value") and not isinstance(value, (str, bytes)):
            try:
                return getattr(value, "value")
            except Exception:
                return value
        # Recurse into lists/dicts for nested structures
        if isinstance(value, list):
            return [normalize_value(v) for v in value]
        if isinstance(value, dict):
            return {k: normalize_value(v) for k, v in value.items()}
        return value

    for field_name in choice_fields:
        if field_name in normalized:
            normalized[field_name] = normalize_value(normalized[field_name])

    return normalized


def process_relation_operations(
    input_data: dict[str, Any],
    model: type["models.Model"],
    introspector=None,
) -> dict[str, Any]:
    """
    Process unified relation inputs.
    Validates structure of relation operations.

    Args:
        input_data: The input data to process
        model: The Django model
        introspector: Optional ModelIntrospector instance

    Returns:
        Dict with validated relation operations

    Raises:
        ValidationError: If operation constraints are violated
    """
    from django.core.exceptions import ValidationError
    from rail_django.generators.introspector import ModelIntrospector

    if introspector is None:
        introspector = ModelIntrospector.for_model(model)

    processed = input_data.copy()
    relationships = introspector.get_model_relationships()
    reverse_relations = introspector.get_reverse_relations()
    
    # Merge relationships and reverse relations for checking
    # Note: reverse_relations values are dicts or objects depending on implementation
    all_relations = {}
    for k, v in relationships.items():
        all_relations[k] = v
    for k, v in reverse_relations.items():
        all_relations[k] = v

    def _is_list_relation(rel_info: Any) -> bool:
        relation = None
        if isinstance(rel_info, dict):
            relation = rel_info.get("relation")
        if relation is not None:
            if getattr(relation, "many_to_many", False) or getattr(
                relation, "one_to_many", False
            ):
                return True
            if getattr(relation, "one_to_one", False) or getattr(
                relation, "many_to_one", False
            ):
                return False
        return bool(
            hasattr(rel_info, "relationship_type")
            and rel_info.relationship_type == "ManyToManyField"
        )

    for field_name, value in processed.items():
        if field_name not in all_relations:
            continue
            
        if not isinstance(value, dict):
            continue
            
        rel_info = all_relations[field_name]
        is_list = _is_list_relation(rel_info)

        ops = set(value.keys())

        if not is_list:
            # FK/OneToOne: only one operation is allowed at a time.
            # Supports connect/create/update plus singular disconnect/set operations.
            count = sum(
                1
                for op in ["connect", "create", "update", "disconnect", "set"]
                if op in value
            )
            if count > 1:
                raise ValidationError({
                    field_name: (
                        f"For singular relation '{field_name}', provide exactly one of: "
                        "connect, create, update, disconnect, set."
                    )
                })
        else:
            # M2M/Reverse: 'set' cannot combine with others
            if "set" in value and (len(ops) > 1):
                raise ValidationError({
                    field_name: f"For relation '{field_name}', 'set' cannot be combined with other operations."
                })

    return processed


def get_mandatory_fields(
    model: type["models.Model"], graphql_meta=None
) -> list[str]:
    """
    Get mandatory fields from model's GraphQLMeta configuration.

    Args:
        model: The Django model
        graphql_meta: Optional GraphQLMeta instance

    Returns:
        List of field names that are mandatory
    """
    if graphql_meta is None:
        from ...core.meta import get_model_graphql_meta

        graphql_meta = get_model_graphql_meta(model)

    # Read from GraphQLMeta configuration
    field_config = getattr(graphql_meta, "field_config", None)
    if field_config:
        mandatory = getattr(field_config, "mandatory", None)
        if mandatory:
            return list(mandatory)

    # Fallback: derive from model field definitions
    mandatory = []
    for field in model._meta.get_fields():
        if hasattr(field, "null") and hasattr(field, "blank"):
            # Check if field is required (not null, not blank, no default)
            if not field.null and not field.blank:
                has_default = getattr(field, "has_default", lambda: False)
                if callable(has_default):
                    has_default = has_default()
                if not has_default:
                    # Only include relationship fields
                    if hasattr(field, "remote_field") and field.remote_field:
                        mandatory.append(field.name)

    return mandatory


def lock_row(model: type["models.Model"], pk: Any) -> None:
    """
    Lock a row until the transaction ends, before it is read for an update.

    An update saves every column, so a concurrent write made between the read and
    the save would be lost. A separate query keeps the lock independent of joins or
    DISTINCT in the model's manager.
    """
    connection = connections[router.db_for_write(model)]
    if not (connection.features.has_select_for_update and connection.in_atomic_block):
        return
    try:
        rows = model._base_manager.using(connection.alias).filter(pk=pk)
        # NO KEY UPDATE lets other transactions insert rows that reference this one.
        rows = rows.select_for_update(no_key=connection.features.has_select_for_no_key_update)
        rows.order_by().values_list("pk").first()
    except (TypeError, ValueError, ValidationError):
        pass  # Malformed id: the lookup itself reports it.


def filter_read_only_fields(
    input_data: dict[str, Any], graphql_meta, model=None
) -> dict[str, Any]:
    """
    Remove read-only fields from input data, including nested create/update payloads.

    Args:
        input_data: The input data to filter
        graphql_meta: GraphQLMeta instance with field_config
        model: Model of the payload, needed to reach nested relations

    Returns:
        Dict with read-only fields removed
    """
    field_config = getattr(graphql_meta, "field_config", None)
    read_only = set(getattr(field_config, "read_only", None) or [])
    result = {k: v for k, v in input_data.items() if k not in read_only}
    if model is None:
        return result

    from ...core.meta import get_model_graphql_meta

    related_models = {}
    for field in model._meta.get_fields():
        if field.is_relation and field.related_model:
            accessor = getattr(field, "get_accessor_name", None)
            related_models[accessor() if accessor else field.name] = field.related_model

    for name, value in result.items():
        related_model = related_models.get(name)
        if related_model is None or not isinstance(value, dict):
            continue
        related_meta = get_model_graphql_meta(related_model)
        operations = dict(value)
        for operation in ("create", "update"):
            payload = operations.get(operation)
            if isinstance(payload, dict):
                operations[operation] = filter_read_only_fields(
                    payload, related_meta, related_model
                )
            elif isinstance(payload, list):
                operations[operation] = [
                    filter_read_only_fields(item, related_meta, related_model)
                    if isinstance(item, dict)
                    else item
                    for item in payload
                ]
        result[name] = operations
    return result


def apply_restricted_create_defaults(
    input_data: dict[str, Any], model: type["models.Model"], user: Any = None
) -> dict[str, Any]:
    """
    Inject defaults for restricted fields omitted from create payloads.

    This prevents create flows from failing when required model fields are
    intentionally non-writable for the caller and have a configured fallback.
    """
    return apply_restricted_field_defaults(input_data, model, user=user)


def auto_populate_created_by(
    input_data: dict[str, Any],
    model: type["models.Model"],
    user,
) -> dict[str, Any]:
    """
    Auto-populate a conventional ownership field if available on model.

    Args:
        input_data: The input data to update
        model: The Django model
        user: The authenticated user

    Returns:
        Dict with created_by populated if applicable
    """
    if not user or not getattr(user, "is_authenticated", False):
        return input_data

    user_id = getattr(user, "id", None) or getattr(user, "pk", None)
    if user_id is None:
        return input_data

    for field_name in ("created_by", "requested_by"):
        if field_name in input_data or f"{field_name}_id" in input_data:
            continue
        try:
            model._meta.get_field(field_name)
        except Exception:
            continue
        result = input_data.copy()
        # Assign the FK id directly; ownership must come from the request user.
        result[f"{field_name}_id"] = user_id
        return result

    return input_data


def decode_global_id(id_value: str) -> tuple[Optional[str], str]:
    """
    Decode a potentially encoded GraphQL global ID.

    Args:
        id_value: The ID to decode

    Returns:
        Tuple of (type_name or None, decoded_id)
    """
    try:
        from graphql_relay import from_global_id

        type_name, decoded_id = from_global_id(id_value)
        # If decoding resulted in empty values, the input wasn't a valid global ID
        if not decoded_id:
            return None, id_value
        return type_name, decoded_id
    except Exception:
        return None, id_value


def auto_populate_updated_by(
    input_data: dict[str, Any],
    model: type["models.Model"],
    user,
) -> dict[str, Any]:
    """
    Auto-populate updated_by field if available on model.

    Args:
        input_data: The input data to update
        model: The Django model
        user: The authenticated user

    Returns:
        Dict with updated_by populated if applicable
    """
    if "updated_by" in input_data or "updated_by_id" in input_data:
        return input_data

    try:
        field = model._meta.get_field("updated_by")
        if user and getattr(user, "is_authenticated", False) and field:
            user_id = getattr(user, "id", None)
            if user_id is None:
                user_id = getattr(user, "pk", None)
            if user_id is None:
                return input_data

            result = input_data.copy()
            result["updated_by_id"] = user_id
            return result
    except Exception:
        pass

    return input_data
