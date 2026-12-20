"""
Authentication middleware for Rail Django GraphQL.

This module provides middleware for user authentication and field-level
permission enforcement for GraphQL operations.
"""

import logging
from typing import Any, Callable, Optional
from datetime import date, datetime, time
from decimal import Decimal

from django.core.exceptions import FieldDoesNotExist
from django.db import models
from graphene.utils.str_converters import to_camel_case, to_snake_case
from graphql import GraphQLError

from .base import BaseMiddleware
from ..security import get_auth_manager
from ..exceptions import ValidationError as GraphQLValidationError
from ...config_proxy import get_setting
from ...security import security, EventType, Outcome
from ...security.anomaly.detector import get_anomaly_detector
from ...utils.network import get_client_ip
from ...security.field_permissions import (
    FieldAccessLevel,
    FieldContext,
    FieldVisibility,
    field_permission_manager,
)

logger = logging.getLogger(__name__)


class AuthenticationMiddleware(BaseMiddleware):
    """Middleware for handling authentication.

    This middleware authenticates users via the configured auth manager
    and attaches the user to the request context.
    """

    def __init__(self, schema_name: Optional[str] = None):
        """Initialize authentication middleware.

        Args:
            schema_name: Optional schema name for schema-specific auth config.
        """
        super().__init__(schema_name)
        self.auth_manager = get_auth_manager(schema_name)

    def resolve(self, next_resolver: Callable, root: Any, info: Any, **kwargs) -> Any:
        """Authenticate user and add to context.

        Args:
            next_resolver: Next resolver in the chain.
            root: Root value.
            info: GraphQL resolve info.
            **kwargs: Additional arguments.

        Returns:
            Resolver result.
        """
        if not self.settings.enable_authentication_middleware:
            return next_resolver(root, info, **kwargs)

        # Check if IP is blocked once per request at the root resolver
        request = getattr(info.context, "request", None) or info.context
        if (
            request
            and hasattr(request, "META")
            and not getattr(request, "_rail_ip_block_checked", False)
        ):
            try:
                setattr(request, "_rail_ip_block_checked", True)
            except Exception:
                pass
            try:
                client_ip = get_client_ip(request, default="unknown") or "unknown"
                detector = get_anomaly_detector()
                is_blocked = bool(detector.is_ip_blocked(client_ip))
            except Exception as exc:
                logger.warning("Anomaly IP blocklist check failed: %s", exc)
                is_blocked = False
            if is_blocked:
                security.emit(
                    EventType.AUTH_TOKEN_INVALID,
                    request=request,
                    outcome=Outcome.BLOCKED,
                    action="Request blocked: IP in blocklist",
                )
                raise GraphQLError("Access denied")

        # Authenticate user if missing or unauthenticated
        existing_user = getattr(info.context, "user", None)
        if existing_user is None or not getattr(existing_user, "is_authenticated", False):
            user = self.auth_manager.authenticate_user(info.context)
            if user is not None:
                info.context.user = user

        return next_resolver(root, info, **kwargs)


