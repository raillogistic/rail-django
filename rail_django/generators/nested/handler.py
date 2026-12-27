"""
Nested Operations Handler Base Module

This module provides the base class for nested operations handling with
core utility methods for authentication, tenant scoping, and field processing.
"""

import logging
import re
import uuid
from typing import Any, Optional

import graphene
from django.core.exceptions import FieldDoesNotExist, PermissionDenied, ValidationError
from django.db import models, transaction


from ...core.meta import get_model_graphql_meta
from ...core.services import get_query_optimizer
from ...core.security import get_authz_manager, get_input_validator
from ...core.settings import MutationGeneratorSettings

logger = logging.getLogger(__name__)


class NestedOperationHandlerBase:
    """Base class for nested operations handler providing core utility methods."""

    def __init__(self, mutation_settings=None, schema_name: str = "default"):
        """Initialize the NestedOperationHandler."""
        self._processed_objects: set[str] = set()
        self._validation_errors: list[str] = []
        self.schema_name = schema_name

        if mutation_settings is None:
            self.mutation_settings = MutationGeneratorSettings.from_schema(schema_name)
        else:
            self.mutation_settings = mutation_settings

        self.authorization_manager = get_authz_manager(schema_name)
        self.input_validator = get_input_validator(schema_name)

        self.query_optimizer = get_query_optimizer(schema_name)
        self.circular_reference_tracker = set()
        self.max_depth = getattr(self.mutation_settings, "max_nested_depth", 10)

    def _reset_state(self) -> None:
        """Clear all tracking collections to reset handler state."""
        self._processed_objects.clear()
        self._validation_errors.clear()
        self.circular_reference_tracker.clear()

    # ... (other methods same as before) ...
    def _should_use_nested_operations(self, model, field_name) -> bool:
        """Check if nested operations should be used for a specific field."""
        if not self.mutation_settings:
            return True
        model_name = model.__name__

        if hasattr(self.mutation_settings, "nested_relations_config"):
            cfg = self.mutation_settings.nested_relations_config
            if model_name in cfg:
                return cfg[model_name]

        if hasattr(self.mutation_settings, "enable_nested_relations"):
            return self.mutation_settings.enable_nested_relations
        return True

    def _is_relation_operation_allowed(
        self, model, field_name: str, operation: str
    ) -> bool:
        """Check if a relation operation is allowed based on settings/GraphQLMeta."""
        op = str(operation or "").strip().lower()
        if op in {"create", "update"} and not self._should_use_nested_operations(
            model, field_name
        ):
            return False
        graphql_meta = get_model_graphql_meta(model)
        if graphql_meta is not None:
            try:
                return graphql_meta.is_operation_allowed(field_name, op)
            except Exception:
                return True
        return True

    def _assert_relation_operation_allowed(
        self,
        model,
        field_name: str,
        operation: str,
        info: Optional[graphene.ResolveInfo] = None,
    ) -> None:
        if not self._is_relation_operation_allowed(model, field_name, operation):
            from ..mutations.exceptions import NestedOperationDisabledError

            raise NestedOperationDisabledError(model.__name__, field_name)
        if info is None:
            return
        graphql_meta = get_model_graphql_meta(model)
        config = (
            graphql_meta.get_relation_config(field_name)
            if graphql_meta is not None
            else None
        )
        op_name = str(operation or "").strip().lower()
        op_config = getattr(config, op_name, None) if config is not None else None
        req_perm = getattr(op_config, "require_permission", None)
        if req_perm:
            user = getattr(getattr(info, "context", None), "user", None)
            has_perm = getattr(user, "has_perm", None)
            if (
                not user
                or not getattr(user, "is_authenticated", False)
                or not callable(has_perm)
                or not has_perm(req_perm)
            ):
                raise PermissionDenied(f"Permission required: {req_perm}")

    def _categorize_input_fields(
        self,
        model: type[models.Model],
        processed_input: dict[str, Any],
        *,
        info: Optional[graphene.ResolveInfo] = None,
        user: Any = None,
        allow_self_created_by: bool = False,
        parent_field: Optional[str] = None,
    ) -> tuple[dict, dict, dict, dict]:
        """Categorize validated input into regular, nested FK, m2m, and reverse fields."""
        regular_fields, nested_fields, m2m_fields, reverse_fields = {}, {}, {}, {}
        reverse_relations = self._get_reverse_relations(model)
        parent_keys: set[str] = set()
        if parent_field:
            parent_keys.add(parent_field)
            try:
                pf = model._meta.get_field(parent_field)
                parent_keys.add(getattr(pf, "attname", f"{parent_field}_id"))
            except (FieldDoesNotExist, AttributeError):
                parent_keys.add(f"{parent_field}_id")

        user_pk = (
            getattr(user, "pk", None)
            if user is not None and getattr(user, "is_authenticated", False)
            else None
        )
        tenant_fk_name = None
        active_tenant_id = None
        if info is not None:
            try:
                from ...extensions.multitenancy.applicator import get_tenant_field_config
                from ...extensions.multitenancy.resolver import resolve_tenant_id
                from ...extensions.multitenancy.settings import get_multitenancy_settings

                mt_settings = get_multitenancy_settings(self.schema_name)
                if mt_settings.enabled and mt_settings.isolation_mode == "row":
                    tf = get_tenant_field_config(model, schema_name=self.schema_name)
                    if tf is not None and tf.is_direct and tf.is_relation:
                        resolved_tid = resolve_tenant_id(
                            getattr(info, "context", None), schema_name=self.schema_name
                        )
                        if resolved_tid is not None:
                            tenant_fk_name = tf.path
                            active_tenant_id = resolved_tid
            except Exception:
                tenant_fk_name = None
                active_tenant_id = None

        for field_name, value in processed_input.items():
            if field_name == "id" or field_name in parent_keys:
                continue
            if field_name in reverse_relations:
                reverse_fields[field_name] = (reverse_relations[field_name], value)
                continue
            if not hasattr(model, field_name):
                continue

            try:
                field = model._meta.get_field(field_name)
            except (FieldDoesNotExist, AttributeError):
                raise ValidationError(
                    {
                        field_name: (
                            f"'{field_name}' is not an editable field on {model.__name__}."
                        )
                    }
                )

            if isinstance(field, (models.ForeignKey, models.OneToOneField)):
                if not getattr(field, "editable", True):
                    raise ValidationError(
                        {field_name: f"Field '{field.name}' is not editable."}
                    )
                field_attname = getattr(field, "attname", field.name)
                is_attname_input = (
                    field_name == field_attname and field_name != field.name
                )
                if (
                    allow_self_created_by
                    and is_attname_input
                    and field.name in ("created_by", "requested_by", "user")
                    and not isinstance(value, dict)
                    and user_pk is not None
                    and value == user_pk
                    and (field.name != "user" or isinstance(user, field.related_model))
                ):
                    regular_fields[field_attname] = value
                elif (
                    tenant_fk_name is not None
                    and active_tenant_id is not None
                    and field.name == tenant_fk_name
                    and not isinstance(value, dict)
                    and str(self._coerce_pk(value)) == str(active_tenant_id)
                ):
                    regular_fields[field_attname] = self._coerce_pk(value)
                elif is_attname_input and not isinstance(value, dict):
                    mapped = (
                        {"disconnect": True}
                        if value in (None, "")
                        else {"connect": value}
                    )
                    nested_fields[field.name] = (field, mapped)
                else:
                    nested_fields[field.name] = (field, value)
            elif isinstance(field, models.ManyToManyField):
                if not getattr(field, "editable", True):
                    raise ValidationError(
                        {field_name: f"Field '{field.name}' is not editable."}
                    )
                m2m_fields[field_name] = (field, value)
            elif getattr(field, "concrete", False) and getattr(field, "editable", True):
                regular_fields[field_name] = value
            else:
                raise ValidationError(
                    {
                        field_name: (
                            f"Field '{field_name}' cannot be assigned directly on {model.__name__}."
                        )
                    }
                )

        return regular_fields, nested_fields, m2m_fields, reverse_fields

    def _ensure_operation_access(
        self,
        model: type[models.Model],
        operation: str,
        info: Optional[graphene.ResolveInfo],
        instance: Optional[models.Model] = None,
    ) -> None:
        if info is None:
            return
        graphql_meta = get_model_graphql_meta(model)
        self._enforce_model_permission(info, model, operation, graphql_meta)
        graphql_meta.ensure_operation_access(operation, info=info, instance=instance)

    def _has_operation_guard(self, graphql_meta, operation: str) -> bool:
        guards = getattr(graphql_meta, "_operation_guards", None) or {}
        return operation in guards or "*" in guards

    def _build_model_permission_name(
        self, model: type[models.Model], codename: str
    ) -> str:
        return f"{model._meta.app_label}.{codename}_{model._meta.model_name}"

    def _normalize_permission_operation(self, operation: str) -> str:
        normalized = str(operation or "").strip().lower()
        return normalized[5:] if normalized.startswith("bulk_") else normalized

    def _get_permission_codename(self, operation: str) -> Optional[str]:
        normalized = self._normalize_permission_operation(operation)
        mapping = getattr(self.mutation_settings, "model_permission_codenames", None)
        if isinstance(mapping, dict):
            codename = mapping.get(operation) or mapping.get(normalized)
            if codename:
                return str(codename).strip() or None
        return None

    def _enforce_model_permission(
        self,
        info: graphene.ResolveInfo,
        model: type[models.Model],
        operation: str,
        graphql_meta=None,
    ) -> None:
        from graphql import GraphQLError

        if not getattr(
            self.authorization_manager.settings, "enable_authorization", True
        ):
            return
        if not getattr(self.mutation_settings, "require_model_permissions", True):
            return
        normalized = self._normalize_permission_operation(operation)
        if graphql_meta is not None:
            if self._has_operation_guard(graphql_meta, operation):
                return
            if normalized and self._has_operation_guard(graphql_meta, normalized):
                return
        user = getattr(getattr(info, "context", None), "user", None)
        if not user or not getattr(user, "is_authenticated", False):
            raise GraphQLError("Authentication required")
        codename = self._get_permission_codename(operation)
        if not codename:
            return
        perm_name = self._build_model_permission_name(model, codename)
        has_perm = getattr(user, "has_perm", None)
        if not callable(has_perm) or not has_perm(perm_name):
            raise GraphQLError(f"Permission required: {perm_name}")

    def _save_instance(self, instance: models.Model) -> None:
        instance.full_clean()
        instance.save()

    def _apply_tenant_scope(
        self,
        queryset: models.QuerySet,
        info: Optional[graphene.ResolveInfo],
        model: type[models.Model],
        *,
        operation: str = "read",
    ) -> models.QuerySet:
        try:
            from ...extensions.multitenancy import apply_tenant_queryset
        except Exception:
            return queryset
        return apply_tenant_queryset(
            queryset, info, model, schema_name=self.schema_name, operation=operation
        )

    def _apply_tenant_input(
        self,
        input_data: dict[str, Any],
        info: Optional[graphene.ResolveInfo],
        model: type[models.Model],
        *,
        operation: str = "create",
    ) -> dict[str, Any]:
        try:
            from ...extensions.multitenancy import apply_tenant_to_input
        except Exception:
            return input_data
        return apply_tenant_to_input(
            input_data, info, model, schema_name=self.schema_name, operation=operation
        )

    def _enforce_tenant_access(
        self,
        instance: models.Model,
        info: Optional[graphene.ResolveInfo],
        model: type[models.Model],
        *,
        operation: str = "read",
    ) -> None:
        try:
            from ...extensions.multitenancy import ensure_tenant_access
        except Exception:
            return
        ensure_tenant_access(
            instance, info, model, schema_name=self.schema_name, operation=operation
        )

    def _get_tenant_queryset(
        self,
        model: type[models.Model],
        info: Optional[graphene.ResolveInfo],
        *,
        operation: str = "read",
    ) -> models.QuerySet:
        return self._apply_tenant_scope(
            model.objects.all(), info, model, operation=operation
        )

    def _has_nested_payload(self, value: Any) -> bool:
        if isinstance(value, dict):
            return any(
                k in value for k in ("create", "update", "connect", "disconnect", "set")
            )
        return False

    def _extract_unique_constraint_fields(
        self, model: type[models.Model], error: Exception
    ) -> list[str]:
        msg = str(error)
        fields = []
        m = re.search(r"UNIQUE constraint failed: ([\w\., ]+)", msg)
        if m:
            for col in (p.strip() for p in m.group(1).split(",")):
                col_name = col.split(".")[-1]
                fields.append(self._map_column_to_field(model, col_name) or col_name)
        if not fields:
            m2 = re.search(r"Key \(([^\)]+)\)=\(([^\)]+)\) already exists", msg)
            if m2:
                for col_name in (c.strip() for c in m2.group(1).split(",")):
                    fields.append(
                        self._map_column_to_field(model, col_name) or col_name
                    )
        return fields

    def _map_column_to_field(
        self, model: type[models.Model], column: str
    ) -> Optional[str]:
        try:
            for f in model._meta.get_fields():
                if hasattr(f, "column") and f.column == column:
                    return f.name
        except Exception:
            pass
        return None

    def _get_field_verbose_name(
        self, model: type[models.Model], field_name: str
    ) -> Optional[str]:
        try:
            field = model._meta.get_field(field_name)
            label = getattr(field, "verbose_name", None)
            return str(label) if label else None
        except Exception:
            return None

    def _get_reverse_relations(self, model: type[models.Model]) -> dict[str, Any]:
        reverse_relations = {}
        if hasattr(model._meta, "related_objects"):
            for rel in model._meta.related_objects:
                accessor = getattr(rel, "get_accessor_name", lambda: None)()
                if accessor is None:
                    accessor = (
                        rel.related_name or f"{rel.related_model._meta.model_name}_set"
                    )
                if self._should_include_reverse_field(rel):
                    reverse_relations[accessor] = rel
        elif hasattr(model._meta, "get_fields"):
            try:
                for field in model._meta.get_fields():
                    if hasattr(field, "related_model") and hasattr(
                        field, "get_accessor_name"
                    ):
                        if self._should_include_reverse_field(field):
                            reverse_relations[field.get_accessor_name()] = field
            except AttributeError:
                pass
        return reverse_relations

    def _should_include_reverse_field(self, rel) -> bool:
        if (
            hasattr(rel, "through")
            and rel.through
            and not rel.through._meta.auto_created
        ):
            return False
        if hasattr(rel, "hidden") and rel.hidden:
            return False
        if hasattr(rel, "related_model") and rel.related_model._meta.abstract:
            return False
        return True

    def process_relation_input(self, input_data: dict[str, Any]) -> dict[str, Any]:
        return input_data

    def _coerce_pk(self, value: Any) -> Any:
        if isinstance(value, str) and value.isdigit():
            try:
                return int(value)
            except (TypeError, ValueError):
                pass
        return value

    def _raise_related_object_not_found(
        self,
        field_name: str,
        related_model: type[models.Model],
        pk: Any,
    ) -> None:
        raise ValidationError(
            {field_name: (f"{related_model.__name__} with id '{pk}' does not exist.")}
        )

    def _resolve_related_instance(
        self,
        *,
        field_name: str,
        related_model: type[models.Model],
        pk: Any,
        info: Optional[graphene.ResolveInfo],
        operation: str,
    ) -> models.Model:
        try:
            instance = self._get_tenant_queryset(
                related_model,
                info,
                operation=operation,
            ).get(pk=pk)
        except (related_model.DoesNotExist, TypeError, ValueError):
            self._raise_related_object_not_found(field_name, related_model, pk)

        self._ensure_operation_access(
            related_model,
            operation,
            info,
            instance=instance,
        )
        self._enforce_tenant_access(
            instance,
            info,
            related_model,
            operation=operation,
        )
        return instance

    def _resolve_related_instances(
        self, *, field_name, related_model, pks, info, operation
    ):
        """Batch preflight reads while retaining ordered, per-object access checks."""
        pks = list(pks)
        if not pks:
            return []

        def individually():
            return [
                self._resolve_related_instance(
                    field_name=field_name,
                    related_model=related_model,
                    pk=pk,
                    info=info,
                    operation=operation,
                )
                for pk in pks
            ]

        # Preserve custom lookup overrides and independent duplicate instances.
        if (
            getattr(self._resolve_related_instance, "__func__", None)
            is not NestedOperationHandlerBase._resolve_related_instance
        ):
            return individually()
        try:
            keys = [related_model._meta.pk.to_python(pk) for pk in pks]
            if len(set(keys)) != len(keys):
                return individually()
        except (TypeError, ValueError, ValidationError):
            return individually()
        found = self._get_tenant_queryset(
            related_model, info, operation=operation
        ).in_bulk(keys)
        instances = []
        for raw_pk, key in zip(pks, keys):
            instance = found.get(key)
            if instance is None:
                self._raise_related_object_not_found(field_name, related_model, raw_pk)
            self._ensure_operation_access(
                related_model, operation, info, instance=instance
            )
            self._enforce_tenant_access(
                instance, info, related_model, operation=operation
            )
            instances.append(instance)
        return instances

    def _assert_reverse_relation_nullable(
        self,
        *,
        field_name: str,
        related_model: type[models.Model],
        remote_field_name: str,
        action: str,
        nullable: bool,
    ) -> None:
        if nullable:
            return
        raise ValidationError(
            {
                field_name: (
                    f"Cannot apply '{action}' on reverse relation '{field_name}' "
                    f"because '{related_model.__name__}.{remote_field_name}' is "
                    "non-nullable."
                )
            }
        )

    def _handle_integrity_error(
        self,
        model: type[models.Model],
        error: Exception,
        operation: str = "create",
    ) -> None:
        error_msg = str(error)
        match = re.search(
            r'null value in column "(\w+)".*violates not-null constraint', error_msg
        )
        if match:
            col = match.group(1)
            field_name = self._map_column_to_field(model, col) or col
            label = self._get_field_verbose_name(model, field_name) or field_name
            raise ValidationError(
                {field_name: f"Le champ '{label}' ne peut pas etre nul."}
            )

        fields = self._extract_unique_constraint_fields(model, error)
        if fields:
            errors = {}
            for f in fields:
                label = self._get_field_verbose_name(model, f) or f
                errors[f] = (
                    f"Doublon detecte: la valeur du champ '{label}' existe deja."
                )
            raise ValidationError(errors)

        msg = f"Echec de la {'creation' if operation == 'create' else 'mise a jour'} de {model.__name__} : {error}"
        raise ValidationError(msg)

    # --- Unified Operation Handlers ---

    def _related_model(
        self, model: type[models.Model], field_name: str
    ) -> type[models.Model]:
        relation = self._get_reverse_relations(model).get(field_name)
        return (relation or model._meta.get_field(field_name)).related_model

    def handle_connect(self, instance, field_name, data, info, is_m2m, is_reverse):
        """Handle 'connect' operation."""
        model = type(instance)
        if is_m2m:
            related_model = self._related_model(model, field_name)
            manager = getattr(instance, field_name)
            ids = data if isinstance(data, list) else [data]
            pks = [self._coerce_pk(item) for item in ids]
            objs = self._resolve_related_instances(
                field_name=field_name,
                related_model=related_model,
                pks=pks,
                info=info,
                operation="retrieve",
            )
            if objs:
                manager.add(*objs)
        elif is_reverse:
            # Reverse relation (OneToMany): set FK on related objects
            rel = self._get_reverse_relations(model).get(field_name)
            if not rel:
                return
            related_model = rel.related_model
            remote_field_name = rel.field.name
            ids = data if isinstance(data, list) else [data]
            pks = [self._coerce_pk(item) for item in ids]
            objs = self._resolve_related_instances(
                field_name=field_name,
                related_model=related_model,
                pks=pks,
                info=info,
                operation="update",
            )
            target_parent_id = getattr(
                instance, rel.field.target_field.attname, instance.pk
            )
            for obj in objs:
                current_parent_id = getattr(obj, rel.field.attname, None)
                if (
                    current_parent_id is not None
                    and current_parent_id != target_parent_id
                ):
                    graphql_meta = get_model_graphql_meta(model)
                    rel_cfg = (
                        graphql_meta.get_relation_config(field_name)
                        if graphql_meta is not None
                        else None
                    )
                    connect_cfg = getattr(rel_cfg, "connect", None)
                    if not getattr(connect_cfg, "allow_reparent", True):
                        raise PermissionDenied(
                            f"Cannot re-parent {related_model.__name__} '{obj.pk}' via '{field_name}'."
                        )
                setattr(obj, remote_field_name, instance)
                self._save_instance(obj)
        else:
            # Singular FK/O2O: set the related object
            field = model._meta.get_field(field_name)
            pk = self._coerce_pk(data)
            obj = self._resolve_related_instance(
                field_name=field_name,
                related_model=field.related_model,
                pk=pk,
                info=info,
                operation="retrieve",
            )
            setattr(instance, field_name, obj)
            self._save_instance(instance)

    def handle_disconnect(self, instance, field_name, data, info, is_m2m, is_reverse):
        """Handle 'disconnect' operation."""
        model = type(instance)
        if is_m2m:
            related_model = self._related_model(model, field_name)
            manager = getattr(instance, field_name)
            ids = data if isinstance(data, list) else [data]
            pks = [self._coerce_pk(item) for item in ids]
            objs = self._resolve_related_instances(
                field_name=field_name,
                related_model=related_model,
                pks=pks,
                info=info,
                operation="retrieve",
            )
            if objs:
                manager.remove(*objs)
        elif is_reverse:
            rel = self._get_reverse_relations(model).get(field_name)
            if not rel:
                return
            related_model = rel.related_model
            remote_field_name = rel.field.name
            self._assert_reverse_relation_nullable(
                field_name=field_name,
                related_model=related_model,
                remote_field_name=remote_field_name,
                action="disconnect",
                nullable=bool(rel.field.null),
            )
            ids = data if isinstance(data, list) else [data]
            pks = [self._coerce_pk(item) for item in ids]
            objs = self._resolve_related_instances(
                field_name=field_name,
                related_model=related_model,
                pks=pks,
                info=info,
                operation="update",
            )
            expected_parent_id = getattr(instance, rel.field.target_field.attname)
            for raw_pk, obj in zip(pks, objs):
                if getattr(obj, rel.field.attname) != expected_parent_id:
                    # Belongs to another parent: not this update's to detach.
                    self._raise_related_object_not_found(field_name, related_model, raw_pk)
                setattr(obj, remote_field_name, None)
                self._save_instance(obj)
        else:
            # Singular FK/O2O: set field to None (disconnect)
            # data could be boolean True or an ID to verify
            setattr(instance, field_name, None)
            self._save_instance(instance)

    @transaction.atomic
    def handle_set(self, instance, field_name, data, info, is_m2m, is_reverse):
        """Handle 'set' operation (replace all)."""
        model = type(instance)
        if is_m2m:
            related_model = self._related_model(model, field_name)
            manager = getattr(instance, field_name)
            ids = data if isinstance(data, list) else [data]
            objs = self._resolve_related_instances(
                field_name=field_name,
                related_model=related_model,
                pks=[self._coerce_pk(item) for item in ids],
                info=info,
                operation="retrieve",
            )
            manager.set(objs)
        elif is_reverse:
            rel = self._get_reverse_relations(model).get(field_name)
            if not rel:
                return
            related_model = rel.related_model
            remote_field_name = rel.field.name
            manager = getattr(instance, field_name)
            ids = data if isinstance(data, list) else [data]
            target_ids = {
                self._coerce_pk(item)
                for item in ids
                if self._coerce_pk(item) not in (None, "")
            }
            existing_ids = set(manager.all().values_list("pk", flat=True))
            to_disconnect_ids = existing_ids - target_ids

            # Reverse FK "set" can only detach rows by nulling the FK.
            # For non-nullable FKs, fail early with an explicit relation error.
            if to_disconnect_ids:
                self._assert_reverse_relation_nullable(
                    field_name=field_name,
                    related_model=related_model,
                    remote_field_name=remote_field_name,
                    action="set",
                    nullable=bool(rel.field.null),
                )

            removed = self._resolve_related_instances(
                field_name=field_name,
                related_model=related_model,
                pks=to_disconnect_ids,
                info=info,
                operation="update",
            )
            targets = self._resolve_related_instances(
                field_name=field_name,
                related_model=related_model,
                pks=[
                    self._coerce_pk(item)
                    for item in ids
                    if self._coerce_pk(item) not in (None, "")
                ],
                info=info,
                operation="update",
            )
            for obj in removed:
                setattr(obj, remote_field_name, None)
                self._save_instance(obj)
            for obj in targets:
                setattr(obj, remote_field_name, instance)
                self._save_instance(obj)
        else:
            # Singular FK/O2O: 'set' is same as 'connect' for singular
            self.handle_connect(
                instance, field_name, data, info, is_m2m=False, is_reverse=False
            )

    def handle_create(self, instance, field_name, data, info, is_m2m, is_reverse):
        """Handle 'create' operation."""
        model = type(instance)
        if is_m2m:
            related_model = self._related_model(model, field_name)
            manager = getattr(instance, field_name)
            items = data if isinstance(data, list) else [data]
            for item_data in items:
                # self.handle_nested_create is available via Mixin
                obj = self.handle_nested_create(
                    related_model, item_data, info=info
                )
                manager.add(obj)
        elif is_reverse:
            rel = self._get_reverse_relations(model).get(field_name)
            if not rel:
                return
            related_model = rel.related_model
            remote_field_name = rel.field.name
            items = data if isinstance(data, list) else [data]
            for item_data in items:
                child_payload = (
                    dict(item_data) if isinstance(item_data, dict) else item_data
                )
                self.handle_nested_create(
                    related_model,
                    child_payload,
                    parent_instance=instance,
                    parent_field=remote_field_name,
                    info=info,
                )
        else:
            # Singular FK/O2O: create a new object and set it
            field = model._meta.get_field(field_name)
            obj = self.handle_nested_create(field.related_model, data, info=info)
            setattr(instance, field_name, obj)
            self._save_instance(instance)

    def handle_update(self, instance, field_name, data, info, is_m2m, is_reverse):
        """Handle 'update' operation."""
        model = type(instance)
        # Update usually implies: find object (by ID in data?) and update it.
        # Unified input for update is usually: { where: {id: ...}, data: {...} } or just {id: ..., ...}
        if is_m2m:
            related_model = self._related_model(model, field_name)
            items = data if isinstance(data, list) else [data]
            for item_data in items:
                if "id" in item_data:
                    pk = self._coerce_pk(item_data["id"])
                    obj = self._resolve_related_instance(
                        field_name=field_name,
                        related_model=related_model,
                        pk=pk,
                        info=info,
                        operation="retrieve",
                    )
                    if not getattr(instance, field_name).filter(pk=obj.pk).exists():
                        raise PermissionDenied(
                            f"{related_model.__name__} '{obj.pk}' is not attached to '{field_name}'."
                        )
                    self.handle_nested_update(
                        related_model, item_data, obj, info=info
                    )
        elif is_reverse:
            rel = self._get_reverse_relations(model).get(field_name)
            if not rel:
                return
            related_model = rel.related_model
            items = data if isinstance(data, list) else [data]
            target_parent_id = getattr(
                instance, rel.field.target_field.attname, instance.pk
            )
            for item_data in items:
                if "id" in item_data:
                    pk = self._coerce_pk(item_data["id"])
                    obj = self._resolve_related_instance(
                        field_name=field_name,
                        related_model=related_model,
                        pk=pk,
                        info=info,
                        operation="retrieve",
                    )
                    if getattr(obj, rel.field.attname, None) != target_parent_id:
                        raise PermissionDenied(
                            f"{related_model.__name__} '{obj.pk}' does not belong to parent '{field_name}'."
                        )
                    self.handle_nested_update(related_model, item_data, obj, info=info)
        else:
            # Singular FK/O2O: update the linked object (or specified by id)
            field = model._meta.get_field(field_name)
            if "id" in data:
                pk = self._coerce_pk(data["id"])
                obj = self._resolve_related_instance(
                    field_name=field_name,
                    related_model=field.related_model,
                    pk=pk,
                    info=info,
                    operation="retrieve",
                )
                if getattr(instance, field.attname, None) != obj.pk:
                    raise PermissionDenied(
                        f"{field.related_model.__name__} '{obj.pk}' is not attached to '{field_name}'."
                    )
                updated = self.handle_nested_update(
                    field.related_model, data, obj, info=info
                )
                setattr(instance, field_name, updated)
                self._save_instance(instance)
            else:
                # Update currently linked object
                current = getattr(instance, field_name)
                if current:
                    self.handle_nested_update(
                        field.related_model, data, current, info=info
                    )


from .create import NestedCreateMixin
from .update import NestedUpdateMixin
from .delete import NestedDeleteMixin


class NestedOperationHandler(
    NestedCreateMixin, NestedUpdateMixin, NestedDeleteMixin, NestedOperationHandlerBase
):
    """
    Handles complex nested operations for GraphQL mutations including
    nested creates, updates, and cascade operations with proper validation.
    """

    pass
