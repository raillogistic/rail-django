"""
Generator for unified relation input types.
"""

from typing import Type, Optional, Dict
import graphene
from django.db import models
from .relation_config import FieldRelationConfig
from ...utils.hashing import short_hash


class RelationInputTypeGenerator:
    """Generates unified relation input types (connect/create/update/etc)."""

    def __init__(self, type_generator):
        self.type_generator = type_generator
        self._registry: Dict[str, Type[graphene.InputObjectType]] = {}

    def _config_signature(self, config: Optional[FieldRelationConfig]) -> str:
        """Return a cache signature for config values that shape generated fields."""
        style = str(getattr(config, "style", "unified") if config else "unified").lower()
        connect = bool(config.connect.enabled) if config else True
        create = bool(config.create.enabled) if config else True
        update = bool(config.update.enabled) if config else True
        disconnect = bool(config.disconnect.enabled) if config else True
        set_enabled = bool(config.set.enabled) if config else True
        return (
            f"{style}:{int(connect)}:{int(create)}:{int(update)}:"
            f"{int(disconnect)}:{int(set_enabled)}"
        )

    def generate_relation_input_type(
        self,
        related_model: Type[models.Model],
        relation_type: str,  # "fk", "o2o", "m2m", "reverse"
        parent_model: Optional[Type[models.Model]] = None,
        depth: int = 0,
        config: Optional[FieldRelationConfig] = None,
        remote_field_name: Optional[str] = None,
    ) -> Type[graphene.InputObjectType]:
        """
        Generates a unified input type for a relationship.

        Example for FK:
        class AuthorRelationInput(InputObjectType):
            connect = ID()
            create = CreateAuthorInput()
            update = UpdateAuthorInput()
        """
        # Create unique cache key
        config_signature = self._config_signature(config)
        cache_key = f"{related_model._meta.label_lower}_{relation_type}_Input"
        if parent_model:
            cache_key += f"_from_{parent_model._meta.label_lower}"
        if remote_field_name:
            cache_key += f"_exclude_{remote_field_name}"
        
        cache_key += f"_depth{depth}_cfg_{config_signature}"

        if cache_key in self._registry:
            return self._registry[cache_key]

        fields = {}

        # 1. Connect (ID) - Always available for all relation types
        is_list = relation_type in ("m2m", "reverse")

        connect_enabled = config.connect.enabled if config else True
        if connect_enabled:
            if is_list:
                fields["connect"] = graphene.InputField(graphene.List(graphene.ID))
            else:
                fields["connect"] = graphene.InputField(graphene.ID)

        # 2. Disconnect operation
        # - M2M/Reverse: accepts list of IDs to remove
        # - Singular FK/O2O: accepts boolean flag to clear current relation
        disconnect_enabled = config.disconnect.enabled if config else True
        if disconnect_enabled:
            if is_list:
                fields["disconnect"] = graphene.InputField(graphene.List(graphene.ID))
            else:
                fields["disconnect"] = graphene.InputField(graphene.Boolean)

        # 3. Set operation
        # - M2M/Reverse: replace all by list of IDs
        # - Singular FK/O2O: replace current relation by ID (or null)
        set_enabled = config.set.enabled if config else True
        if set_enabled:
            if is_list:
                fields["set"] = graphene.InputField(graphene.List(graphene.ID))
            else:
                fields["set"] = graphene.InputField(graphene.ID)

        style = getattr(config, "style", "unified") if config else "unified"

        # 4. Create (Input)
        create_enabled = config.create.enabled if config else True
        if str(style).lower() == "id_only":
            create_enabled = False
        max_depth = getattr(self.type_generator.mutation_settings, "relation_max_nesting_depth", 3)

        if depth < max_depth and create_enabled:
            # Pass remote_field_name as excluded field to generate_input_type
            exclude_fields = [remote_field_name] if remote_field_name else None

            try:
                # We need the Input type for the related model.
                # We ask TypeGenerator for it.
                # Note: We use 'create' mutation type for the nested object.
                nested_create_input = self.type_generator.generate_input_type(
                    related_model,
                    mutation_type="create",
                    partial=False,
                    include_reverse_relations=False,  # Prevent explosion
                    exclude_fields=exclude_fields,
                    depth=depth + 1
                )
            except ValueError:
                nested_create_input = None

            if nested_create_input is not None:
                if is_list:
                    fields["create"] = graphene.InputField(graphene.List(nested_create_input))
                else:
                    fields["create"] = graphene.InputField(nested_create_input)

        # 5. Update (Input)
        update_enabled = config.update.enabled if config else True
        if str(style).lower() == "id_only":
            update_enabled = False
        if depth < max_depth and update_enabled:
            # For update, we usually need the ID to identify WHICH object to update
            # inside the nested payload.
            try:
                nested_update_input = self.type_generator.generate_input_type(
                    related_model,
                    mutation_type="update",
                    partial=True,
                    include_reverse_relations=False,
                    depth=depth + 1
                )
            except ValueError:
                nested_update_input = None

            if nested_update_input is not None:
                if is_list:
                    fields["update"] = graphene.InputField(graphene.List(nested_update_input))
                else:
                    fields["update"] = graphene.InputField(nested_update_input)

        # Create the InputObjectType dynamically (include relation_type to avoid FK/M2M collisions)
        kind_labels = {
            "fk": "Fk",
            "o2o": "O2O",
            "m2m": "M2M",
            "reverse": "Reverse",
        }
        kind_label = kind_labels.get(
            str(relation_type).lower(),
            str(relation_type).title(),
        )
        type_name = f"{related_model.__name__}{kind_label}RelationInput"
        if parent_model:
            type_name = (
                f"{parent_model.__name__}{related_model.__name__}{kind_label}RelationInput"
            )
        if remote_field_name:
            type_name += f"Exclude{remote_field_name.title()}"
        if config_signature != "unified:1:1:1:1:1":
            token = short_hash(config_signature, length=8)
            type_name += f"Cfg{token}"
        
        if depth > 0:
            type_name += f"Level{depth}"

        relation_input = type(
            type_name,
            (graphene.InputObjectType,),
            fields
        )

        self._registry[cache_key] = relation_input
        return relation_input
