"""
GraphQL types for Metadata V2.

This module contains Graphene ObjectType classes for model schema introspection.
"""

import graphene


class ChoiceType(graphene.ObjectType):
    """Choice option for select fields."""

    value = graphene.String(required=True)
    label = graphene.String(required=True)
    group = graphene.String()
    disabled = graphene.Boolean()


class ValidatorInfoType(graphene.ObjectType):
    """Validator information."""

    type = graphene.String(required=True)
    params = graphene.JSONString()
    message = graphene.String()


class FSMTransitionType(graphene.ObjectType):
    """FSM state transition."""

    name = graphene.String(required=True)
    source = graphene.List(graphene.String, required=True)
    target = graphene.String(required=True)
    label = graphene.String()
    description = graphene.String()
    permission = graphene.String()
    allowed = graphene.Boolean(required=True)


class FieldSchemaType(graphene.ObjectType):
    """Complete field schema for UI rendering."""

    # Identity
    name = graphene.String(required=True)
    field_name = graphene.String(required=True)
    verbose_name = graphene.String(required=True)
    help_text = graphene.String()

    # Type info
    field_type = graphene.String(required=True)
    graphql_type = graphene.String(required=True)
    python_type = graphene.String()

    # Constraints
    required = graphene.Boolean(required=True)
    nullable = graphene.Boolean(required=True)
    blank = graphene.Boolean(required=True)
    editable = graphene.Boolean(required=True)
    unique = graphene.Boolean(required=True)

    # Value constraints
    max_length = graphene.Int()
    min_length = graphene.Int()
    max_value = graphene.Float()
    min_value = graphene.Float()
    decimal_places = graphene.Int()
    max_digits = graphene.Int()

    # Choices
    choices = graphene.List(ChoiceType)

    # Default
    default_value = graphene.JSONString()
    has_default = graphene.Boolean(required=True)
    auto_now = graphene.Boolean(required=True)
    auto_now_add = graphene.Boolean(required=True)

    # Validators
    validators = graphene.List(ValidatorInfoType)
    regex_pattern = graphene.String()

    # Permissions
    readable = graphene.Boolean(required=True)
    writable = graphene.Boolean(required=True)
    visibility = graphene.String(required=True)

    # Classification flags
    is_primary_key = graphene.Boolean(required=True)
    is_indexed = graphene.Boolean(required=True)
    is_relation = graphene.Boolean(required=True)
    is_computed = graphene.Boolean(required=True)
    is_file = graphene.Boolean(required=True)
    is_image = graphene.Boolean(required=True)
    is_json = graphene.Boolean(required=True)
    is_date = graphene.Boolean(required=True)
    is_datetime = graphene.Boolean(required=True)
    is_numeric = graphene.Boolean(required=True)
    is_boolean = graphene.Boolean(required=True)
    is_text = graphene.Boolean(required=True)
    is_rich_text = graphene.Boolean(required=True)
    is_fsm_field = graphene.Boolean(required=True)

    # FSM
    fsm_transitions = graphene.List(FSMTransitionType)

    # Custom metadata
    custom_metadata = graphene.JSONString()


class RelationshipSchemaType(graphene.ObjectType):
    """Relationship field schema."""

    name = graphene.String(required=True)
    field_name = graphene.String(required=True)
    verbose_name = graphene.String(required=True)
    help_text = graphene.String()

    # Related model
    related_app = graphene.String(required=True)
    related_model = graphene.String(required=True)
    related_model_verbose = graphene.String(required=True)

    # Relationship type
    relation_type = graphene.String(required=True)
    is_reverse = graphene.Boolean(required=True)
    is_to_one = graphene.Boolean(required=True)
    is_to_many = graphene.Boolean(required=True)

    # Config
    on_delete = graphene.String()
    related_name = graphene.String()
    through_model = graphene.String()

    # Constraints
    required = graphene.Boolean(required=True)
    nullable = graphene.Boolean(required=True)
    editable = graphene.Boolean(required=True)

    # Lookup
    lookup_field = graphene.String(required=True)
    search_fields = graphene.List(graphene.String)

    # Permissions
    readable = graphene.Boolean(required=True)
    writable = graphene.Boolean(required=True)
    can_create_inline = graphene.Boolean(required=True)

    # Nested relation operations/config
    relation_operations = graphene.JSONString(
        description="Allowed nested operations for this relation (connect/create/update/etc)."
    )

    # Custom
    custom_metadata = graphene.JSONString()


