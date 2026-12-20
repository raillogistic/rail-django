"""
GraphQL queries for Form API.
"""

from __future__ import annotations

from typing import Any, Optional

import graphene
from django.apps import apps
from django.utils import timezone
from graphql import GraphQLError

from ....generators.related_access import get_visible_instance
from ...metadata.services import user_can_discover_model
from ..extractors.base import FormConfigExtractor
from ..extractors.model_form_contract_extractor import ModelFormContractExtractor
from ..config import DEFAULT_FORM_ERROR_KEY, is_generated_form_enabled
from ..codegen.typescript_generator import generate_typescript_definitions
from ..utils.graphql_meta import get_graphql_meta
from .types import (
    FormConfigType,
    FormDataType,
    FormModeEnum,
    ModelFormContractPageType,
    ModelFormContractType,
    ModelFormInitialDataType,
    ModelFormModeEnum,
    ModelFormSubmitContractType,
    ModelFormRuntimeOverrideInput,
    ModelRefContractInput,
    ModelRefInput,
    TypeDefinitionOutputType,
)


class FormQuery(graphene.ObjectType):
    form_config = graphene.Field(
        FormConfigType,
        app=graphene.String(required=True),
        model=graphene.String(required=True),
        object_id=graphene.ID(),
        mode=FormModeEnum(default_value="CREATE"),
        description="Get complete form configuration for a model.",
    )

    form_data = graphene.Field(
        FormDataType,
        app=graphene.String(required=True),
        model=graphene.String(required=True),
        object_id=graphene.ID(required=True),
        mode=FormModeEnum(default_value="UPDATE"),
        description="Get form configuration plus initial values.",
    )

    form_configs = graphene.List(
        FormConfigType,
        models=graphene.List(ModelRefInput, required=True),
        mode=FormModeEnum(default_value="CREATE"),
        description="Bulk fetch form configs for multiple models.",
    )

    form_type_definitions = graphene.Field(
        TypeDefinitionOutputType,
        models=graphene.List(ModelRefInput, required=True),
        description="Get TypeScript type definitions for models.",
    )

    model_form_contract = graphene.Field(
        ModelFormContractType,
        app_label=graphene.String(required=True, name="appLabel"),
        model_name=graphene.String(required=True, name="modelName"),
        mode=ModelFormModeEnum(default_value="CREATE"),
        include_nested=graphene.Boolean(default_value=False, name="includeNested"),
        read_only=graphene.Boolean(default_value=False, name="readOnly"),
        description="Get generated model-form contract for one model.",
    )

    model_form_submit_contract = graphene.Field(
        ModelFormSubmitContractType,
        app_label=graphene.String(required=True, name="appLabel"),
        model_name=graphene.String(required=True, name="modelName"),
        description="Get submit-only generated model-form bindings for one model.",
    )

    model_form_contract_pages = graphene.Field(
        ModelFormContractPageType,
        page=graphene.Int(default_value=1),
        per_page=graphene.Int(default_value=50, name="perPage"),
        models=graphene.List(ModelRefContractInput),
        mode=ModelFormModeEnum(default_value="CREATE"),
        include_nested=graphene.Boolean(default_value=False, name="includeNested"),
        description="Get paginated generated model-form contracts for enabled models.",
    )

    model_form_initial_data = graphene.Field(
        ModelFormInitialDataType,
        app_label=graphene.String(required=True, name="appLabel"),
        model_name=graphene.String(required=True, name="modelName"),
        object_id=graphene.ID(required=True, name="objectId"),
        include_nested=graphene.Boolean(default_value=False, name="includeNested"),
        nested_fields=graphene.List(graphene.String, name="nestedFields"),
        runtime_overrides=graphene.List(
            ModelFormRuntimeOverrideInput,
            name="runtimeOverrides",
        ),
        description="Get generated model-form initial data payload.",
    )

    @staticmethod
    def _resolve_model_for_user(app_label: str, model_name: str, user: Any):
        try:
            model_cls = apps.get_model(app_label, model_name)
        except LookupError as exc:
            raise GraphQLError(f"Model '{app_label}.{model_name}' not found.") from exc
        if not user_can_discover_model(model_cls, user):
            raise GraphQLError("Access denied")
        return model_cls

    def resolve_form_config(
        self,
        info,
        app: str,
        model: str,
        object_id: Optional[str] = None,
        mode: str = "CREATE",
    ) -> dict[str, Any]:
        user = getattr(info.context, "user", None)
        self._resolve_model_for_user(app, model, user)
        extractor = FormConfigExtractor(
            schema_name=getattr(info.context, "schema_name", "default")
        )
        return extractor.extract(
            app, model, user=user, object_id=object_id, mode=mode, info=info
        )

    def resolve_form_data(
        self,
        info,
        app: str,
        model: str,
        object_id: str,
        mode: str = "UPDATE",
    ) -> dict[str, Any]:
        user = getattr(info.context, "user", None)
        model_cls = self._resolve_model_for_user(app, model, user)
        extractor = FormConfigExtractor(
            schema_name=getattr(info.context, "schema_name", "default")
        )
        instance = get_visible_instance(
            info, model_cls, object_id, extractor.schema_name
        )
        if not instance:
            raise GraphQLError(f"Instance '{app}.{model}' with id {object_id} not found.")
        config = extractor.extract(
            app,
            model,
            user=user,
            object_id=object_id,
            mode=mode,
            instance=instance,
            info=info,
        )
        permissions = config.get("permissions") or {}
        operation_matrix = permissions.get("operations") or {}
        view_operation = operation_matrix.get("view") or {}
        can_view = bool(view_operation.get("allowed", permissions.get("can_view", True)))
        if not can_view:
            raise GraphQLError(
                str(view_operation.get("reason") or "Permission denied.")
            )
        initial_values = extractor.extract_initial_values(
            app,
            model,
            object_id=object_id,
            user=user,
            instance=instance,
            info=info,
        )
        return {
            "config": config,
            "initial_values": initial_values,
            "readonly_values": None,
        }

    def resolve_form_configs(
        self,
        info,
        models: list[dict[str, str]],
        mode: str = "CREATE",
    ) -> list[dict[str, Any]]:
        user = getattr(info.context, "user", None)
        extractor = FormConfigExtractor(
            schema_name=getattr(info.context, "schema_name", "default")
        )
        results = []
        for ref in models or []:
            app = ref.get("app")
            model = ref.get("model")
            if not app or not model:
                continue
            try:
                model_cls = apps.get_model(app, model)
            except LookupError:
                continue
            if not user_can_discover_model(model_cls, user):
                continue
            results.append(extractor.extract(app, model, user=user, mode=mode, info=info))
        return results

    def resolve_form_type_definitions(
        self,
        info,
        models: list[dict[str, str]],
    ) -> dict[str, Any]:
        user = getattr(info.context, "user", None)
        extractor = FormConfigExtractor(
            schema_name=getattr(info.context, "schema_name", "default")
        )
        configs = []
        model_names = []
        for ref in models or []:
            app = ref.get("app")
            model = ref.get("model")
            if not app or not model:
                continue
            try:
                model_cls = apps.get_model(app, model)
            except LookupError:
                continue
            if not user_can_discover_model(model_cls, user):
                continue
            configs.append(extractor.extract(app, model, user=user, info=info))
            model_names.append(model)

        return {
            "typescript": generate_typescript_definitions(configs),
            "generated_at": timezone.now(),
            "models": model_names,
        }

    def resolve_model_form_contract(
        self,
        info,
        app_label: str,
        model_name: str,
        mode: str = "CREATE",
        include_nested: bool = False,
        read_only: bool = False,
    ) -> dict[str, Any]:
        extractor = ModelFormContractExtractor(
            schema_name=getattr(info.context, "schema_name", "default")
        )
        user = getattr(info.context, "user", None)
        self._resolve_model_for_user(app_label, model_name, user)
        contract = extractor.extract_contract(
            app_label,
            model_name,
            user=user,
            mode=mode,
            include_nested=include_nested,
            enforce_opt_in=True,
        )
        if not read_only:
            contract["fields"] = [
                field
                for field in (contract.get("fields") or [])
                if not bool(field.get("hidden", False))
            ]
        return contract

    def resolve_model_form_submit_contract(
        self,
        info,
        app_label: str,
        model_name: str,
    ) -> dict[str, Any]:
        extractor = ModelFormContractExtractor(
            schema_name=getattr(info.context, "schema_name", "default")
        )
        user = getattr(info.context, "user", None)
        self._resolve_model_for_user(app_label, model_name, user)

        contract = extractor.extract_contract(
            app_label,
            model_name,
            user=user,
            mode="UPDATE",
            include_nested=False,
            enforce_opt_in=True,
        )
        bindings = contract.get("mutation_bindings") or {}

        return {
            "app_label": app_label,
            "model_name": model_name,
            "bindings": {
                "create_operation": bindings.get("create_operation")
                or f"create{model_name}",
                "update_operation": bindings.get("update_operation")
                or f"update{model_name}",
                "default_identifier_key": bindings.get("update_identifier_key")
                or "objectId",
                "form_error_key": DEFAULT_FORM_ERROR_KEY,
            },
        }

    def resolve_model_form_contract_pages(
        self,
        info,
        page: int = 1,
        per_page: int = 50,
        models: Optional[list[dict[str, str]]] = None,
        mode: str = "CREATE",
        include_nested: bool = False,
    ) -> dict[str, Any]:
        extractor = ModelFormContractExtractor(
            schema_name=getattr(info.context, "schema_name", "default")
        )
        user = getattr(info.context, "user", None)

        model_refs = models
        if not model_refs:
            model_refs = []
            for model in apps.get_models():
                if is_generated_form_enabled(model) and user_can_discover_model(
                    model, user
                ):
                    model_refs.append(
                        {
                            "app_label": model._meta.app_label,
                            "model_name": model.__name__,
                        }
                    )
        else:
            filtered_refs = []
            for ref in model_refs:
                app_ref = ref.get("app_label") or ref.get("app")
                model_ref = ref.get("model_name") or ref.get("model")
                if not app_ref or not model_ref:
                    continue
                try:
                    model_cls = apps.get_model(app_ref, model_ref)
                except LookupError:
                    continue
                if user_can_discover_model(model_cls, user):
                    filtered_refs.append(ref)
            model_refs = filtered_refs

        return extractor.extract_contract_page(
            model_refs,
            user=user,
            mode=mode,
            include_nested=include_nested,
            page=page,
            per_page=per_page,
        )

    def resolve_model_form_initial_data(
        self,
        info,
        app_label: str,
        model_name: str,
        object_id: str,
        include_nested: bool = False,
        nested_fields: Optional[list[str]] = None,
        runtime_overrides: Optional[list[dict[str, Any]]] = None,
    ) -> dict[str, Any]:
        extractor = ModelFormContractExtractor(
            schema_name=getattr(info.context, "schema_name", "default")
        )
        user = getattr(info.context, "user", None)
        model = self._resolve_model_for_user(app_label, model_name, user)
        if not is_generated_form_enabled(model):
            raise GraphQLError(
                f"Generated form contract is not enabled for '{app_label}.{model_name}'."
            )

        visible_instance = get_visible_instance(
            info, model, object_id, extractor.schema_name
        )
        if not visible_instance:
            raise GraphQLError(
                f"Instance '{app_label}.{model_name}' with id {object_id} not found."
            )

        nested_field_set = {
            str(item or "").strip()
            for item in (nested_fields or [])
            if str(item or "").strip()
        }
        instance = (
            extractor._load_instance(
                model,
                object_id=object_id,
                graphql_meta=get_graphql_meta(model),
                include_nested=include_nested,
                nested_field_set=nested_field_set,
            )
            if include_nested
            else visible_instance
        ) or visible_instance
        permission_snapshot = extractor.extract(
            app_label,
            model_name,
            user=user,
            object_id=object_id,
            mode="UPDATE",
            instance=instance,
        )
        permissions = permission_snapshot.get("permissions") or {}
        operation_matrix = permissions.get("operations") or {}
        view_operation = operation_matrix.get("view") or {}
        can_view = bool(view_operation.get("allowed", permissions.get("can_view", True)))
        if not can_view:
            raise GraphQLError(
                str(view_operation.get("reason") or "Permission denied.")
            )

        return extractor.extract_initial_data_payload(
            app_label,
            model_name,
            object_id=object_id,
            user=user,
            include_nested=include_nested,
            nested_fields=nested_fields,
            runtime_overrides=runtime_overrides or [],
            instance=instance,
            info=info,
        )
