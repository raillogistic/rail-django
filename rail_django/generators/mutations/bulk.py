"""
Bulk mutation builders.
"""

from typing import Any, Dict, List, Type

import graphene
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, models, transaction

from ...core.exceptions import GraphQLAutoError
from ...core.meta import get_model_graphql_meta
from ..pipeline.steps.permissions import check_abac_permission
from ..pipeline.utils import (
    auto_populate_created_by,
    decode_global_id,
    filter_read_only_fields,
    normalize_enum_inputs,
    process_relation_operations,
)
from .errors import (
    MutationError,
    build_graphql_auto_errors,
    build_integrity_errors,
    build_mutation_error,
    build_validation_errors,
)
from .exceptions import MutationError as MutationException
from .limits import _get_nested_validation_limits, _validate_nested_limits
from .utils import (
    _resolve_mutation_output,
    check_bulk_size_limit,
    sanitize_error_message,
)
from .methods import _wrap_with_audit


def _resolve_lookup_id(value: Any) -> Any:
    _, decoded_id = decode_global_id(str(value))
    return decoded_id


def _prepare_input(
    input_data: dict[str, Any], model: type[models.Model], graphql_meta: Any
) -> dict[str, Any]:
    """Same clean-up as the single-object pipeline."""
    input_data = normalize_enum_inputs(input_data, model)
    input_data = process_relation_operations(input_data, model)
    return filter_read_only_fields(input_data, graphql_meta, model)


def _enforce_bulk_abac(
    info: graphene.ResolveInfo,
    model: type[models.Model],
    operation: str,
    *,
    instance: Any = None,
    schema_name: str | None = None,
) -> None:
    context = getattr(info, "context", None)
    user = getattr(context, "user", None)
    codename_prefix = operation.replace("bulk_", "")
    codename = {"create": "add", "update": "change", "delete": "delete"}.get(
        codename_prefix, codename_prefix
    )
    perm_name = f"{model._meta.app_label}.{codename}_{model._meta.model_name}"
    denial = check_abac_permission(
        user,
        model,
        perm_name,
        operation,
        instance=instance,
        request=context,
        info=info,
        schema_name=schema_name,
    )
    if denial:
        raise PermissionDenied(denial)


def generate_bulk_create_mutation(
    self, model: type[models.Model]
) -> type[graphene.Mutation]:
    """
    Generates a mutation for creating multiple model instances in bulk.
    """
    model_type = self.type_generator.generate_object_type(model)
    input_type = self.type_generator.generate_input_type(
        model, mutation_type="create"
    )
    model_name = model.__name__
    graphql_meta = get_model_graphql_meta(model)

    class BulkCreateMutation(graphene.Mutation):
        model_class = model

        class Arguments:
            inputs = graphene.List(input_type, required=True)

        # Standardized return type
        ok = graphene.Boolean()
        objects = graphene.List(model_type, resolver=_resolve_mutation_output)
        errors = graphene.List(MutationError)

        @classmethod
        @transaction.atomic
        def mutate(
            cls, root: Any, info: graphene.ResolveInfo, inputs: list[dict[str, Any]]
        ) -> "BulkCreateMutation":
            try:
                check_bulk_size_limit(
                    inputs, getattr(self.settings, "bulk_batch_size", None)
                )
                self._enforce_model_permission(
                    info, model, "bulk_create", graphql_meta
                )
                graphql_meta.ensure_operation_access("create", info=info)
                graphql_meta.ensure_operation_access("bulk_create", info=info)
                _enforce_bulk_abac(
                    info,
                    model,
                    "bulk_create",
                    schema_name=getattr(self, "schema_name", None),
                )

                limits = _get_nested_validation_limits(info, self.nested_handler)
                user = getattr(getattr(info, "context", None), "user", None)

                def _perform_create(info, payload):
                    return self.nested_handler.handle_nested_create(
                        model, payload, info=info
                    )

                audited_create = _wrap_with_audit(model, "create", _perform_create)
                instances = []
                for input_data in inputs:
                    input_data = _prepare_input(input_data, model, graphql_meta)
                    input_data = auto_populate_created_by(input_data, model, user)
                    input_data = self._apply_tenant_input(
                        input_data, info, model, operation="create"
                    )
                    input_data = self.input_validator.validate_and_sanitize(
                        model.__name__, input_data
                    )
                    limit_errors = _validate_nested_limits(input_data, limits)
                    if limit_errors:
                        transaction.set_rollback(True)
                        return cls(ok=False, objects=[], errors=limit_errors)
                    instance = audited_create(info, input_data)
                    instances.append(instance)

                return cls(ok=True, objects=instances, errors=[])

            except MutationException as exc:
                transaction.set_rollback(True)
                return cls(
                    ok=False,
                    objects=[],
                    errors=[
                        build_mutation_error(
                            message=str(exc),
                            field=getattr(exc, "field", None),
                            code=getattr(exc, "code", None),
                        )
                    ],
                )
            except PermissionDenied as exc:
                transaction.set_rollback(True)
                return cls(
                    ok=False,
                    objects=[],
                    errors=[build_mutation_error(message=str(exc), code="PERMISSION_DENIED")],
                )

            except ValidationError as e:
                transaction.set_rollback(True)
                return cls(
                    ok=False,
                    objects=[],
                    errors=build_validation_errors(e),
                )
            except GraphQLAutoError as exc:
                transaction.set_rollback(True)
                return cls(
                    ok=False,
                    objects=[],
                    errors=build_graphql_auto_errors(exc),
                )
            except IntegrityError as e:
                transaction.set_rollback(True)
                return cls(
                    ok=False,
                    objects=[],
                    errors=build_integrity_errors(model, e),
                )
            except Exception as e:
                transaction.set_rollback(True)
                error_objects = [
                    MutationError(
                        field=None,
                        message=sanitize_error_message(e, "bulk create", model_name),
                    )
                ]
                return cls(ok=False, objects=[], errors=error_objects)

    return type(
        f"BulkCreate{model_name}",
        (BulkCreateMutation,),
        {"__doc__": f"Create multiple {model_name} instances"},
    )