class InputFieldSchemaType(graphene.ObjectType):
    """Mutation input field schema."""

    name = graphene.String(required=True)
    field_name = graphene.String(required=True)
    field_type = graphene.String(required=True)
    graphql_type = graphene.String(required=True)
    required = graphene.Boolean(required=True)
    default_value = graphene.JSONString()
    description = graphene.String()
    choices = graphene.List(ChoiceType)
    related_model = graphene.String()
    label = graphene.String(description="Form label declared by the action.")
    related_where = graphene.JSONString(
        description='List filter for related_model; "$id" stands for the record the action runs on.'
    )


class MutationSchemaType(graphene.ObjectType):
    """Available mutation schema."""

    name = graphene.String(required=True)
    operation = graphene.String(required=True)
    description = graphene.String()
    method_name = graphene.String()
    input_fields = graphene.List(InputFieldSchemaType, required=True)
    input_type = graphene.String()
    return_type = graphene.String()
    allowed = graphene.Boolean(required=True)
    required_permissions = graphene.List(graphene.String)
    required_roles = graphene.List(graphene.String)
    access_resolver = graphene.String()
    reason = graphene.String()

    # Extra fields for compatibility/frontend
    mutation_type = graphene.String()
    model_name = graphene.String()
    form_config = graphene.JSONString()
    success_message = graphene.String()
    error_messages = graphene.JSONString()
    action = graphene.JSONString()
    requires_authentication = graphene.Boolean()


class FilterOptionSchemaType(graphene.ObjectType):
    """Filter option/operator schema."""

    name = graphene.String(required=True)
    lookup = graphene.String(required=True)
    label = graphene.String(
        required=True, description="Human-readable label (e.g. 'Equals')"
    )
    help_text = graphene.String()
    choices = graphene.List(ChoiceType)
    graphql_type = graphene.String(description="GraphQL type for this operator")
    is_list = graphene.Boolean(description="Whether this operator accepts a list")


class DatePresetType(graphene.ObjectType):
    """Date preset metadata for filter helpers."""

    key = graphene.String(required=True)
    label = graphene.String(required=True)
    days = graphene.Int()
    start_of_period = graphene.String()


class FilterStyleEnum(graphene.Enum):
    """Filter input style."""

    FLAT = "flat"
    NESTED = "nested"


class RelationFilterSchemaType(graphene.ObjectType):
    """Relation filter schema for M2M and reverse relations."""

    name = graphene.String(required=True)
    field_name = graphene.String(required=True)
    relation_type = graphene.String(required=True)
    supports_some = graphene.Boolean(required=True)
    supports_every = graphene.Boolean(required=True)
    supports_none = graphene.Boolean(required=True)
    supports_count = graphene.Boolean(required=True)
    nested_filter_type = graphene.String()


class FilterPresetType(graphene.ObjectType):
    """Filter preset metadata."""

    name = graphene.String(required=True)
    preset_name = graphene.String(required=True)
    description = graphene.String()
    filter_json = graphene.JSONString(required=True)


class FilterSchemaType(graphene.ObjectType):
    """Filter field schema with support for both flat and nested styles."""

    name = graphene.String(required=True)
    field_name = graphene.String(required=True)
    field_label = graphene.String(required=True)
    base_type = graphene.String(
        description="Base type of the field (String, Int, Date, etc.) for UI widget selection"
    )
    is_nested = graphene.Boolean(required=True)
    related_model = graphene.String()
    options = graphene.List(FilterOptionSchemaType, required=True)

    # New fields for nested filter style
    filter_input_type = graphene.String(
        description="Filter input type (e.g., StringFilterInput)"
    )
    available_operators = graphene.List(
        graphene.String, description="Available operators for nested style"
    )
    default_operator = graphene.String()
    preferred_operators = graphene.List(graphene.String)
    date_presets = graphene.List(DatePresetType)
    show_in_quick_filter = graphene.Boolean()
    priority = graphene.Int()


class ComputedFilterSchemaType(graphene.ObjectType):
    """Computed filter schema."""

    name = graphene.String(required=True)
    field_name = graphene.String(required=True)
    filter_type = graphene.String(required=True)
    description = graphene.String()


