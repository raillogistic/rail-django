"""
Nested Delete Operations Mixin

This module provides the mixin class validating nested operation payloads.
"""

from typing import Any, Optional, Type

from django.core.exceptions import ValidationError
from django.db import models


class NestedDeleteMixin:
    """
    Mixin class providing nested payload validation.

    This mixin handles:
    - Nested data validation
    - Field value validation
    """

    def validate_nested_data(
        self,
        model: type[models.Model],
        input_data: dict[str, Any],
        operation: str = "create",
    ) -> list[str]:
        """
        Validates nested input data before processing.

        Args:
            model: Django model class
            input_data: Input data to validate
            operation: Operation type ('create' or 'update')

        Returns:
            List of validation error messages
        """
        errors = []

        try:
            # Validate required fields for create operations
            if operation == "create":
                required_fields = [
                    field.name
                    for field in model._meta.get_fields()
                    if (
                        hasattr(field, "name")
                        and hasattr(field, "null")
                        and not field.null
                        and not getattr(field, "blank", False)
                        and not getattr(field, "primary_key", False)
                        and not getattr(field, "auto_created", False)
                        and not getattr(field, "many_to_many", False)
                        and not getattr(field, "one_to_many", False)
                        and field.name != "created_by"
                        and not (
                            callable(getattr(field, "has_default", None))
                            and field.has_default()
                        )
                        and not getattr(field, "auto_now", False)
                        and not getattr(field, "auto_now_add", False)
                    )
                ]

                for required_field in required_fields:
                    field_obj = model._meta.get_field(required_field)
                    attname = getattr(field_obj, "attname", required_field)
                    if required_field not in input_data and attname not in input_data:
                        errors.append(f"Required field '{required_field}' is missing")

            # Validate field types and constraints
            for field_name, value in input_data.items():
                try:
                    field = model._meta.get_field(field_name)
                    field_errors = self._validate_relation_payload(
                        field_name,
                        field,
                        value,
                    )
                    if not field_errors:
                        field_errors = self._validate_field_value(field, value)
                    errors.extend(field_errors)
                except Exception:
                    continue  # Skip non-model fields

            return errors

        except Exception as e:
            return [f"Validation error: {str(e)}"]

    def _validate_relation_payload(
        self,
        field_name: str,
        field: models.Field,
        value: Any,
    ) -> list[str]:
        if not getattr(field, "is_relation", False):
            return []
        if not isinstance(value, dict):
            return []

        related_model = getattr(field, "related_model", None)
        if related_model is None:
            return []

        errors: list[str] = []
        implicit_relation_field = None
        if getattr(field, "auto_created", False):
            implicit_relation_field = getattr(
                getattr(field, "field", None), "name", None
            )

        def _collect_items(payload: Any) -> list[dict[str, Any]]:
            if isinstance(payload, list):
                return [item for item in payload if isinstance(item, dict)]
            if isinstance(payload, dict):
                return [payload]
            return []

        for item in _collect_items(value.get("create")):
            nested_item = dict(item)
            if implicit_relation_field and implicit_relation_field not in nested_item:
                nested_item[implicit_relation_field] = True
            errors.extend(
                self.validate_nested_data(related_model, nested_item, "create")
            )

        for item in _collect_items(value.get("update")):
            nested_item = dict(item)
            if implicit_relation_field and implicit_relation_field not in nested_item:
                nested_item[implicit_relation_field] = True
            errors.extend(
                self.validate_nested_data(related_model, nested_item, "update")
            )

        return errors

    def _validate_field_value(self, field: models.Field, value: Any) -> list[str]:
        """
        Validates a field value against field constraints.

        Args:
            field: Django model field
            value: Value to validate

        Returns:
            List of validation error messages
        """
        errors = []

        try:
            # Check null constraints
            if value is None and hasattr(field, "null") and not field.null:
                errors.append(f"Field '{field.name}' cannot be null")

            # Check string length constraints
            if (
                isinstance(field, (models.CharField, models.TextField))
                and value is not None
            ):
                if hasattr(field, "max_length") and field.max_length:
                    if len(str(value)) > field.max_length:
                        errors.append(
                            f"Field '{field.name}' exceeds maximum length of {field.max_length}"
                        )

            # Check numeric constraints
            if (
                isinstance(field, (models.IntegerField, models.FloatField))
                and value is not None
            ):
                try:
                    if isinstance(field, models.IntegerField):
                        int(value)
                    else:
                        float(value)
                except (ValueError, TypeError):
                    errors.append(f"Field '{field.name}' must be a valid number")

            # Check choice constraints
            if hasattr(field, "choices") and field.choices and value is not None:
                valid_choices = [choice[0] for choice in field.choices]
                if value not in valid_choices:
                    errors.append(
                        f"Field '{field.name}' must be one of: {valid_choices}"
                    )

            return errors

        except Exception as e:
            return [f"Field validation error for '{field.name}': {str(e)}"]