def generate_bulk_update_mutation(
    self, model: type[models.Model]
) -> type[graphene.Mutation]:
    """
    Generates a mutation for updating multiple model instances in bulk.
    """
    model_type = self.type_generator.generate_object_type(model)
    input_type = self.type_generator.generate_input_type(
        model, partial=True, mutation_type="update"
    )
    model_name = model.__name__
    graphql_meta = get_model_graphql_meta(model)

    BulkUpdateInput = type(
        f"BulkUpdate{model_name}Input",
        (graphene.InputObjectType,),
        {
            "id": graphene.ID(required=True),
            "data": input_type(required=True),
        },
    )

    class BulkUpdateMutation(graphene.Mutation):
        model_class = model

        class Arguments:
            inputs = graphene.List(BulkUpdateInput, required=True)

        # Standardized return type
        ok = graphene.Boolean()
        objects = graphene.List(model_type, resolver=_resolve_mutation_output)
        errors = graphene.List(MutationError)

        @classmethod
        @transaction.atomic
        def mutate(
            cls, root: Any, info: graphene.ResolveInfo, inputs: list[dict[str, Any]]
        ) -> "BulkUpdateMutation":
            try:
                check_bulk_size_limit(
                    inputs, getattr(self.settings, "bulk_batch_size", None)
                )
                self._enforce_model_permission(
                    info, model, "bulk_update", graphql_meta
                )
                limits = _get_nested_validation_limits(info, self.nested_handler)

                def _perform_update(info, target, payload):
                    return self.nested_handler.handle_nested_update(
                        model, payload, target, info=info
                    )

                audited_update = _wrap_with_audit(model, "update", _perform_update)
                instances = []
                for input_data in inputs:
                    scoped = self._apply_tenant_scope(
                        model.objects.all(), info, model, operation="update"
                    )
                    pk = _resolve_lookup_id(input_data["id"])
                    instance = scoped.select_for_update().get(pk=pk)
                    graphql_meta.ensure_operation_access(
                        "bulk_update", info=info, instance=instance
                    )
                    graphql_meta.ensure_operation_access(
                        "update", info=info, instance=instance
                    )
                    _enforce_bulk_abac(
                        info,
                        model,
                        "bulk_update",
                        instance=instance,
                        schema_name=getattr(self, "schema_name", None),
                    )
                    update_data = _prepare_input(
                        input_data["data"], model, graphql_meta
                    )
                    update_data = {
                        field_name: field_value
                        for field_name, field_value in update_data.items()
                        if field_name != "id"
                    }
                    update_data = self._apply_tenant_input(
                        update_data, info, model, operation="update"
                    )
                    update_data = self.input_validator.validate_and_sanitize(
                        model.__name__, update_data
                    )
                    limit_errors = _validate_nested_limits(update_data, limits)
                    if limit_errors:
                        transaction.set_rollback(True)
                        return cls(ok=False, objects=[], errors=limit_errors)
                    instance = audited_update(info, instance, update_data)
                    instances.append(instance)

                return cls(ok=True, objects=instances, errors=[])

            except MutationException as exc:
                transaction.set_rollback(True)
                return cls(
                    ok=False,
                    objects=[],
                    errors=[
                        build_mutation_error(
                            message=str(exc),
                            field=getattr(exc, "field", None),
                            code=getattr(exc, "code", None),
                        )
                    ],
                )
            except PermissionDenied as exc:
                transaction.set_rollback(True)
                return cls(
                    ok=False,
                    objects=[],
                    errors=[build_mutation_error(message=str(exc), code="PERMISSION_DENIED")],
                )

            except model.DoesNotExist as exc:
                transaction.set_rollback(True)
                return cls(
                    ok=False,
                    objects=[],
                    errors=[
                        build_mutation_error(
                            message=f"{model_name} not found: {str(exc)}"
                        )
                    ],
                )
            except ValidationError as exc:
                transaction.set_rollback(True)
                return cls(
                    ok=False, objects=[], errors=build_validation_errors(exc)
                )
            except GraphQLAutoError as exc:
                transaction.set_rollback(True)
                return cls(
                    ok=False,
                    objects=[],
                    errors=build_graphql_auto_errors(exc),
                )
            except IntegrityError as exc:
                transaction.set_rollback(True)
                return cls(
                    ok=False,
                    objects=[],
                    errors=build_integrity_errors(model, exc),
                )
            except Exception as exc:
                transaction.set_rollback(True)
                return cls(
                    ok=False,
                    objects=[],
                    errors=[
                        build_mutation_error(
                            message=sanitize_error_message(
                                exc, "bulk update", model_name
                            )
                        )
                    ],
                )

    return type(
        f"BulkUpdate{model_name}",
        (BulkUpdateMutation,),
        {"__doc__": f"Update multiple {model_name} instances"},
    )


