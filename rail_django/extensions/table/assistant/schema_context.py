"""Permission-scoped model schema introspection for Table AI Search."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

from django.db import models
from graphene.utils.str_converters import to_camel_case, to_snake_case

from ....core.meta import get_model_graphql_meta
from ....generators.filters import get_nested_filter_generator
from ....security.field_permissions import FieldVisibility, field_permission_manager
from ....security.field_permissions.utils import is_path_readable
from ...reporting.assistant.sources import FORBIDDEN_FIELD_NAMES

MAX_SCALAR_FIELDS = 30
MAX_CUSTOM_FILTERS = 12
MAX_RELATIONS = 16
MAX_RELATION_SUBFIELDS = 6
MAX_CHOICES = 35

_PRIORITY_RELATIONS = (
    "supplier",
    "department",
    "beneficiar",
    "beneficiary",
    "project",
    "category",
    "sub_category",
    "lines",
    "items",
    "order",
    "purchase_order",
    "purchase_request",
    "lots",
    "activities",
    "tags",
    "payment_requests",
    "bills",
    "created_by",
    "assigned_to",
)

_LOW_PRIORITY_RELATIONS = frozenset({
    "attachments",
    "documents",
    "reception_events",
    "penalties",
    "approvals",
    "approval_steps",
    "history",
    "audit_logs",
    "notifications",
    "comments",
})

_NOISY_REL_SUBFIELDS = frozenset({
    "id",
    "sequence",
    "locked_at",
    "uploaded_at",
    "created_at",
    "updated_at",
})

_SKIP_WHERE_KEYS = frozenset({
    "AND",
    "OR",
    "NOT",
    "quick",
    "include",
    "search",
    "_window",
    "_subquery",
    "_exists",
    "_compare",
})

_PRIORITY_REL_SUBFIELDS = (
    "name",
    "code",
    "title",
    "reference",
    "order_number",
    "number",
    "label",
    "status",
    "description",
    "username",
    "first_name",
    "last_name",
    "email",
    "category",
)

_SKIP_FIELD_TYPES = (
    models.FileField,
    models.BinaryField,
    models.JSONField,
)

_TEXT_FIELD_TYPES = (
    models.CharField,
    models.TextField,
    models.EmailField,
    models.SlugField,
)

_NUMBER_FIELD_TYPES = (
    models.IntegerField,
    models.FloatField,
    models.DecimalField,
)

_DATE_FIELD_TYPES = (models.DateField,)
_DATETIME_FIELD_TYPES = (models.DateTimeField,)
_BOOLEAN_FIELD_TYPES = (models.BooleanField,)


@dataclass(frozen=True)
class InspectTarget:
    alias: str
    orm_path: str
    graphql_path: str
    label: str
    is_to_many: bool = False
    is_categorical: bool = False
    has_choices: bool = False
    priority: int = 100


@dataclass(frozen=True)
class ScalarFieldInfo:
    orm_name: str
    graphql_name: str
    label: str
    kind: str
    operators: tuple[str, ...]
    choices: tuple[tuple[str, str], ...] = ()
    sortable: bool = True
    inspectable: bool = False
    is_custom: bool = False


@dataclass(frozen=True)
class RelationInfo:
    orm_name: str
    graphql_name: str
    filter_key: str
    label: str
    is_to_many: bool
    count_key: Optional[str]
    none_key: Optional[str]
    subfields: tuple[ScalarFieldInfo, ...] = ()


@dataclass(frozen=True)
class ModelAiContext:
    app_label: str
    model_name: str
    model_cls: type[models.Model]
    schema_name: str
    verbose_name: str
    verbose_name_plural: str
    where_input_type: Any
    fields: tuple[ScalarFieldInfo, ...]
    relations: tuple[RelationInfo, ...]
    presets: tuple[tuple[str, str], ...]
    supports_quick: bool
    sortable_fields: tuple[str, ...]
    inspectable_paths: dict[str, InspectTarget] = field(default_factory=dict)
    examples: tuple[str, ...] = ()
    ai_search_hint: str = ""


def is_forbidden_segment(name: str) -> bool:
    return to_snake_case(name or "").lower() in FORBIDDEN_FIELD_NAMES


def is_forbidden_path(path: str) -> bool:
    cleaned = (path or "").replace(".", "__")
    return any(is_forbidden_segment(part) for part in cleaned.split("__") if part)


def _is_field_visible(user: Any, model_cls: type[models.Model], field_name: str) -> bool:
    if is_forbidden_segment(field_name):
        return False
    try:
        decision = field_permission_manager.check_field_permission(
            user,
            model_cls,
            field_name,
            operation_type="read",
        )
        can_read = getattr(decision, "can_read", getattr(decision, "allowed", False))
        visibility = getattr(decision, "visibility", FieldVisibility.VISIBLE)
        if not can_read or visibility != FieldVisibility.VISIBLE:
            return False
    except Exception:
        return False
    return is_path_readable(user, model_cls, field_name)


def _field_kind(django_field: models.Field) -> str:
    if getattr(django_field, "choices", None):
        return "choice"
    if isinstance(django_field, _DATETIME_FIELD_TYPES):
        return "datetime"
    if isinstance(django_field, _DATE_FIELD_TYPES):
        return "date"
    if isinstance(django_field, _BOOLEAN_FIELD_TYPES):
        return "boolean"
    if isinstance(django_field, _NUMBER_FIELD_TYPES):
        return "number"
    if isinstance(django_field, (models.AutoField, models.UUIDField)):
        return "id"
    if isinstance(django_field, _TEXT_FIELD_TYPES):
        return "string"
    return "string"


def _extract_choices(django_field: models.Field) -> tuple[tuple[str, str], ...]:
    raw = getattr(django_field, "choices", None)
    if not raw:
        return ()
    out: list[tuple[str, str]] = []
    for entry in raw:
        if not isinstance(entry, (list, tuple)) or len(entry) != 2:
            continue
        code, label = entry
        if isinstance(label, (list, tuple)):
            for sub_code, sub_label in label:
                out.append((str(sub_code), str(sub_label)))
                if len(out) >= MAX_CHOICES:
                    return tuple(out)
        else:
            out.append((str(code), str(label)))
            if len(out) >= MAX_CHOICES:
                return tuple(out)
    return tuple(out)


def _unwrap_input_type(field_obj: Any) -> Any:
    raw = getattr(field_obj, "type", field_obj)
    while hasattr(raw, "of_type"):
        raw = raw.of_type
    return raw


def _where_field_map(where_input_type: Any) -> dict[str, tuple[str, Any]]:
    """Map camelCase and snake_case keys to ``(graphql_camel_key, input_field)``."""
    meta = getattr(where_input_type, "_meta", None)
    fields = getattr(meta, "fields", None) or {}
    mapping: dict[str, tuple[str, Any]] = {}
    for snake_key, field_obj in fields.items():
        if snake_key in ("AND", "OR", "NOT"):
            mapping[snake_key] = (snake_key, field_obj)
            continue
        if snake_key == "in_":
            camel_key = "in"
        else:
            camel_key = to_camel_case(snake_key)
        mapping[camel_key] = (camel_key, field_obj)
        mapping[snake_key] = (camel_key, field_obj)
    return mapping


def _operators_for_where_field(where_field_obj: Any) -> tuple[str, ...]:
    input_cls = _unwrap_input_type(where_field_obj)
    meta = getattr(input_cls, "_meta", None)
    fields = getattr(meta, "fields", None) or {}
    ops: list[str] = []
    for op_name in fields.keys():
        if op_name in ("regex", "iregex"):
            continue
        ops.append("in" if op_name == "in_" else to_camel_case(op_name))
    return tuple(ops)


def _extract_scalar_fields(
    model_cls: type[models.Model],
    where_input_type: Any,
    user: Any,
    graphql_meta: Any,
    *,
    limit: int = MAX_SCALAR_FIELDS,
    parent_model: Optional[type[models.Model]] = None,
    parent_rel_orm: Optional[str] = None,
) -> list[ScalarFieldInfo]:
    where_map = _where_field_map(where_input_type)
    allowed_order = set(getattr(getattr(graphql_meta, "ordering", None), "allowed", None) or [])
    items: list[ScalarFieldInfo] = []

    concrete_fields = [
        f for f in model_cls._meta.get_fields()
        if getattr(f, "concrete", False)
        and not getattr(f, "is_relation", False)
        and not isinstance(f, _SKIP_FIELD_TYPES)
    ]

    if parent_rel_orm:
        priority = {name: idx for idx, name in enumerate(_PRIORITY_REL_SUBFIELDS)}
        filtered = [f for f in concrete_fields if f.name not in _NOISY_REL_SUBFIELDS]
        if filtered:
            concrete_fields = filtered
        concrete_fields.sort(key=lambda f: (priority.get(f.name, 999), f.name))

    for django_field in concrete_fields:
        orm_name = django_field.name
        if is_forbidden_segment(orm_name):
            continue
        if hasattr(graphql_meta, "should_expose_field") and not graphql_meta.should_expose_field(orm_name):
            continue
        if not _is_field_visible(user, model_cls, orm_name):
            continue
        if parent_model and parent_rel_orm:
            if not is_path_readable(user, parent_model, f"{parent_rel_orm}__{orm_name}"):
                continue

        camel = to_camel_case(orm_name)
        entry = where_map.get(camel) or where_map.get(orm_name)
        if entry is None:
            continue
        graphql_name, where_field_obj = entry
        ops = _operators_for_where_field(where_field_obj)
        if not ops:
            continue

        kind = _field_kind(django_field)
        choices = _extract_choices(django_field)
        label = str(getattr(django_field, "verbose_name", orm_name)).strip() or orm_name
        sortable = (not allowed_order) or (orm_name in allowed_order)
        inspectable = (
            not getattr(django_field, "primary_key", False)
            and isinstance(django_field, _TEXT_FIELD_TYPES)
        )
        items.append(
            ScalarFieldInfo(
                orm_name=orm_name,
                graphql_name=graphql_name,
                label=label,
                kind=kind,
                operators=ops,
                choices=choices,
                sortable=sortable,
                inspectable=inspectable,
            )
        )
        if len(items) >= limit:
            break

    return items


def _infer_custom_filter_kind(where_field_obj: Any, ops: tuple[str, ...]) -> str:
    input_cls = _unwrap_input_type(where_field_obj)
    cls_name = getattr(input_cls, "__name__", "")
    if "Boolean" in cls_name:
        return "boolean"
    if "DateTime" in cls_name or "hour" in ops:
        return "datetime"
    if "Date" in cls_name or "thisMonth" in ops:
        return "date"
    if "Int" in cls_name or "Float" in cls_name or "Decimal" in cls_name:
        return "number"
    if "String" in cls_name or "icontains" in ops:
        return "string"
    return "boolean" if not ops else "string"


def _extract_custom_filters(
    model_cls: type[models.Model],
    where_input_type: Any,
    existing_orm_names: set[str],
    existing_rel_names: set[str],
) -> list[ScalarFieldInfo]:
    """Extract custom ``@filter`` and computed filters exposed on ``WhereInput``."""
    meta = getattr(where_input_type, "_meta", None)
    raw_fields = getattr(meta, "fields", None) or {}
    custom: list[ScalarFieldInfo] = []

    for snake_key, field_obj in raw_fields.items():
        if (
            snake_key in _SKIP_WHERE_KEYS
            or snake_key in existing_orm_names
            or snake_key in existing_rel_names
            or snake_key.startswith("_")
            or snake_key.endswith(("_rel", "_some", "_every", "_none", "_count", "_agg", "_cond_agg", "_trunc", "_extract"))
            or is_forbidden_segment(snake_key)
        ):
            continue
        input_cls = _unwrap_input_type(field_obj)
        nested_meta = getattr(input_cls, "_meta", None)
        nested_fields = getattr(nested_meta, "fields", None) or {}
        # Skip nested WhereInputs (relations)
        if "AND" in nested_fields or "OR" in nested_fields:
            continue

        camel_key = to_camel_case(snake_key)
        ops = _operators_for_where_field(field_obj)
        kind = _infer_custom_filter_kind(field_obj, ops)
        raw_desc = getattr(field_obj, "description", None) or snake_key.replace("_", " ")
        label = str(raw_desc).strip().splitlines()[0][:80]
        custom.append(
            ScalarFieldInfo(
                orm_name=snake_key,
                graphql_name=camel_key,
                label=label,
                kind=kind,
                operators=ops,
                choices=(),
                sortable=False,
                inspectable=False,
                is_custom=True,
            )
        )
        if len(custom) >= MAX_CUSTOM_FILTERS:
            break
    return custom


def _extract_relations(
    model_cls: type[models.Model],
    where_input_type: Any,
    user: Any,
    graphql_meta: Any,
    schema_name: str,
) -> list[RelationInfo]:
    where_map = _where_field_map(where_input_type)
    relations: list[RelationInfo] = []

    rel_priority = {name: idx for idx, name in enumerate(_PRIORITY_RELATIONS)}
    candidate_rels = [
        rel for rel in model_cls._meta.get_fields()
        if getattr(rel, "is_relation", False)
    ]
    candidate_rels.sort(
        key=lambda rel: (
            rel_priority.get(
                getattr(rel, "name", "") or "",
                200 if (getattr(rel, "name", "") or "") in _LOW_PRIORITY_RELATIONS else 100,
            ),
            0 if getattr(rel, "concrete", False) else 1,
            getattr(rel, "name", "") or "",
        )
    )

    for rel in candidate_rels:
        orm_name = getattr(rel, "name", None) or getattr(rel, "get_accessor_name", lambda: None)()
        if not orm_name or orm_name.startswith("_") or is_forbidden_segment(orm_name):
            continue
        related_model = getattr(rel, "related_model", None)
        if not related_model or not isinstance(related_model, type) or not issubclass(related_model, models.Model):
            continue
        if related_model._meta.abstract or related_model._meta.auto_created:
            continue
        if getattr(rel, "concrete", False) and hasattr(graphql_meta, "should_expose_field"):
            if not graphql_meta.should_expose_field(orm_name):
                continue

        camel = to_camel_case(orm_name)
        is_to_many = bool(getattr(rel, "many_to_many", False) or getattr(rel, "one_to_many", False))

        if is_to_many:
            some_entry = where_map.get(f"{camel}Some") or where_map.get(f"{orm_name}_some")
            if some_entry is None:
                continue
            filter_key, rel_field_obj = some_entry
            none_entry = where_map.get(f"{camel}None") or where_map.get(f"{orm_name}_none")
            count_entry = where_map.get(f"{camel}Count") or where_map.get(f"{orm_name}_count")
            none_key = none_entry[0] if none_entry else None
            count_key = count_entry[0] if count_entry else None
        else:
            rel_entry = (
                where_map.get(f"{camel}Rel")
                or where_map.get(f"{orm_name}_rel")
                or where_map.get(camel)
                or where_map.get(orm_name)
            )
            if rel_entry is None:
                continue
            filter_key, rel_field_obj = rel_entry
            none_key = None
            count_key = None

        nested_where_cls = _unwrap_input_type(rel_field_obj)
        nested_meta = getattr(nested_where_cls, "_meta", None)
        if not nested_meta or not getattr(nested_meta, "fields", None):
            continue

        rel_graphql_meta = get_model_graphql_meta(related_model)
        subfields = _extract_scalar_fields(
            related_model,
            nested_where_cls,
            user,
            rel_graphql_meta,
            limit=MAX_RELATION_SUBFIELDS,
            parent_model=model_cls,
            parent_rel_orm=orm_name,
        )
        if not subfields:
            continue

        raw_label = getattr(rel, "verbose_name", None) or getattr(related_model._meta, "verbose_name", orm_name)
        label = str(raw_label).strip() or orm_name
        relations.append(
            RelationInfo(
                orm_name=orm_name,
                graphql_name=camel,
                filter_key=filter_key,
                label=label,
                is_to_many=is_to_many,
                count_key=count_key,
                none_key=none_key,
                subfields=tuple(subfields),
            )
        )
        if len(relations) >= MAX_RELATIONS:
            break

    return relations


def _build_inspectable_paths(
    fields: list[ScalarFieldInfo],
    relations: list[RelationInfo],
) -> dict[str, InspectTarget]:
    rel_priority = {name: idx for idx, name in enumerate(_PRIORITY_RELATIONS)}
    targets: dict[str, InspectTarget] = {}
    for f in fields:
        if not f.inspectable:
            continue
        has_choices = bool(f.choices)
        is_cat = has_choices or f.orm_name in {"status", "state", "type", "kind", "category", "mode", "currency"}
        prio = 150 if has_choices else (40 if f.orm_name in {"name", "title", "code", "category"} else 90)
        targets[f.graphql_name] = InspectTarget(
            alias=f.graphql_name,
            orm_path=f.orm_name,
            graphql_path=f.graphql_name,
            label=f.label,
            is_to_many=False,
            is_categorical=is_cat,
            has_choices=has_choices,
            priority=prio,
        )
    for rel in relations:
        r_prio = rel_priority.get(
            rel.orm_name,
            200 if rel.orm_name in _LOW_PRIORITY_RELATIONS else 80,
        )
        for sub in rel.subfields:
            if not sub.inspectable:
                continue
            alias = f"{rel.graphql_name}.{sub.graphql_name}"
            has_choices = bool(sub.choices)
            is_display_sub = sub.orm_name in {"name", "code", "label", "title", "category", "description"}
            is_cat = (not rel.is_to_many) and sub.orm_name in {"name", "code", "label", "title", "status", "category"}
            sub_bonus = 0 if sub.orm_name in {"name", "code"} else (10 if is_display_sub else 40)
            targets[alias] = InspectTarget(
                alias=alias,
                orm_path=f"{rel.orm_name}__{sub.orm_name}",
                graphql_path=f"{rel.filter_key}.{sub.graphql_name}",
                label=f"{rel.label} · {sub.label}",
                is_to_many=rel.is_to_many,
                is_categorical=is_cat,
                has_choices=has_choices,
                priority=r_prio + sub_bonus,
            )
    return targets


def _build_examples(
    verbose_plural: str,
    fields: list[ScalarFieldInfo],
    relations: list[RelationInfo],
) -> tuple[str, ...]:
    examples: list[str] = []
    choice_field = next((f for f in fields if f.choices), None)
    date_field = next((f for f in fields if f.kind in ("date", "datetime")), None)
    num_field = next((f for f in fields if f.kind == "number" and not f.orm_name.endswith("id")), None)
    rel_with_name = next(
        (r for r in relations if not r.is_to_many and any(s.orm_name in ("name", "title", "code") for s in r.subfields)),
        None,
    )

    if choice_field and choice_field.choices:
        _, first_label = choice_field.choices[0]
        examples.append(f"{verbose_plural} avec {choice_field.label.lower()} « {first_label} »")
    if date_field:
        examples.append(f"{verbose_plural} créés ou datés ce mois-ci")
    if num_field:
        examples.append(f"Trier par {num_field.label.lower()} décroissant")
    if rel_with_name:
        examples.append(f"Filtrer par {rel_with_name.label.lower()}")
    if not examples:
        examples.append(f"Afficher les derniers {verbose_plural.lower()}")
    return tuple(examples[:4])


def build_model_context(
    model_cls: type[models.Model],
    user: Any,
    *,
    schema_name: str = "default",
) -> ModelAiContext:
    graphql_meta = get_model_graphql_meta(model_cls)
    generator = get_nested_filter_generator(schema_name)
    where_input_type = generator.generate_where_input(model_cls)

    fields = _extract_scalar_fields(model_cls, where_input_type, user, graphql_meta)
    relations = _extract_relations(model_cls, where_input_type, user, graphql_meta, schema_name)
    custom_filters = _extract_custom_filters(
        model_cls,
        where_input_type,
        existing_orm_names={f.orm_name for f in fields},
        existing_rel_names={r.orm_name for r in relations},
    )
    all_fields = [*fields, *custom_filters]

    filtering_cfg = getattr(graphql_meta, "filtering", None)
    raw_presets = getattr(filtering_cfg, "presets", None) or {}
    presets: list[tuple[str, str]] = []
    if isinstance(raw_presets, dict):
        for preset_name, preset_def in raw_presets.items():
            desc = ""
            if isinstance(preset_def, dict):
                desc = str(preset_def.get("description") or preset_def.get("label") or "")
            presets.append((str(preset_name), desc))

    where_map = _where_field_map(where_input_type)
    supports_quick = "quick" in where_map

    sortable: list[str] = [f.graphql_name for f in fields if f.sortable]
    for rel in relations:
        if not rel.is_to_many:
            for sub in rel.subfields[:3]:
                if sub.sortable:
                    sortable.append(f"{rel.graphql_name}__{sub.graphql_name}")

    verbose_name = str(model_cls._meta.verbose_name or model_cls.__name__).capitalize()
    verbose_plural = str(model_cls._meta.verbose_name_plural or verbose_name).capitalize()

    inspectable_paths = _build_inspectable_paths(fields, relations)
    examples = _build_examples(verbose_plural, fields, relations)

    custom_meta = getattr(graphql_meta, "custom_metadata", None)
    raw_hint = custom_meta.get("ai_search_hint", "") if isinstance(custom_meta, dict) else ""
    ai_search_hint = str(raw_hint).strip()[:350] if raw_hint else ""

    return ModelAiContext(
        app_label=model_cls._meta.app_label,
        model_name=model_cls.__name__,
        model_cls=model_cls,
        schema_name=schema_name,
        verbose_name=verbose_name,
        verbose_name_plural=verbose_plural,
        where_input_type=where_input_type,
        fields=tuple(all_fields),
        relations=tuple(relations),
        presets=tuple(presets),
        supports_quick=supports_quick,
        sortable_fields=tuple(sortable),
        inspectable_paths=inspectable_paths,
        examples=examples,
        ai_search_hint=ai_search_hint,
    )


__all__ = [
    "InspectTarget",
    "ModelAiContext",
    "RelationInfo",
    "ScalarFieldInfo",
    "build_model_context",
    "is_forbidden_path",
    "is_forbidden_segment",
]
