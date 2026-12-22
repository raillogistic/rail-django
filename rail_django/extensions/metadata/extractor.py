"""
ModelSchemaExtractor implementation.
"""

import copy
import logging
from typing import Any, Optional

from django.apps import apps
from django.conf import settings
from graphql import GraphQLError

from ...core.meta import get_model_graphql_meta
from ...core.mutation_permissions import (
    evaluate_mutation_access,
    get_mutation_access_config,
)
from ...core.security import get_authz_manager
from .utils import (
    get_cached_schema,
    set_cached_schema,
    get_model_version,
)

from .field_extractor import FieldExtractorMixin
from .filter_extractor import FilterExtractorMixin
from .permissions_extractor import PermissionExtractorMixin
from ...generators.introspector import ModelIntrospector
from ...core.settings import MutationGeneratorSettings
from ..templating.registry import template_registry
from ..templating.access import evaluate_template_access

logger = logging.getLogger(__name__)


def _fast_copy(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: _fast_copy(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_fast_copy(x) for x in obj]
    if isinstance(obj, tuple):
        return tuple(_fast_copy(x) for x in obj)
    return obj


def _project_section_value(
    value: Any, allowed_keys: set[str] | None, *, copy_values: bool = True
) -> Any:
    if not allowed_keys:
        return _fast_copy(value) if copy_values else value
    if isinstance(value, dict):
        if copy_values:
            return {
                key: _fast_copy(item)
                for key, item in value.items()
                if key in allowed_keys
            }
        return {key: item for key, item in value.items() if key in allowed_keys}
    if isinstance(value, list):
        projected: list[Any] = []
        for entry in value:
            if isinstance(entry, dict):
                if copy_values:
                    projected.append(
                        {
                            key: _fast_copy(item)
                            for key, item in entry.items()
                            if key in allowed_keys
                        }
                    )
                else:
                    projected.append(
                        {key: item for key, item in entry.items() if key in allowed_keys}
                    )
            else:
                projected.append(_fast_copy(entry) if copy_values else entry)
        return projected
    return _fast_copy(value) if copy_values else value


def _project_schema_payload(
    payload: dict[str, Any],
    include_sections: set[str],
    include_section_subfields: dict[str, set[str]],
    *,
    copy_values: bool = True,
) -> dict[str, Any]:
    if not include_sections:
        return _fast_copy(payload) if copy_values else payload

    result: dict[str, Any] = {}
    for key in ("app", "model", "metadata_version"):
        if key in payload:
            result[key] = _fast_copy(payload[key]) if copy_values else payload[key]

    for section in include_sections:
        if section not in payload:
            continue
        result[section] = _project_section_value(
            payload[section],
            include_section_subfields.get(section),
            copy_values=copy_values,
        )

    return result


class ModelSchemaExtractor(
    FieldExtractorMixin, FilterExtractorMixin, PermissionExtractorMixin
):
    """
    Extracts comprehensive schema information from Django models.
    """

    def __init__(self, schema_name: str = "default"):
        self.schema_name = schema_name

    def extract(
        self,
        app_name: str,
        model_name: str,
        user: Any = None,
        object_id: Optional[str] = None,
        include_sections: Optional[set[str]] = None,
        include_section_subfields: Optional[dict[str, set[str]]] = None,
        info: Any = None,
        tenant_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """Extract schema for a model, optionally limited to requested sections."""
        from types import SimpleNamespace
        from ...generators.related_access import get_visible_instance

        include = set(include_sections or [])
        section_subfields = include_section_subfields or {}

        def wants(section: str) -> bool:
            return not include or section in include

        user_id = (
            str(user.pk)
            if user
            and getattr(user, "is_authenticated", False)
            and getattr(user, "pk", None) is not None
            else None
        )
        resolved_tenant_id = (
            tenant_id
            or getattr(getattr(info, "context", None), "tenant_id", None)
            or getattr(user, "tenant_id", None)
        )
        if resolved_tenant_id is not None:
            resolved_tenant_id = str(resolved_tenant_id)

        cached = get_cached_schema(
            app_name,
            model_name,
            user_id,
            object_id,
            schema_name=self.schema_name,
            tenant_id=resolved_tenant_id,
        )
        if cached:
            return _project_schema_payload(
                cached, include, section_subfields, copy_values=True
            )

        try:
            model = apps.get_model(app_name, model_name)
        except LookupError:
            raise GraphQLError(f"Model '{app_name}.{model_name}' not found.")

        meta = model._meta
        graphql_meta = get_model_graphql_meta(model)

        # Retrieve instance via visibility rules if object_id is provided
        instance = None
        if object_id:
            resolved_info = info or SimpleNamespace(
                context=SimpleNamespace(
                    user=user,
                    schema_name=self.schema_name,
                    tenant_id=resolved_tenant_id,
                )
            )
            try:
                instance = get_visible_instance(
                    resolved_info, model, object_id, self.schema_name
                )
            except (GraphQLError, ValueError, TypeError):
                instance = None

        from graphene.utils.str_converters import to_camel_case

        should_cache_full_payload = not getattr(settings, "DEBUG", False)
        result: dict[str, Any] = {
            "app": app_name,
            "model": model_name,
            "metadata_version": get_model_version(app_name, model_name),
        }

        if should_cache_full_payload or wants("verbose_name"):
            result["verbose_name"] = str(meta.verbose_name)
        if should_cache_full_payload or wants("verbose_name_plural"):
            result["verbose_name_plural"] = str(meta.verbose_name_plural)
        if should_cache_full_payload or wants("primary_key"):
            result["primary_key"] = to_camel_case(meta.pk.name) if meta.pk else "id"
        if should_cache_full_payload or wants("ordering"):
            result["ordering"] = (
                [
                    (
                        ("-" + to_camel_case(o[1:]))
                        if o.startswith("-")
                        else to_camel_case(o)
                    )
                    for o in meta.ordering
                ]
                if meta.ordering
                else []
            )
        if should_cache_full_payload or wants("unique_together"):
            result["unique_together"] = (
                [[to_camel_case(f) for f in ut] for ut in meta.unique_together]
                if meta.unique_together
                else []
            )
        if should_cache_full_payload or wants("fields"):
            result["fields"] = self._extract_fields(
                model,
                user,
                instance=instance,
                graphql_meta=graphql_meta,
                include_keys=(
                    None
                    if should_cache_full_payload
                    else section_subfields.get("fields")
                ),
            )
        if should_cache_full_payload or wants("relationships"):
            result["relationships"] = self._extract_relationships(
                model,
                user,
                graphql_meta=graphql_meta,
                include_keys=(
                    None
                    if should_cache_full_payload
                    else section_subfields.get("relationships")
                ),
            )
        if should_cache_full_payload or wants("filters"):
            result["filters"] = self._extract_filters(model, user=user)
        if should_cache_full_payload or wants("filter_config"):
            result["filter_config"] = self._extract_filter_config(model)
        if should_cache_full_payload or wants("relation_filters"):
            result["relation_filters"] = self._extract_relation_filters(
                model, user=user
            )
        if should_cache_full_payload or wants("mutations"):
            result["mutations"] = self._extract_mutations(
                model, user, instance=instance
            )
        if should_cache_full_payload or wants("permissions"):
            result["permissions"] = self._extract_permissions(model, user)
        if should_cache_full_payload or wants("field_groups"):
            result["field_groups"] = self._extract_field_groups(model, graphql_meta)
        if should_cache_full_payload or wants("templates"):
            result["templates"] = self._extract_templates(
                model, user, instance=instance
            )
        if should_cache_full_payload or wants("custom_metadata"):
            result["custom_metadata"] = getattr(graphql_meta, "custom_metadata", None)

        # Cache result
        if should_cache_full_payload:
            set_cached_schema(
                app_name,
                model_name,
                result,
                user_id,
                object_id,
                schema_name=self.schema_name,
                tenant_id=resolved_tenant_id,
            )

        return _project_schema_payload(
            result,
            include,
            section_subfields,
            copy_values=should_cache_full_payload,
        )

    def _extract_field_groups(self, model: Any, graphql_meta: Any) -> list[dict]:
        """Extract field grouping information."""
        if not graphql_meta or not hasattr(graphql_meta, "field_groups"):
            return []

        from graphene.utils.str_converters import to_camel_case

        groups = []
        field_groups = getattr(graphql_meta, "field_groups", None) or []
        for group in field_groups:
            groups.append(
                {
                    "key": group.get("key"),
                    "label": group.get("label"),
                    "description": group.get("description"),
                    "fields": [to_camel_case(f) for f in group.get("fields", [])],
                    "collapsed": group.get("collapsed", False),
                }
            )
        return groups

    def _extract_templates(
        self,
        model: Any,
        user: Any,
        instance: Any = None,
    ) -> list[dict]:
        """Extract available PDF and Excel templates for the model."""
        from django.urls import NoReverseMatch, reverse

        from graphene.utils.str_converters import to_camel_case

        from ..templating.config import _url_prefix as _pdf_url_prefix
        from ..templating.registry import _register_model_templates

        try:
            from ..excel.access import evaluate_excel_template_access
            from ..excel.config import _url_prefix as _excel_url_prefix
            from ..excel.exporter import (
                _register_model_excel_templates,
                excel_template_registry,
            )
        except Exception:
            evaluate_excel_template_access = None
            _excel_url_prefix = None
            excel_template_registry = None
            _register_model_excel_templates = None

        # Lazy discovery fallback: ensure templates are registered for this model.
        # This is a fail-safe for cases where the model was loaded before signals were connected.
        _register_model_templates(model)
        if _register_model_excel_templates:
            _register_model_excel_templates(model)

        pdf_prefix = _pdf_url_prefix().strip("/")
        excel_prefix = (
            _excel_url_prefix().strip("/") if callable(_excel_url_prefix) else "excel"
        )

        def _build_endpoint(url_path: str, template_type: str) -> str:
            normalized = str(url_path or "").strip().strip("/")
            if not normalized:
                return ""

            if template_type == "pdf":
                try:
                    resolved = reverse(
                        "schema_api:pdf_template",
                        kwargs={"template_path": normalized, "pk": "__pk__"},
                    )
                    return resolved.replace("__pk__", "<pk>")
                except NoReverseMatch:
                    return f"/api/{pdf_prefix}/{normalized}/<pk>/"

            try:
                return reverse(
                    "schema_api:excel_template",
                    kwargs={"template_path": normalized},
                )
            except NoReverseMatch:
                return f"/api/{excel_prefix}/{normalized}/"

        def _build_client_schema(
            raw_schema: Any, raw_fields: Any
        ) -> Optional[list[dict[str, str]]]:
            entries: list[dict[str, str]] = []
            seen: set[str] = set()

            for entry in raw_schema or ():
                if not isinstance(entry, dict):
                    continue
                name = str(entry.get("name") or "").strip()
                if not name or name in seen:
                    continue
                field_type = str(entry.get("type") or "string").strip().lower()
                entries.append(
                    {
                        "name": to_camel_case(name),
                        "type": field_type or "string",
                    }
                )
                seen.add(name)

            for field in raw_fields or ():
                name = str(field or "").strip()
                if not name or name in seen:
                    continue
                entries.append(
                    {
                        "name": to_camel_case(name),
                        "type": "string",
                    }
                )
                seen.add(name)

            return entries or None

        templates: list[dict[str, Any]] = []

        for url_path, definition in template_registry.all().items():
            if not definition.model:
                continue

            # Compare using labels to be more robust against proxy models or reloads
            try:
                if definition.model._meta.label_lower != model._meta.label_lower:
                    continue
            except (AttributeError, Exception):
                if definition.model != model:
                    continue

            access = evaluate_template_access(
                definition,
                user=user,
                instance=instance,
            )
            client_schema = _build_client_schema(
                getattr(definition, "client_data_schema", None),
                getattr(definition, "client_data_fields", ()),
            )
            templates.append(
                {
                    "key": url_path,
                    "template_type": "pdf",
                    "title": getattr(definition, "title", url_path),
                    "description": None,
                    "endpoint": _build_endpoint(url_path, "pdf"),
                    "url_path": getattr(definition, "url_path", url_path),
                    "guard": getattr(definition, "guard", None),
                    "require_authentication": bool(
                        getattr(definition, "require_authentication", True)
                    ),
                    "roles": list(getattr(definition, "roles", ()) or ()),
                    "permissions": list(getattr(definition, "permissions", ()) or ()),
                    "allowed": access.allowed,
                    "denial_reason": access.reason,
                    "allow_client_data": bool(
                        getattr(definition, "allow_client_data", False)
                    ),
                    "client_data_fields": [
                        to_camel_case(field)
                        for field in (
                            getattr(definition, "client_data_fields", ()) or ()
                        )
                    ],
                    "client_data_schema": client_schema,
                }
            )

        if excel_template_registry and evaluate_excel_template_access:
            for url_path, definition in excel_template_registry.all().items():
                if not definition.model:
                    continue

                # Compare using labels to be more robust against proxy models or reloads
                try:
                    if definition.model._meta.label_lower != model._meta.label_lower:
                        continue
                except (AttributeError, Exception):
                    if definition.model != model:
                        continue

                access = evaluate_excel_template_access(
                    definition,
                    user=user,
                    instance=instance,
                )
                client_schema = _build_client_schema(
                    None,
                    getattr(definition, "client_data_fields", ()),
                )
                templates.append(
                    {
                        "key": url_path,
                        "template_type": "excel",
                        "title": getattr(definition, "title", url_path),
                        "description": None,
                        "endpoint": _build_endpoint(url_path, "excel"),
                        "url_path": getattr(definition, "url_path", url_path),
                        "guard": getattr(definition, "guard", None),
                        "require_authentication": bool(
                            getattr(definition, "require_authentication", True)
                        ),
                        "roles": list(getattr(definition, "roles", ()) or ()),
                        "permissions": list(
                            getattr(definition, "permissions", ()) or ()
                        ),
                        "allowed": access.allowed,
                        "denial_reason": access.reason,
                        "allow_client_data": bool(
                            getattr(definition, "allow_client_data", False)
                        ),
                        "client_data_fields": [
                            to_camel_case(field)
                            for field in (
                                getattr(definition, "client_data_fields", ()) or ()
                            )
                        ],
                        "client_data_schema": client_schema,
                    }
                )

        return templates

    def _extract_mutations(
        self, model: Any, user: Any, instance: Any = None
    ) -> list[dict]:
        """Extract available mutations for the model."""
        import inspect
        import json
        from datetime import date, datetime, time
        from decimal import Decimal
        from typing import Union, get_args, get_origin

        from graphene.types.structures import List as GrapheneList
        from graphene.types.structures import NonNull
        from graphene.utils.str_converters import to_camel_case, to_snake_case

        settings = MutationGeneratorSettings.from_schema(self.schema_name)
        results: list[dict] = []
        model_name = model.__name__
        graphql_meta = get_model_graphql_meta(model)

        authz_manager = get_authz_manager(self.schema_name)
        enable_authorization = getattr(
            getattr(authz_manager, "settings", None), "enable_authorization", True
        )
        require_model_permissions = enable_authorization and getattr(
            settings, "require_model_permissions", True
        )

        def _normalize_operation(op: str) -> str:
            normalized = str(op or "").strip().lower()
            if normalized.startswith("bulk_"):
                normalized = normalized[len("bulk_") :]
            return normalized

        def _get_model_permission(operation: str) -> Optional[str]:
            if not require_model_permissions:
                return None
            mapping = getattr(settings, "model_permission_codenames", None)
            if not isinstance(mapping, dict):
                return None
            normalized = _normalize_operation(operation)
            codename = mapping.get(operation) or mapping.get(normalized)
            codename = str(codename or "").strip() if codename is not None else ""
            if not codename:
                return None
            return f"{model._meta.app_label}.{codename}_{model._meta.model_name}"

        def _get_guard(operation: str):
            guards = getattr(graphql_meta, "_operation_guards", None)
            if not isinstance(guards, dict):
                guards = {}
            return guards.get(operation) or guards.get("*")

        def _dedupe(items: list[str]) -> list[str]:
            seen = set()
            out = []
            for item in items:
                if not item or item in seen:
                    continue
                seen.add(item)
                out.append(item)
            return out

        def _user_has_permissions(perms: list[str]) -> bool:
            if not perms:
                return True
            if not user or not getattr(user, "is_authenticated", False):
                return False
            has_perm = getattr(user, "has_perm", None)
            if not callable(has_perm):
                return False
            return all(has_perm(perm) for perm in perms)

        def _permission_reason(perms: list[str]) -> str:
            if not perms:
                return "Authentication required"
            return f"Permission required: {', '.join(perms)}"

        def _to_json_safe(value: Any) -> Any:
            if value in (inspect._empty,):
                return None
            try:
                json.dumps(value)
                return value
            except Exception:
                return str(value)

        def _normalize_graphql_type_name(raw_type: Any) -> str:
            if isinstance(raw_type, str):
                candidate = raw_type.strip()
            else:
                candidate = str(raw_type or "").strip()

            if candidate.endswith("!"):
                candidate = candidate[:-1]
            if not candidate:
                return "String"
            return candidate

        def _graphql_type_from_annotation(annotation: Any) -> str:
            if annotation in (None, inspect._empty):
                return "String"

            if isinstance(annotation, str):
                normalized = annotation.replace("typing.", "").strip()
                base = normalized.split("[", 1)[0].strip()
                lowered = base.lower()
                if lowered in {"str", "string"}:
                    return "String"
                if lowered in {"int", "integer"}:
                    return "Int"
                if lowered in {"float", "double", "decimal"}:
                    return "Float"
                if lowered in {"bool", "boolean"}:
                    return "Boolean"
                if lowered in {"dict", "mapping", "json"}:
                    return "JSONString"
                if lowered in {"list", "tuple", "set"}:
                    return "[JSONString]"
                if lowered in {"date"}:
                    return "Date"
                if lowered in {"datetime"}:
                    return "DateTime"
                if lowered in {"time"}:
                    return "Time"
                return "String"

            origin = get_origin(annotation)
            if origin is Union:
                args = [arg for arg in get_args(annotation) if arg is not type(None)]
                if args:
                    return _graphql_type_from_annotation(args[0])
                return "String"
            if origin in {list, tuple, set}:
                args = get_args(annotation)
                if args:
                    inner = _graphql_type_from_annotation(args[0])
                    return f"[{inner}]"
                return "[JSONString]"
            if origin is dict:
                return "JSONString"

            mapping = {
                str: "String",
                int: "Int",
                float: "Float",
                bool: "Boolean",
                dict: "JSONString",
                list: "[JSONString]",
                Any: "JSONString",
                date: "Date",
                datetime: "DateTime",
                time: "Time",
                Decimal: "Float",
            }
            return mapping.get(annotation, "String")

        def _unwrap_graphene_type(graphene_type: Any) -> tuple[Any, bool]:
            required = False
            inner = graphene_type
            while True:
                if isinstance(inner, NonNull):
                    required = True
                    inner = inner.of_type
                    continue
                break
            return inner, required

        def _graphene_type_name(graphene_type: Any) -> str:
            inner, _ = _unwrap_graphene_type(graphene_type)

            if isinstance(inner, GrapheneList):
                return f"[{_graphene_type_name(inner.of_type)}]"

            meta = getattr(inner, "_meta", None)
            if meta and getattr(meta, "name", None):
                return str(meta.name)

            name = getattr(inner, "__name__", None)
            if name:
                return str(name)

            return _normalize_graphql_type_name(inner)

        def _extract_enum_choices(graphene_type: Any) -> list[dict]:
            inner, _ = _unwrap_graphene_type(graphene_type)
            if isinstance(inner, GrapheneList):
                inner = inner.of_type
            inner, _ = _unwrap_graphene_type(inner)

            enum_cls = None
            meta = getattr(inner, "_meta", None)
            if meta is not None:
                enum_cls = getattr(meta, "enum", None)

            if enum_cls is None or not hasattr(enum_cls, "__members__"):
                return []

            values: list[dict[str, str]] = []
            for member in enum_cls.__members__.values():
                raw_value = getattr(member, "value", member)
                value = str(raw_value)
                label = str(getattr(member, "name", value)).replace("_", " ").title()
                values.append({"value": value, "label": label})
            return values

        def _normalize_choice_payload(raw_choices: Any) -> list[dict]:
            if raw_choices is None:
                return []

            normalized: list[dict[str, str]] = []
            source: list[Any]
            if isinstance(raw_choices, (tuple, list)):
                source = list(raw_choices)
            else:
                source = [raw_choices]

            for entry in source:
                if isinstance(entry, dict):
                    value = entry.get("value")
                    label = entry.get("label")
                    if value is None:
                        continue
                    normalized.append(
                        {
                            "value": str(value),
                            "label": str(label if label is not None else value),
                        }
                    )
                    continue
                if isinstance(entry, (tuple, list)) and len(entry) >= 1:
                    value = entry[0]
                    label = entry[1] if len(entry) > 1 else entry[0]
                    if value is None:
                        continue
                    normalized.append({"value": str(value), "label": str(label)})
                    continue
                if entry is None:
                    continue
                normalized.append({"value": str(entry), "label": str(entry)})

            return normalized

        def _action_field_overrides(method: Any) -> dict[str, dict[str, Any]]:
            action_ui = getattr(method, "_action_ui", None)
            if not isinstance(action_ui, dict):
                return {}
            fields = action_ui.get("fields")
            if not isinstance(fields, dict):
                return {}
            output: dict[str, dict[str, Any]] = {}
            for key, value in fields.items():
                if not isinstance(value, dict):
                    continue
                output[str(key)] = value
            return output

        def _resolve_signature_input_fields(
            method_info: Any, method: Any
        ) -> list[dict]:
            fields_overrides = _action_field_overrides(method)
            entries: list[dict[str, Any]] = []

            arguments = getattr(method_info, "arguments", {}) or {}
            for arg_name, arg_info in arguments.items():
                field_name = str(arg_name)
                override = fields_overrides.get(field_name, {})
                annotation = arg_info.get("type")
                graphql_type = override.get("graphql_type") or override.get("type")
                if not graphql_type:
                    graphql_type = _graphql_type_from_annotation(annotation)
                graphql_type = _normalize_graphql_type_name(graphql_type)

                required = bool(arg_info.get("required", False))
                if "required" in override:
                    required = bool(override.get("required"))

                default_value = (
                    override.get("default")
                    if "default" in override
                    else arg_info.get("default")
                )
                if default_value is inspect._empty:
                    default_value = None

                description = (
                    override.get("description")
                    or override.get("help_text")
                    or override.get("label")
                )
                if description is not None:
                    description = str(description)

                choices = _normalize_choice_payload(override.get("choices"))

                # Résolution du modèle lié pour les champs de type ID (relation)
                related_model_label: Optional[str] = override.get("model") or None
                label = override.get("label")
                related_where = override.get("where")

                entries.append(
                    {
                        "name": to_camel_case(field_name),
                        "field_name": field_name,
                        "field_type": graphql_type,
                        "graphql_type": graphql_type,
                        "required": required,
                        "default_value": _to_json_safe(default_value),
                        "description": description,
                        "choices": choices,
                        "related_model": related_model_label,
                        "label": str(label) if label is not None else None,
                        "related_where": related_where if isinstance(related_where, dict) else None,
                    }
                )

            return entries

        def _resolve_custom_input_fields(
            method_info: Any, method: Any, action_kind: Optional[str]
        ) -> list[dict]:
            if action_kind == "confirm":
                return []

            custom_input_type = getattr(method, "_mutation_input_type", None)
            if custom_input_type is None:
                return _resolve_signature_input_fields(method_info, method)

            input_meta = getattr(custom_input_type, "_meta", None)
            input_fields = getattr(input_meta, "fields", None) if input_meta else None
            if not isinstance(input_fields, dict):
                return _resolve_signature_input_fields(method_info, method)

            entries: list[dict[str, Any]] = []
            for field_name, input_field in input_fields.items():
                raw_type = getattr(input_field, "type", None)
                graphql_type = _graphene_type_name(raw_type)
                _, required = _unwrap_graphene_type(raw_type)

                default_value = getattr(input_field, "default_value", None)
                if default_value is inspect._empty:
                    default_value = None

                choices = _extract_enum_choices(raw_type)
                description = getattr(input_field, "description", None)
                if description is not None:
                    description = str(description)

                entries.append(
                    {
                        "name": to_camel_case(str(field_name)),
                        "field_name": str(field_name),
                        "field_type": graphql_type,
                        "graphql_type": graphql_type,
                        "required": required,
                        "default_value": _to_json_safe(default_value),
                        "description": description,
                        "choices": choices,
                        "related_model": None,
                    }
                )

            return entries

        def _resolve_input_type_name(
            method: Any,
            method_name: str,
            action_kind: Optional[str],
            input_fields: list[dict],
        ) -> Optional[str]:
            if action_kind == "confirm" or not input_fields:
                return None

            custom_input_type = getattr(method, "_mutation_input_type", None)
            if custom_input_type is not None:
                meta = getattr(custom_input_type, "_meta", None)
                if meta and getattr(meta, "name", None):
                    return str(meta.name)
                type_name = getattr(custom_input_type, "__name__", None)
                if type_name:
                    return str(type_name)

            return f"{model_name}{method_name.title()}Input"

        def _resolve_return_type_name(method: Any) -> Optional[str]:
            custom_output_type = getattr(method, "_mutation_output_type", None)
            if custom_output_type is not None:
                meta = getattr(custom_output_type, "_meta", None)
                if meta and getattr(meta, "name", None):
                    return str(meta.name)
                type_name = getattr(custom_output_type, "__name__", None)
                if type_name:
                    return str(type_name)

            signature = inspect.signature(method)
            return_annotation = signature.return_annotation
            if return_annotation in (inspect._empty, None):
                return "Boolean"
            return _graphql_type_from_annotation(return_annotation)

        def _humanize_method_name(name: str) -> str:
            source = to_camel_case(str(name or ""))
            if not source:
                return "Action"
            parts: list[str] = []
            for char in source:
                if char.isupper():
                    parts.append(" ")
                parts.append(char)
            label = "".join(parts).strip()
            return label[:1].upper() + label[1:]

        def _resolve_action_metadata(
            method: Any,
            method_name: str,
            action_kind: Optional[str],
            description: Optional[str],
            has_inputs: bool,
        ) -> dict[str, Any]:
            payload = getattr(method, "_action_ui", None)
            if isinstance(payload, dict):
                action_payload = dict(payload)
            else:
                action_payload = {}

            mode = action_payload.get("mode")
            if not mode:
                if action_kind == "confirm":
                    mode = "confirm"
                elif action_kind == "form" or has_inputs:
                    mode = "form"
                else:
                    mode = "confirm"
                action_payload["mode"] = mode

            action_payload.setdefault("title", _humanize_method_name(method_name))
            button_title = action_payload.get("button_title")
            if isinstance(button_title, str) and button_title.strip():
                action_payload["button_title"] = button_title.strip()
            else:
                action_payload["button_title"] = str(action_payload.get("title") or "")
            if mode == "confirm":
                action_payload.setdefault(
                    "message", description or "Voulez-vous executer cette action ?"
                )
                action_payload.setdefault("confirm_label", "Confirmer")
                action_payload.setdefault("cancel_label", "Annuler")
            else:
                action_payload.setdefault(
                    "description",
                    description or "Renseignez les informations requises.",
                )
                action_payload.setdefault("submit_label", "Executer")
                action_payload.setdefault("cancel_label", "Annuler")
            action_payload.setdefault("severity", "default")
            return action_payload

        def _evaluate_access(
            *,
            operation: str,
            guard_operation: Optional[str] = None,
            instance: Any = None,
            extra_permissions: Optional[list[str]] = None,
            method_access: Optional[dict[str, Any]] = None,
            method: Any = None,
        ) -> tuple[bool, list[str], list[str], bool, Optional[str], Optional[str]]:
            guard_op = guard_operation or operation
            guard = _get_guard(guard_op)
            guard_state = {"guarded": False, "allowed": True, "reason": None}
            describe = getattr(graphql_meta, "describe_operation_guard", None)
            if callable(describe):
                try:
                    state = describe(guard_op, user=user, instance=instance)
                    if isinstance(state, dict):
                        guard_state = state
                except Exception:
                    guard_state = {"guarded": False, "allowed": True, "reason": None}

            required_permissions: list[str] = []
            if guard:
                guard_perms = list(getattr(guard, "permissions", []) or [])
                if extra_permissions:
                    required_permissions = _dedupe(guard_perms + extra_permissions)
                else:
                    required_permissions = _dedupe(guard_perms)
                requires_authentication = bool(
                    getattr(guard, "require_authentication", True)
                ) and not bool(getattr(guard, "allow_anonymous", False))
                if extra_permissions:
                    requires_authentication = True
                allowed = bool(guard_state.get("allowed", True))
                reason = guard_state.get("reason") if not allowed else None
                if allowed and extra_permissions:
                    if not user or not getattr(user, "is_authenticated", False):
                        allowed = False
                        reason = "Authentication required"
                    else:
                        missing = [
                            perm
                            for perm in extra_permissions
                            if not _user_has_permissions([perm])
                        ]
                        if missing:
                            allowed = False
                            reason = _permission_reason(missing)
                access_decision = evaluate_mutation_access(
                    method_access,
                    user=user,
                    instance=instance,
                    model=model,
                    method=method,
                )
                allowed = allowed and bool(access_decision.get("allowed", True))
                if allowed:
                    reason = None
                else:
                    reason = access_decision.get("reason") or reason
                required_permissions = _dedupe(
                    required_permissions
                    + list(access_decision.get("required_permissions") or [])
                )
                required_roles = _dedupe(
                    list(access_decision.get("required_roles") or [])
                )
                requires_authentication = bool(
                    requires_authentication
                    or access_decision.get("requires_authentication", False)
                )
                return (
                    allowed,
                    required_permissions,
                    required_roles,
                    requires_authentication,
                    reason,
                    access_decision.get("resolver_name"),
                )

            if extra_permissions:
                required_permissions.extend(extra_permissions)
            model_permission = _get_model_permission(operation)
            if model_permission:
                required_permissions.append(model_permission)
            required_permissions = _dedupe(required_permissions)

            requires_authentication = bool(required_permissions)
            if not required_permissions:
                access_decision = evaluate_mutation_access(
                    method_access,
                    user=user,
                    instance=instance,
                    model=model,
                    method=method,
                )
                return (
                    bool(access_decision.get("allowed", True)),
                    _dedupe(
                        required_permissions
                        + list(access_decision.get("required_permissions") or [])
                    ),
                    _dedupe(list(access_decision.get("required_roles") or [])),
                    bool(access_decision.get("requires_authentication", False)),
                    access_decision.get("reason"),
                    access_decision.get("resolver_name"),
                )

            if not user or not getattr(user, "is_authenticated", False):
                access_decision = evaluate_mutation_access(
                    method_access,
                    user=user,
                    instance=instance,
                    model=model,
                    method=method,
                )
                reason = "Authentication required"
                if access_decision.get("allowed") is False:
                    reason = access_decision.get("reason") or reason
                return (
                    False,
                    _dedupe(
                        required_permissions
                        + list(access_decision.get("required_permissions") or [])
                    ),
                    _dedupe(list(access_decision.get("required_roles") or [])),
                    bool(
                        requires_authentication
                        or access_decision.get("requires_authentication", False)
                    ),
                    reason,
                    access_decision.get("resolver_name"),
                )

            missing = [
                perm
                for perm in required_permissions
                if not _user_has_permissions([perm])
            ]
            if missing:
                access_decision = evaluate_mutation_access(
                    method_access,
                    user=user,
                    instance=instance,
                    model=model,
                    method=method,
                )
                return (
                    False,
                    _dedupe(
                        required_permissions
                        + list(access_decision.get("required_permissions") or [])
                    ),
                    _dedupe(list(access_decision.get("required_roles") or [])),
                    bool(
                        requires_authentication
                        or access_decision.get("requires_authentication", False)
                    ),
                    access_decision.get("reason") or _permission_reason(missing),
                    access_decision.get("resolver_name"),
                )
            access_decision = evaluate_mutation_access(
                method_access,
                user=user,
                instance=instance,
                model=model,
                method=method,
            )
            allowed = bool(access_decision.get("allowed", True))
            return (
                allowed,
                _dedupe(
                    required_permissions
                    + list(access_decision.get("required_permissions") or [])
                ),
                _dedupe(list(access_decision.get("required_roles") or [])),
                bool(
                    requires_authentication
                    or access_decision.get("requires_authentication", False)
                ),
                access_decision.get("reason"),
                access_decision.get("resolver_name"),
            )

        # CRUD
        if settings.enable_create:
            (
                allowed,
                required_permissions,
                required_roles,
                requires_authentication,
                reason,
                access_resolver,
            ) = _evaluate_access(operation="create")
            results.append(
                {
                    "name": f"create{model_name}",
                    "operation": "create",
                    "description": f"Create {model._meta.verbose_name}",
                    "method_name": None,
                    "input_fields": [],
                    "allowed": allowed,
                    "required_permissions": required_permissions,
                    "required_roles": required_roles,
                    "reason": reason,
                    "mutation_type": "create",
                    "model_name": model_name,
                    "requires_authentication": requires_authentication,
                    "input_type": None,
                    "return_type": None,
                    "form_config": None,
                    "success_message": None,
                    "error_messages": None,
                    "action": None,
                    "access_resolver": access_resolver,
                }
            )
        if settings.enable_update:
            (
                allowed,
                required_permissions,
                required_roles,
                requires_authentication,
                reason,
                access_resolver,
            ) = _evaluate_access(operation="update", instance=instance)
            results.append(
                {
                    "name": f"update{model_name}",
                    "operation": "update",
                    "description": f"Update {model._meta.verbose_name}",
                    "method_name": None,
                    "input_fields": [],
                    "allowed": allowed,
                    "required_permissions": required_permissions,
                    "required_roles": required_roles,
                    "reason": reason,
                    "mutation_type": "update",
                    "model_name": model_name,
                    "requires_authentication": requires_authentication,
                    "input_type": None,
                    "return_type": None,
                    "form_config": None,
                    "success_message": None,
                    "error_messages": None,
                    "action": None,
                    "access_resolver": access_resolver,
                }
            )
        if settings.enable_delete:
            (
                allowed,
                required_permissions,
                required_roles,
                requires_authentication,
                reason,
                access_resolver,
            ) = _evaluate_access(operation="delete", instance=instance)
            results.append(
                {
                    "name": f"delete{model_name}",
                    "operation": "delete",
                    "description": f"Delete {model._meta.verbose_name}",
                    "method_name": None,
                    "input_fields": [],
                    "allowed": allowed,
                    "required_permissions": required_permissions,
                    "required_roles": required_roles,
                    "reason": reason,
                    "mutation_type": "delete",
                    "model_name": model_name,
                    "requires_authentication": requires_authentication,
                    "input_type": None,
                    "return_type": None,
                    "form_config": None,
                    "success_message": None,
                    "error_messages": None,
                    "action": None,
                    "access_resolver": access_resolver,
                }
            )

        # Method mutations
        introspector = ModelIntrospector.for_model(model)

        def _infer_guard_operation(
            name: Optional[str], action_kind: Optional[str] = None
        ) -> str:
            if action_kind == "confirm":
                return "update"
            lowered = str(name or "").lower()
            if lowered.startswith(("create", "add", "register", "signup", "import")):
                return "create"
            if lowered.startswith(("delete", "remove", "archive", "purge", "clear")):
                return "delete"
            if lowered.startswith(
                ("update", "set", "edit", "patch", "upsert", "enable", "disable")
            ):
                return "update"
            if "delete" in lowered or "remove" in lowered:
                return "delete"
            if "create" in lowered or "add" in lowered:
                return "create"
            return "update"

        def _resolve_method_mutation_field_name(method_name: str, method: Any) -> str:
            custom_name = str(
                getattr(method, "_custom_mutation_name", "") or ""
            ).strip()
            if custom_name:
                return custom_name
            method_token = to_camel_case(to_snake_case(str(method_name or "")))
            if not method_token:
                method_token = to_camel_case(str(method_name or ""))
            return f"{method_token}{model_name}"

        for name, info in introspector.get_model_methods().items():
            if not info.is_mutation:
                continue
            method = info.method
            method_access = get_mutation_access_config(method)
            requires_permissions = list((method_access or {}).get("permissions") or [])
            requires_permissions = [
                perm for perm in (requires_permissions or []) if perm
            ]
            action_kind = getattr(method, "_action_kind", None)
            guard_operation = _infer_guard_operation(name, action_kind)
            (
                allowed,
                required_permissions,
                required_roles,
                requires_authentication,
                reason,
                access_resolver,
            ) = _evaluate_access(
                operation="custom",
                guard_operation=guard_operation,
                instance=instance,
                extra_permissions=requires_permissions,
                method_access=method_access,
                method=method,
            )

            input_fields = _resolve_custom_input_fields(info, method, action_kind)
            description = (
                str(
                    getattr(method, "_mutation_description", None)
                    or method.__doc__
                    or ""
                ).strip()
                or None
            )
            action_payload = _resolve_action_metadata(
                method,
                name,
                action_kind,
                description,
                has_inputs=bool(input_fields),
            )

            form_config: dict[str, Any] = {}
            if getattr(method, "_is_business_logic", False):
                form_config["category"] = getattr(
                    method, "_business_logic_category", "general"
                )
            if action_kind:
                form_config["action_kind"] = action_kind
            resolved_form_config = form_config or None

            results.append(
                {
                    "name": _resolve_method_mutation_field_name(name, method),
                    "operation": "custom",
                    "description": description,
                    "method_name": name,
                    "input_fields": input_fields,
                    "allowed": allowed,
                    "required_permissions": required_permissions,
                    "required_roles": required_roles,
                    "reason": reason,
                    "mutation_type": "custom",
                    "model_name": model_name,
                    "requires_authentication": requires_authentication,
                    "input_type": _resolve_input_type_name(
                        method, name, action_kind, input_fields
                    ),
                    "return_type": _resolve_return_type_name(method),
                    "form_config": resolved_form_config,
                    "success_message": None,
                    "error_messages": None,
                    "action": action_payload,
                    "access_resolver": access_resolver,
                }
            )

        return results
