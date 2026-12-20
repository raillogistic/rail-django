"""
Nested Create Operations Mixin

This module provides the mixin class for handling nested create operations
with validation and relationship management.
"""

import uuid
from typing import Any, Optional, Type

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, models

import graphene
from ...security.field_permissions.defaults import apply_restricted_field_defaults
from ..pipeline.utils import auto_populate_created_by, normalize_enum_inputs
from .operations import RelationOperationProcessor

class NestedCreateMixin:
    """
    Mixin class providing nested create operation functionality.

    This mixin handles:
    - Creating model instances with nested relationships
    - Foreign key relationship creation and linking
    - Reverse relationship handling
    - Many-to-many relationship setup
    """

    def handle_nested_create(
        self,
        model: type[models.Model],
        input_data: dict[str, Any],
        parent_instance: Optional[models.Model] = None,
        info: Optional[graphene.ResolveInfo] = None,
        *,
        parent_field: Optional[str] = None,
    ) -> models.Model:
        """
        Handles nested create operations with validation and relationship management.

        Args:
            model: Django model class to create
            input_data: Input data containing nested relationships
            parent_instance: Parent model instance if this is a nested create
            info: GraphQL resolve info for context

        Returns:
            Created model instance

        Raises:
            ValidationError: If validation fails or circular references detected
        """
        try:
            self._ensure_operation_access(model, "create", info)
            user = getattr(getattr(info, "context", None), "user", None)
            # First, process nested_ prefixed fields (now Unified Input pass-through)
            processed_input = self.process_relation_input(input_data)
            processed_input = normalize_enum_inputs(processed_input, model)
            if getattr(self, "input_validator", None) is not None:
                processed_input = self.input_validator.validate_and_sanitize(
                    model.__name__, processed_input
                )
            processed_input = self._apply_tenant_input(
                processed_input, info, model, operation="create"
            )

            regular_fields, nested_fields, m2m_fields, reverse_fields = (
                self._categorize_input_fields(
                    model,
                    processed_input,
                    info=info,
                    user=user,
                    allow_self_created_by=True,
                    parent_field=parent_field,
                )
            )
            if parent_instance is not None and parent_field:
                regular_fields[parent_field] = parent_instance

            # Handle foreign key relationships first
            self._handle_create_foreign_keys(
                model, nested_fields, regular_fields, info
            )
            if user is not None:
                if (
                    "created_by" not in regular_fields
                    and "created_by" not in nested_fields
                    and "requested_by" not in regular_fields
                    and "requested_by" not in nested_fields
                ):
                    regular_fields = auto_populate_created_by(
                        regular_fields, model, user=user
                    )
                regular_fields = apply_restricted_field_defaults(
                    regular_fields, model, user=user
                )

            # Create the main instance
            instance = model(**regular_fields)
            self._save_instance(instance)

            # Handle relations using Processor
            processor = RelationOperationProcessor(self)

            # Handle reverse relationships
            for field_name, (rel, value) in reverse_fields.items():
                if value:
                    processor.process_relation(
                        instance, field_name, value, info, is_reverse=True
                    )

            # Handle many-to-many relationships
            for field_name, (field, value) in m2m_fields.items():
                if value:
                    processor.process_relation(
                        instance, field_name, value, info, is_m2m=True
                    )

            return instance

        except (ValidationError, PermissionDenied):
            raise
        except IntegrityError as e:
            self._handle_integrity_error(model, e, operation="create")

    def _handle_create_foreign_keys(
        self,
        model: type[models.Model],
        nested_fields: dict[str, tuple],
        regular_fields: dict[str, Any],
        info: Optional[graphene.ResolveInfo],
    ) -> None:
        """Handle foreign key relationships during create (Unified Input)."""
        for field_name, (field, value) in nested_fields.items():
            if value is None:
                continue
                
            if not isinstance(value, dict):
                continue
                 
            if "connect" in value:
                self._assert_relation_operation_allowed(
                    model, field_name, "connect", info=info
                )
                pk_value = self._coerce_pk(value["connect"])
                try:
                    related_queryset = self._get_tenant_queryset(
                        field.related_model, info, operation="retrieve"
                    )
                    related_instance = related_queryset.get(pk=pk_value)
                    self._ensure_operation_access(
                        field.related_model,
                        "retrieve",
                        info,
                        instance=related_instance,
                    )
                    regular_fields[field_name] = related_instance
                except field.related_model.DoesNotExist:
                    raise ValidationError(
                        {
                            field_name: f"{field.related_model.__name__} with id '{pk_value}' does not exist."
                        }
                    )
            elif "create" in value:
                self._assert_relation_operation_allowed(
                    model, field_name, "create", info=info
                )
                create_data = value["create"]
                related_instance = self.handle_nested_create(
                    field.related_model, create_data, info=info
                )
                regular_fields[field_name] = related_instance
            elif "update" in value:
                self._assert_relation_operation_allowed(
                    model, field_name, "update", info=info
                )
                # Update existing and link
                update_payload = value["update"]
                if "id" not in update_payload:
                    continue  # Cannot identify object to update
                pk_value = self._coerce_pk(update_payload["id"])
                try:
                    related_queryset = self._get_tenant_queryset(
                        field.related_model, info, operation="retrieve"
                    )
                    related_instance = related_queryset.get(pk=pk_value)
                    updated_instance = self.handle_nested_update(
                        field.related_model, update_payload, related_instance, info=info
                    )
                    regular_fields[field_name] = updated_instance
                except field.related_model.DoesNotExist:
                    raise ValidationError(
                        {field_name: "Object not found for update."}
                    )
            elif "disconnect" in value:
                self._assert_relation_operation_allowed(
                    model, field_name, "disconnect", info=info
                )
                regular_fields[field_name] = None
            elif "set" in value:
                self._assert_relation_operation_allowed(
                    model, field_name, "set", info=info
                )
                set_value = value.get("set")
                if set_value in (None, ""):
                    regular_fields[field_name] = None
                    continue
                pk_value = self._coerce_pk(set_value)
                try:
                    related_queryset = self._get_tenant_queryset(
                        field.related_model, info, operation="retrieve"
                    )
                    related_instance = related_queryset.get(pk=pk_value)
                    self._ensure_operation_access(
                        field.related_model,
                        "retrieve",
                        info,
                        instance=related_instance,
                    )
                    regular_fields[field_name] = related_instance
                except field.related_model.DoesNotExist:
                    raise ValidationError(
                        {
                            field_name: f"{field.related_model.__name__} with id '{pk_value}' does not exist."
                        }
                    )