class FieldPermissionMiddleware(BaseMiddleware):
    """Middleware for field output masking and input enforcement.

    This middleware enforces field-level permissions for both input mutations
    and output field access based on user permissions and field configurations.
    """

    def __init__(self, schema_name: Optional[str] = None):
        """Initialize field permission middleware.

        Args:
            schema_name: Optional schema name for schema-specific permissions.
        """
        super().__init__(schema_name)
        self.input_mode = str(
            get_setting(
                "security_settings.field_permission_input_mode",
                "reject",
                schema_name,
            )
        ).lower()
        self.enable_field_permissions = bool(
            get_setting("security_settings.enable_field_permissions", True, schema_name)
        )

    def resolve(self, next_resolver: Callable, root: Any, info: Any, **kwargs) -> Any:
        """Apply field permission checks.

        Args:
            next_resolver: Next resolver in the chain.
            root: Root value.
            info: GraphQL resolve info.
            **kwargs: Additional arguments.

        Returns:
            Resolver result with permission masking applied.
        """
        if (
            not self.settings.enable_field_permission_middleware
            or not self.enable_field_permissions
        ):
            return next_resolver(root, info, **kwargs)

        if self._is_introspection_field(info):
            return next_resolver(root, info, **kwargs)

        user = getattr(info.context, "user", None)

        if self._is_root_field(info) and self._is_mutation(info):
            kwargs = self._enforce_input_permissions(user, info, kwargs)

        result = next_resolver(root, info, **kwargs)
        return self._apply_output_permissions(user, info, root, result)

    @staticmethod
    def _is_root_field(info: Any) -> bool:
        """Check if this is a root field resolution."""
        path = getattr(info, "path", None)
        if path is None:
            return True
        return getattr(path, "prev", None) is None

    @staticmethod
    def _is_introspection_field(info: Any) -> bool:
        """Check if this is an introspection field."""
        field_name = getattr(info, "field_name", "") or ""
        if field_name.startswith("__"):
            return True
        parent_type = getattr(info, "parent_type", None)
        parent_name = getattr(parent_type, "name", "") or ""
        return parent_name.startswith("__")

    @staticmethod
    def _is_mutation(info: Any) -> bool:
        """Check if this is a mutation operation."""
        operation = getattr(info, "operation", None)
        return bool(
            operation and getattr(operation, "operation", None) and
            operation.operation.value == "mutation"
        )

    @staticmethod
    def _unwrap_graphql_type(graphql_type: Any) -> Any:
        """Unwrap NonNull and List types to get the underlying type."""
        while hasattr(graphql_type, "of_type"):
            graphql_type = graphql_type.of_type
        return graphql_type

    @staticmethod
    def _coerce_masked_output_value(
        model_class: type[models.Model],
        field_name: str,
        result: Any,
        mask_value: Any,
    ) -> Any:
        """Return a mask value compatible with the GraphQL field scalar."""
        if mask_value is None:
            return None

        model_field = None
        try:
            model_field = model_class._meta.get_field(field_name)
        except (LookupError, FieldDoesNotExist, AttributeError):
            model_field = None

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
                if model_field.null:
                    return None
                logger.warning(
                    "Non-null relation '%s.%s' resolved with FieldVisibility.MASKED; "
                    "denying access instead of exposing unmasked object.",
                    model_class.__name__,
                    field_name,
                )
                raise GraphQLError(
                    f"Access denied for masked relation field '{model_class.__name__}.{field_name}'."
                )
            if isinstance(
                model_field,
                (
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
                ),
            ):
                if model_field.null:
                    return None
                return non_null_placeholder()
            return mask_value

        if isinstance(result, (Decimal, int, float, bool, date, datetime, time)):
            return None
        return mask_value

    def _resolve_parent_model_class(
        self, info: Any, root: Any, result: Any
    ) -> Optional[type[models.Model]]:
        """Resolve the Django model class for the parent type."""
        if isinstance(root, models.Model):
            return root.__class__
        parent_type = self._unwrap_graphql_type(getattr(info, "parent_type", None))
        graphene_type = getattr(parent_type, "graphene_type", None)
        meta = getattr(graphene_type, "_meta", None)
        model_class = getattr(meta, "model", None)
        if model_class is not None:
            return model_class
        if isinstance(result, models.Model):
            return result.__class__
        return None

    def _resolve_mutation_model_class(self, info: Any) -> Optional[type[models.Model]]:
        """Resolve the Django model class for a mutation return type."""
        graphql_type = self._unwrap_graphql_type(getattr(info, "return_type", None))
        graphene_type = getattr(graphql_type, "graphene_type", None)
        if graphene_type is None:
            return None
        model_class = getattr(graphene_type, "model_class", None)
        if model_class is not None:
            return model_class
        meta = getattr(graphene_type, "_meta", None)
        return getattr(meta, "model", None)

    def _resolve_operation_type(self, info: Any) -> str:
        """Resolve the operation type (read, create, update, delete)."""
        operation = getattr(info, "operation", None)
        op_value = (
            operation.operation.value
            if operation and getattr(operation, "operation", None)
            else "query"
        )
        if op_value == "mutation":
            return self._resolve_mutation_operation(info.field_name or "")
        return "read"

    @staticmethod
    def _resolve_mutation_operation(field_name: str) -> str:
        """Resolve the mutation operation type from the field name."""
        name = (field_name or "").lower()
        if name.startswith("bulk"):
            name = name[4:]
        if name.startswith(("create", "add", "register", "signup", "import")):
            return "create"
        if name.startswith(("delete", "remove", "archive", "purge", "clear")):
            return "delete"
        if name.startswith(("update", "set", "edit", "patch", "upsert", "enable", "disable")):
            return "update"
        if "delete" in name or "remove" in name:
            return "delete"
        if "create" in name or "add" in name:
            return "create"
        if "update" in name or "edit" in name or "patch" in name:
            return "update"
        return "write"

    @staticmethod
    def _normalize_payload(payload: Any) -> Optional[dict[str, Any]]:
        """Normalize various payload types to a dictionary."""
        if payload is None:
            return None
        if isinstance(payload, dict):
            return payload
        # Ensure 'items' is the dict-like method, not a GraphQL field named 'items'
        if hasattr(payload, "items") and callable(getattr(payload, "items", None)):
            try:
                return dict(payload.items())
            except Exception:
                pass
        if hasattr(payload, "__dict__"):
            return {
                key: value
                for key, value in vars(payload).items()
                if not key.startswith("_")
            }
        try:
            return dict(payload)
        except Exception:
            pass
        return None

    @staticmethod
    def _scoped_queryset_for_middleware(
        model_class: type[models.Model],
        info: Any = None,
        schema_name: Optional[str] = None,
    ) -> models.QuerySet:
        queryset = model_class.objects.all()
        if info is None:
            return queryset
        try:
            from ...extensions.multitenancy import apply_tenant_queryset
        except ImportError:
            return queryset
        resolved_schema = schema_name or getattr(
            getattr(info, "context", None), "schema_name", None
        )
        return apply_tenant_queryset(
            queryset,
            info,
            model_class,
            schema_name=resolved_schema,
            operation="update",
        )

    @staticmethod
    def _resolve_instance(
        model_class: type[models.Model],
        object_id: Any,
        info: Any = None,
        schema_name: Optional[str] = None,
    ) -> Optional[models.Model]:
        """Resolve a model instance by ID, scoped by active tenant when available."""
        if object_id is None:
            return None
        queryset = FieldPermissionMiddleware._scoped_queryset_for_middleware(
            model_class, info=info, schema_name=schema_name
        )
        try:
            return queryset.get(pk=object_id)
        except GraphQLError:
            raise
        except Exception:
            try:
                from graphql_relay import from_global_id

                _decoded_type, decoded_id = from_global_id(str(object_id))
                return queryset.get(pk=decoded_id)
            except GraphQLError:
                raise
            except Exception:
                return None

    @staticmethod
    def _resolve_related_model(
        model_class: type[models.Model], field_name: str
    ) -> Optional[type[models.Model]]:
        """Resolve a related model class for a field."""
        if model_class is None:
            return None
        try:
            field = model_class._meta.get_field(field_name)
            related_model = getattr(field, "related_model", None)
            if related_model is not None:
                return related_model
        except Exception:
            pass
        try:
            for rel in model_class._meta.related_objects:
                accessor = rel.get_accessor_name()
                if accessor == field_name:
                    return rel.related_model
        except Exception:
            pass
        return None

    @staticmethod
    def _iter_nested_payloads(value: Any) -> list[dict[str, Any]]:
        """Iterate over nested payloads in a value."""
        nested_payloads: list[dict[str, Any]] = []
        if value is None:
            return []

        # Handle lists directly
        if isinstance(value, list):
            for item in value:
                normalized = FieldPermissionMiddleware._normalize_payload(item)
                if isinstance(normalized, dict):
                    nested_payloads.append(normalized)
            return nested_payloads

        # Normalize value (could be a dict or Graphene object)
        data = FieldPermissionMiddleware._normalize_payload(value)
        if not isinstance(data, dict):
            return []

        # Check for unified operation keys
        found_op = False
        for key in ("create", "update", "set"):
            if key in data:
                found_op = True
                val = data[key]
                if isinstance(val, list):
                    for item in val:
                        norm = FieldPermissionMiddleware._normalize_payload(item)
                        if isinstance(norm, dict):
                            nested_payloads.append(norm)
                else:
                    norm = FieldPermissionMiddleware._normalize_payload(val)
                    if isinstance(norm, dict):
                        nested_payloads.append(norm)

        # If no operation key found, check if it's a direct creation payload
        if not found_op:
            # Skip if it only contains connection/disconnection keys
            if not set(data.keys()).issubset({"connect", "disconnect", "set"}):
                nested_payloads.append(data)

        return nested_payloads

    def _enforce_input_permissions(
        self, user: Any, info: Any, kwargs: dict[str, Any]
    ) -> dict[str, Any]:
        """Enforce field permissions on mutation inputs."""
        model_class = self._resolve_mutation_model_class(info)
        if model_class is None:
            return kwargs

        graphql_type = self._unwrap_graphql_type(getattr(info, "return_type", None))
        mutation_type = getattr(graphql_type, "graphene_type", None)
        method_fields = getattr(mutation_type, "_rail_method_input_fields", None)
        if method_fields is not None:
            # Method arguments are a business-action contract, not ordinary model CRUD.
            # Generated method guards and the method itself still authorize the operation.
            payload = self._normalize_payload(kwargs.get("input")) or {}
            unexpected = set(payload) - method_fields
            if unexpected:
                raise GraphQLError(f"Undeclared action inputs: {', '.join(sorted(unexpected))}")
            return kwargs

        operation = self._resolve_operation_type(info)
        if operation == "delete":
            return kwargs
        if operation == "write":
            operation = "update"

        request_context = {"request": getattr(info, "context", None)}
        disallowed_fields: list[str] = []
        updated_kwargs = dict(kwargs)
        schema_name = self.schema_name or getattr(
            getattr(info, "context", None), "schema_name", None
        )

        def _check_nested_value(
            value: Any, related_model: type[models.Model], parent_op: str
        ) -> Any:
            if value is None:
                return None
            if isinstance(value, list):
                checked_items = []
                for item in value:
                    norm = self._normalize_payload(item)
                    if isinstance(norm, dict):
                        nested_id = (
                            norm.get("id") or norm.get("pk") or norm.get("object_id")
                        )
                        sub_op = "update" if nested_id is not None else "create"
                        checked_items.append(
                            _check_payload(
                                norm,
                                model_class=related_model,
                                object_id=nested_id,
                                sub_operation=sub_op,
                            )
                        )
                    else:
                        checked_items.append(item)
                return checked_items

            norm_dict = self._normalize_payload(value)
            if not isinstance(norm_dict, dict):
                return value

            has_unified_op = any(k in norm_dict for k in ("create", "update", "set"))
            if has_unified_op:
                out_dict = dict(norm_dict)
                for op_key in ("create", "update", "set"):
                    if op_key not in out_dict:
                        continue
                    op_val = out_dict[op_key]
                    sub_op = op_key if op_key in ("create", "update") else parent_op
                    if isinstance(op_val, list):
                        new_list = []
                        for item in op_val:
                            item_norm = self._normalize_payload(item)
                            if isinstance(item_norm, dict):
                                nid = (
                                    item_norm.get("id")
                                    or item_norm.get("pk")
                                    or item_norm.get("object_id")
                                )
                                new_list.append(
                                    _check_payload(
                                        item_norm,
                                        model_class=related_model,
                                        object_id=nid,
                                        sub_operation=sub_op,
                                    )
                                )
                            else:
                                new_list.append(item)
                        out_dict[op_key] = new_list
                    else:
                        item_norm = self._normalize_payload(op_val)
                        if isinstance(item_norm, dict):
                            nid = (
                                item_norm.get("id")
                                or item_norm.get("pk")
                                or item_norm.get("object_id")
                            )
                            out_dict[op_key] = _check_payload(
                                item_norm,
                                model_class=related_model,
                                object_id=nid,
                                sub_operation=sub_op,
                            )
                return out_dict

            if not set(norm_dict.keys()).issubset({"connect", "disconnect", "set"}):
                nested_id = (
                    norm_dict.get("id")
                    or norm_dict.get("pk")
                    or norm_dict.get("object_id")
                )
                sub_op = "update" if nested_id is not None else "create"
                return _check_payload(
                    norm_dict,
                    model_class=related_model,
                    object_id=nested_id,
                    sub_operation=sub_op,
                )
            return value

        def _check_payload(
            payload: Any,
            *,
            model_class: type[models.Model],
            object_id: Any = None,
            sub_operation: Optional[str] = None,
            prefetched_instance: Optional[models.Model] = None,
        ) -> Any:
            payload_dict = self._normalize_payload(payload)
            if payload_dict is None:
                return payload
            payload_out = dict(payload_dict)
            uses_data_wrapper = isinstance(payload_out.get("data"), dict)
            raw_target = payload_out.get("data") if uses_data_wrapper else payload_out
            if not isinstance(raw_target, dict) or type(raw_target) is not dict:
                try:
                    target_payload = dict(raw_target)
                except Exception:
                    target_payload = dict(raw_target or {})
            else:
                target_payload = dict(raw_target)

            effective_op = sub_operation or operation
            instance = prefetched_instance
            if instance is None and object_id is not None:
                instance = self._resolve_instance(
                    model_class, object_id, info=info, schema_name=schema_name
                )
            blocked = []
            for field_name in list(target_payload.keys()):
                if field_name in {"id", "pk", "object_id"}:
                    continue
                base_field = field_name
                if base_field.startswith("nested_"):
                    base_field = base_field[len("nested_"):]
                field_context = FieldContext(
                    user=user,
                    instance=instance,
                    field_name=base_field,
                    operation_type=effective_op,
                    model_class=model_class,
                    request_context=request_context,
                )
                access_level = field_permission_manager.get_field_access_level(
                    field_context
                )
                if access_level not in (
                    FieldAccessLevel.WRITE,
                    FieldAccessLevel.ADMIN,
                ):
                    blocked.append(field_name)
            if blocked and self.input_mode == "strip":
                for field_name in blocked:
                    target_payload.pop(field_name, None)
            disallowed_fields.extend(blocked)

            for field_name, value in list(target_payload.items()):
                if field_name in {"id", "pk", "object_id"}:
                    continue
                base_field = field_name
                if base_field.startswith("nested_"):
                    base_field = base_field[len("nested_"):]
                related_model = self._resolve_related_model(
                    model_class, base_field
                )
                if related_model is None:
                    continue
                checked_value = _check_nested_value(value, related_model, effective_op)
                if self.input_mode == "strip":
                    target_payload[field_name] = checked_value

            if self.input_mode == "strip":
                if uses_data_wrapper:
                    payload_out["data"] = target_payload
                    return payload_out
                return target_payload
            return payload_dict

        if "input" in updated_kwargs:
            object_id = updated_kwargs.get("id") or updated_kwargs.get("object_id")
            updated_kwargs["input"] = _check_payload(
                updated_kwargs["input"],
                model_class=model_class,
                object_id=object_id,
            )

        if "inputs" in updated_kwargs and isinstance(updated_kwargs["inputs"], list):
            # Batch-prefetch instances for bulk updates to avoid N+1 DB lookups
            bulk_pks = []
            for payload in updated_kwargs["inputs"]:
                pdict = self._normalize_payload(payload) or {}
                oid = pdict.get("id") or pdict.get("pk") or pdict.get("object_id")
                if oid is not None:
                    bulk_pks.append(oid)
            prefetched_map: dict[str, models.Model] = {}
            if bulk_pks:
                scoped_qs = self._scoped_queryset_for_middleware(
                    model_class, info=info, schema_name=schema_name
                )
                decoded_pks = []
                for oid in bulk_pks:
                    try:
                        decoded_pks.append(model_class._meta.pk.to_python(oid))
                    except Exception:
                        try:
                            from graphql_relay import from_global_id

                            _t, did = from_global_id(str(oid))
                            decoded_pks.append(model_class._meta.pk.to_python(did))
                        except Exception:
                            pass
                if decoded_pks:
                    try:
                        for pk_val, obj in scoped_qs.in_bulk(decoded_pks).items():
                            prefetched_map[str(pk_val)] = obj
                    except Exception:
                        prefetched_map = {}

            sanitized_inputs = []
            for payload in updated_kwargs["inputs"]:
                payload_dict = self._normalize_payload(payload) or {}
                object_id = (
                    payload_dict.get("id")
                    or payload_dict.get("pk")
                    or payload_dict.get("object_id")
                )
                prefetched_inst = (
                    prefetched_map.get(str(object_id))
                    if object_id is not None
                    else None
                )
                sanitized_inputs.append(
                    _check_payload(
                        payload,
                        model_class=model_class,
                        object_id=object_id,
                        prefetched_instance=prefetched_inst,
                    )
                )
            updated_kwargs["inputs"] = sanitized_inputs

        if disallowed_fields and self.input_mode != "strip":
            raise GraphQLError(
                f"Input fields not permitted: {', '.join(sorted(set(disallowed_fields)))}"
            )

        return updated_kwargs

    @staticmethod
    def _model_field_name(info: Any, field_name: str) -> str:
        """Rules use Django names (``cost_price``); GraphQL sends ``costPrice``."""
        graphene_type = getattr(getattr(info, "parent_type", None), "graphene_type", None)
        if not isinstance(graphene_type, type):
            return to_snake_case(field_name)
        names = graphene_type.__dict__.get("_rail_field_names")
        if names is None:
            fields = getattr(getattr(graphene_type, "_meta", None), "fields", None) or {}
            names = {
                getattr(field, "name", None) or to_camel_case(name): name
                for name, field in fields.items()
            }
            graphene_type._rail_field_names = names
        return names.get(field_name, field_name)

    def _apply_output_permissions(
        self, user: Any, info: Any, root: Any, result: Any
    ) -> Any:
        """Apply output permission masking to field results."""
        field_name = getattr(info, "field_name", None)
        if not field_name:
            return result
        model_class = self._resolve_parent_model_class(info, root, result)
        if model_class is None:
            return result
        field_name = self._model_field_name(info, field_name)

        instance = root if isinstance(root, models.Model) else None
        operation = self._resolve_operation_type(info)
        field_context = FieldContext(
            user=user,
            instance=instance,
            field_name=field_name,
            operation_type=operation,
            model_class=model_class,
            request_context={"request": getattr(info, "context", None)},
        )
        visibility, mask_value = field_permission_manager.get_field_visibility(
            field_context
        )

        if visibility == FieldVisibility.HIDDEN:
            return None
        if visibility == FieldVisibility.MASKED:
            return self._coerce_masked_output_value(
                model_class,
                field_name,
                result,
                mask_value,
            )
        if visibility == FieldVisibility.REDACTED:
            return self._redact_value(result)

        return result

    @staticmethod
    def _redact_value(value: Any) -> Any:
        """Redact a value for display."""
        if value is None:
            return None
        if isinstance(value, str):
            if len(value) > 4:
                return value[:2] + "*" * (len(value) - 4) + value[-2:]
            return "****"
        return "****"