def generate_bulk_delete_mutation(
    self, model: type[models.Model]
) -> type[graphene.Mutation]:
    """
    Generates a mutation for deleting multiple model instances in bulk.
    """
    model_type = self.type_generator.generate_object_type(model)
    model_name = model.__name__
    graphql_meta = get_model_graphql_meta(model)

    class BulkDeleteMutation(graphene.Mutation):
        model_class = model

        class Arguments:
            ids = graphene.List(graphene.ID, required=True)

        # Standardized return type
        ok = graphene.Boolean()
        objects = graphene.List(model_type)  # Return deleted objects
        errors = graphene.List(MutationError)

        @classmethod
        @transaction.atomic
        def mutate(
            cls, root: Any, info: graphene.ResolveInfo, ids: list[str]
        ) -> "BulkDeleteMutation":
            try:
                check_bulk_size_limit(
                    ids, getattr(self.settings, "bulk_batch_size", None)
                )
                self._enforce_model_permission(
                    info, model, "bulk_delete", graphql_meta
                )
                scoped = self._apply_tenant_scope(
                    model.objects.all(), info, model, operation="delete"
                )
                unique_pairs = []
                seen_resolved_ids: set[str] = set()
                for raw_id in ids:
                    resolved_id = _resolve_lookup_id(raw_id)
                    key = str(resolved_id)
                    if key not in seen_resolved_ids:
                        seen_resolved_ids.add(key)
                        unique_pairs.append((raw_id, resolved_id))
                instances = scoped.filter(
                    pk__in=[resolved_id for _, resolved_id in unique_pairs]
                )
                if len(instances) != len(unique_pairs):
                    found_ids = set(str(instance.pk) for instance in instances)
                    missing_ids = [
                        str(raw_id)
                        for raw_id, resolved_id in unique_pairs
                        if str(resolved_id) not in found_ids
                    ]
                    return cls(
                        ok=False,
                        objects=[],
                        errors=[
                            build_mutation_error(
                                message=f"Some {model_name} instances not found: {', '.join(missing_ids)}"
                            )
                        ],
                    )

                deleted_instances = list(instances)  # Store before deletion
                for inst in deleted_instances:
                    graphql_meta.ensure_operation_access(
                        "bulk_delete", info=info, instance=inst
                    )
                    graphql_meta.ensure_operation_access(
                        "delete", info=info, instance=inst
                    )
                    _enforce_bulk_abac(
                        info,
                        model,
                        "bulk_delete",
                        instance=inst,
                        schema_name=getattr(self, "schema_name", None),
                    )

                def _perform_delete(info, target):
                    target.delete()
                    return target

                audited_delete = _wrap_with_audit(model, "delete", _perform_delete)
                for inst in deleted_instances:
                    audited_delete(info, inst)
                return cls(ok=True, objects=deleted_instances, errors=[])

            except MutationException as exc:
                transaction.set_rollback(True)
                return cls(
                    ok=False,
                    objects=[],
                    errors=[
                        build_mutation_error(
                            message=str(exc),
                            field=getattr(exc, "field", None),
                            code=getattr(exc, "code", None),
                        )
                    ],
                )
            except (GraphQLAutoError, PermissionDenied) as exc:
                transaction.set_rollback(True)
                if isinstance(exc, GraphQLAutoError):
                    return cls(
                        ok=False, objects=[], errors=build_graphql_auto_errors(exc)
                    )
                return cls(
                    ok=False,
                    objects=[],
                    errors=[build_mutation_error(message=str(exc), code="PERMISSION_DENIED")],
                )

            except model.DoesNotExist as exc:
                transaction.set_rollback(True)
                return cls(
                    ok=False, objects=[], errors=[build_mutation_error(str(exc))]
                )
            except Exception as exc:
                transaction.set_rollback(True)
                return cls(
                    ok=False,
                    objects=[],
                    errors=[
                        build_mutation_error(
                            message=sanitize_error_message(
                                exc, "bulk delete", model_name
                            )
                        )
                    ],
                )

    return type(
        f"BulkDelete{model_name}",
        (BulkDeleteMutation,),
        {"__doc__": f"Delete multiple {model_name} instances"},
    )
