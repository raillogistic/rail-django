"""
Bulk mutation builders.
"""

from typing import Any, Dict, List, Type

import graphene
from django.core.exceptions import ValidationError
from django.db import IntegrityError, models, transaction

from ...core.exceptions import GraphQLAutoError
from ...core.meta import get_model_graphql_meta
from ..pipeline.utils import (
    decode_global_id,
    filter_read_only_fields,
    lock_row,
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
from .utils import sanitize_error_message, _resolve_mutation_output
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
                self._enforce_model_permission(
                    info, model, "bulk_create", graphql_meta
                )
                graphql_meta.ensure_operation_access("create", info=info)
                graphql_meta.ensure_operation_access("bulk_create", info=info)

                def _perform_create(info, payload):
                    return self.nested_handler.handle_nested_create(
                        model, payload, info=info
                    )

                audited_create = _wrap_with_audit(model, "create", _perform_create)
                instances = []
                for input_data in inputs:
                    input_data = _prepare_input(input_data, model, graphql_meta)
                    input_data = self._apply_tenant_input(
                        input_data, info, model, operation="create"
                    )
                    input_data = self.input_validator.validate_and_sanitize(
                        model.__name__, input_data
                    )
                    instance = audited_create(info, input_data)
                    instances.append(instance)

                return cls(ok=True, objects=instances, errors=[])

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
                self._enforce_model_permission(
                    info, model, "bulk_update", graphql_meta
                )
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
                    lock_row(model, pk)
                    instance = scoped.get(pk=pk)
                    graphql_meta.ensure_operation_access(
                        "bulk_update", info=info, instance=instance
                    )
                    graphql_meta.ensure_operation_access(
                        "update", info=info, instance=instance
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
                    instance = audited_update(info, instance, update_data)
                    instances.append(instance)

                return cls(ok=True, objects=instances, errors=[])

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
                self._enforce_model_permission(
                    info, model, "bulk_delete", graphql_meta
                )
                scoped = self._apply_tenant_scope(
                    model.objects.all(), info, model, operation="delete"
                )
                normalized_ids = [
                    (raw_id, _resolve_lookup_id(raw_id))
                    for raw_id in ids
                ]
                instances = scoped.filter(
                    pk__in=[resolved_id for _, resolved_id in normalized_ids]
                )
                if len(instances) != len(ids):
                    found_ids = set(str(instance.pk) for instance in instances)
                    missing_ids = [
                        str(raw_id)
                        for raw_id, resolved_id in normalized_ids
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

                def _perform_delete(info, target):
                    target.delete()
                    return target

                audited_delete = _wrap_with_audit(model, "delete", _perform_delete)
                for inst in deleted_instances:
                    audited_delete(info, inst)
                return cls(ok=True, objects=deleted_instances, errors=[])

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