class FilterConfigType(graphene.ObjectType):
    """Overall filter configuration for a model."""

    style = graphene.Field(FilterStyleEnum, required=True)
    argument_name = graphene.String(
        required=True, description="'where' for nested filtering"
    )
    input_type_name = graphene.String(required=True, description="e.g., UserWhereInput")
    supports_and = graphene.Boolean(required=True)
    supports_or = graphene.Boolean(required=True)
    supports_not = graphene.Boolean(required=True)
    dual_mode_enabled = graphene.Boolean(
        required=True, description="Both filter styles available"
    )
    supports_quick = graphene.Boolean(
        required=True, description="Quick search supported"
    )
    # Advanced filtering capabilities
    supports_fts = graphene.Boolean(
        required=True, description="Full-text search supported"
    )
    supports_aggregation = graphene.Boolean(
        required=True, description="Aggregation filters supported"
    )
    presets = graphene.List(FilterPresetType, description="Available filter presets")
    computed_filters = graphene.List(
        ComputedFilterSchemaType, description="Available computed filters"
    )


class ModelPermissionsType(graphene.ObjectType):
    """Model-level permissions for current user."""

    can_list = graphene.Boolean(required=True)
    can_retrieve = graphene.Boolean(required=True)
    can_create = graphene.Boolean(required=True)
    can_update = graphene.Boolean(required=True)
    can_delete = graphene.Boolean(required=True)
    can_bulk_create = graphene.Boolean(required=True)
    can_bulk_update = graphene.Boolean(required=True)
    can_bulk_delete = graphene.Boolean(required=True)
    can_export = graphene.Boolean(required=True)
    denial_reasons = graphene.JSONString()


class FieldGroupType(graphene.ObjectType):
    """Field grouping hint for frontend organization."""

    key = graphene.String(required=True)
    label = graphene.String(required=True)
    description = graphene.String()
    fields = graphene.List(graphene.String, required=True)
    collapsed = graphene.Boolean()


class TemplateInfoType(graphene.ObjectType):
    """Available template info."""

    key = graphene.String(required=True)
    template_type = graphene.String(
        required=True, description="Template kind: pdf or excel"
    )
    title = graphene.String(required=True)
    description = graphene.String()
    endpoint = graphene.String(required=True)
    url_path = graphene.String()
    guard = graphene.String()
    require_authentication = graphene.Boolean()
    roles = graphene.List(graphene.String)
    permissions = graphene.List(graphene.String)
    allowed = graphene.Boolean()
    denial_reason = graphene.String()
    allow_client_data = graphene.Boolean()
    client_data_fields = graphene.List(graphene.String)
    client_data_schema = graphene.JSONString()


class DetailPermissionSnapshotType(graphene.ObjectType):
    """Detail-specific permission snapshot."""

    model_readable = graphene.Boolean(required=True)
    field_visibility = graphene.JSONString(required=True)
    relation_visibility = graphene.JSONString(required=True)
    action_executability = graphene.JSONString(required=True)
    source_flags = graphene.JSONString(required=True)
    policy = graphene.String(required=True)


class DetailFieldDescriptorType(graphene.ObjectType):
    """Normalized detail field descriptor."""

    name = graphene.String(required=True)
    title = graphene.String()
    type = graphene.String()
    include = graphene.Boolean()
    exclude = graphene.Boolean()
    nested = graphene.JSONString()
    formatter_key = graphene.String()
    permission_key = graphene.String()


class DetailActionDefinitionType(graphene.ObjectType):
    """Metadata-defined action available from a detail view."""

    key = graphene.String(required=True)
    label = graphene.String(required=True)
    scope = graphene.String(required=True)
    mutation_name = graphene.String(required=True)
    input_template = graphene.JSONString()
    confirmation_template = graphene.String()
    permission_key = graphene.String()
    audit_enabled = graphene.Boolean(required=True)
    allowed = graphene.Boolean(required=True)
    reason = graphene.String()


class DetailLayoutNodeType(graphene.ObjectType):
    """Renderable detail layout node."""

    id = graphene.String(required=True)
    type = graphene.String(required=True)
    title = graphene.String()
    order = graphene.Int(required=True)
    fields = graphene.List(DetailFieldDescriptorType, required=True)
    children = graphene.List(lambda: DetailLayoutNodeType, required=True)
    relation_source_id = graphene.String()
    visibility_rule = graphene.JSONString()
    actions = graphene.List(DetailActionDefinitionType, required=True)


class DetailRelationDataSourceType(graphene.ObjectType):
    """Forward/reverse relation source metadata for detail rendering."""

    id = graphene.String(required=True)
    relation_name = graphene.String(required=True)
    related_app = graphene.String(required=True)
    related_model = graphene.String(required=True)
    direction = graphene.String(required=True)
    mode = graphene.String(required=True)
    load_strategy = graphene.String(required=True)
    query_name = graphene.String(required=True)
    lookup_field = graphene.String()
    pagination = graphene.JSONString()
    cache_key = graphene.String(required=True)


class DetailViewContractType(graphene.ObjectType):
    """Resolved detail contract payload."""

    app_label = graphene.String(required=True)
    model_name = graphene.String(required=True)
    query_root = graphene.String(required=True)
    identifier_arg = graphene.String(required=True)
    layout_version = graphene.String(required=True)
    default_include_fields = graphene.List(graphene.String, required=True)
    default_exclude_fields = graphene.List(graphene.String, required=True)
    permissions = graphene.Field(DetailPermissionSnapshotType, required=True)
    layout_nodes = graphene.List(DetailLayoutNodeType, required=True)
    relation_data_sources = graphene.List(DetailRelationDataSourceType, required=True)
    actions = graphene.List(DetailActionDefinitionType, required=True)
    metadata_version = graphene.String()


class DetailContractInputType(graphene.InputObjectType):
    """Input for resolving a detail contract."""

    app = graphene.String(required=True)
    model = graphene.String(required=True)
    object_id = graphene.ID()
    nested = graphene.List(
        graphene.String,
        description="Optional relation names to materialize as explicit nested sections/tables.",
    )


class DetailContractResultType(graphene.ObjectType):
    """Envelope for detail contract resolution."""

    ok = graphene.Boolean(required=True)
    reason = graphene.String()
    contract = graphene.Field(DetailViewContractType)


class DetailBootstrapMinimalType(graphene.ObjectType):
    """Minimal detail bootstrap payload for auto-built detail views."""

    layout_version = graphene.String(required=True)
    default_include_fields = graphene.List(graphene.String, required=True)
    default_exclude_fields = graphene.List(graphene.String, required=True)
    metadata_version = graphene.String()


class FrontendRouteAccessRuleType(graphene.ObjectType):
    """Resolved frontend route access rule."""

    target_type = graphene.String(required=True)
    target = graphene.String(required=True)
    require_authentication = graphene.Boolean(required=True)
    any_permissions = graphene.List(graphene.String, required=True)
    all_permissions = graphene.List(graphene.String, required=True)
    any_roles = graphene.List(graphene.String, required=True)
    all_roles = graphene.List(graphene.String, required=True)
    allowed = graphene.Boolean()
    denial_reason = graphene.String()


class FrontendRouteAccessManifestType(graphene.ObjectType):
    """Frontend route access manifest snapshot."""

    version = graphene.String(required=True)
    rules = graphene.List(FrontendRouteAccessRuleType, required=True)


class ModelInfoType(graphene.ObjectType):
    """Basic model info."""

    app = graphene.String(required=True)
    model = graphene.String(required=True)
    verbose_name = graphene.String(required=True)
    verbose_name_plural = graphene.String(required=True)


class ModelSchemaType(graphene.ObjectType):
    """Complete model schema for UI generation."""

    # Identity
    app = graphene.String(required=True)
    model = graphene.String(required=True)
    verbose_name = graphene.String(required=True)
    verbose_name_plural = graphene.String(required=True)

    # Structure
    primary_key = graphene.String(required=True)
    ordering = graphene.List(graphene.String)
    unique_together = graphene.List(graphene.List(graphene.String))

    # Fields
    fields = graphene.List(FieldSchemaType, required=True)
    relationships = graphene.List(RelationshipSchemaType, required=True)

    # Filters
    filters = graphene.List(FilterSchemaType, required=True)
    filter_config = graphene.Field(
        FilterConfigType, description="Filter style configuration"
    )
    relation_filters = graphene.List(
        RelationFilterSchemaType,
        description="Relation filters for M2M and reverse relations (nested style)",
    )

    # Mutations
    mutations = graphene.List(MutationSchemaType, required=True)

    # Permissions
    permissions = graphene.Field(ModelPermissionsType, required=True)

    # Hints
    field_groups = graphene.List(FieldGroupType)

    # Templates
    templates = graphene.List(TemplateInfoType)

    # Cache
    metadata_version = graphene.String(required=True)

    # Custom
    custom_metadata = graphene.JSONString()
