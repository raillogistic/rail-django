"""
ReportingVisualizationTemplate model for the BI reporting module.

Provides reusable visualization templates that can be instantiated against
any compatible dataset. Templates define slot-based dimension/metric bindings
and default configurations.

Attributes:
    ReportingVisualizationTemplate: Reusable template model for visualizations.
"""

from __future__ import annotations

import copy
import re
from typing import Any, Optional

from django.db import models

from rail_django.core.meta import GraphQLMeta as GraphQLMetaBase
from rail_django.core.decorators import action_form

from ..security import _reporting_roles, _reporting_operations, dataset_is_visible_to_user


class ReportingVisualizationTemplate(models.Model):
    """
    Template réutilisable de visualisation applicable à n'importe quel dataset.

    Un template définit des « slots » pour les dimensions et métriques que
    l'utilisateur lie à des champs concrets lors de l'instanciation.

    Attributes:
        code: Identifiant unique slug du template.
        title: Titre du template.
        description: Description détaillée de l'utilisation du template.
        kind: Type de visualisation (doit correspondre au registre).
        config_template: Configuration avec placeholders ``{{slot_name}}``.
        dimension_slots: Définitions des slots de dimensions.
        metric_slots: Définitions des slots de métriques.
        default_options: Options UI par défaut.
        tags: Tags de catégorisation pour la recherche.
        is_published: Indique si le template est visible.
        created_at: Horodatage de création.
        updated_at: Horodatage de mise à jour.

    Example dimension_slots::

        [
            {"name": "category", "role": "x_axis", "required": true, "label": "Axe X"},
            {"name": "series", "role": "color", "required": false, "label": "Serie"}
        ]

    Example metric_slots::

        [
            {"name": "value", "role": "y_axis", "required": true, "label": "Valeur"},
            {"name": "size", "role": "size", "required": false, "label": "Taille"}
        ]
    """

    code = models.SlugField(
        unique=True,
        max_length=80,
        verbose_name="Code",
    )
    title = models.CharField(
        max_length=120,
        verbose_name="Titre",
    )
    description = models.TextField(
        blank=True,
        verbose_name="Description",
    )
    kind = models.CharField(
        max_length=30,
        verbose_name="Type de visualisation",
        help_text="Identifiant du type de visualisation (ex: bar, line, kpi).",
    )
    config_template = models.JSONField(
        default=dict,
        verbose_name="Template de configuration",
        help_text="Configuration avec placeholders {{slot_name}} remplaces lors de l instanciation.",
    )
    dimension_slots = models.JSONField(
        default=list,
        verbose_name="Slots dimensions",
        help_text="Liste de slots: [{name, role, required, label, help_text}].",
    )
    metric_slots = models.JSONField(
        default=list,
        verbose_name="Slots metriques",
        help_text="Liste de slots: [{name, role, required, label, help_text}].",
    )
    default_options = models.JSONField(
        default=dict,
        verbose_name="Options par defaut",
        help_text="Options UI par defaut (theme, animations, couleurs).",
    )
    tags = models.JSONField(
        default=list,
        verbose_name="Tags",
        help_text="Tags pour categoriser et rechercher les templates.",
    )
    is_published = models.BooleanField(
        default=True,
        verbose_name="Publie",
    )
    created_at = models.DateTimeField(
        auto_now_add=True,
        verbose_name="Creation",
    )
    updated_at = models.DateTimeField(
        auto_now=True,
        verbose_name="Mise a jour",
    )

    class Meta:
        app_label = "rail_django"
        verbose_name = "Template de visualisation BI"
        verbose_name_plural = "Templates de visualisation BI"
        ordering = ["kind", "title"]

    class GraphQLMeta(GraphQLMetaBase):
        filtering = GraphQLMetaBase.Filtering(
            quick=["code", "title", "description"],
            fields={
                "kind": GraphQLMetaBase.FilterField(lookups=["exact"]),
                "is_published": GraphQLMetaBase.FilterField(lookups=["exact"]),
            },
        )
        ordering = GraphQLMetaBase.Ordering(
            allowed=["id", "title", "code", "kind", "created_at"],
            default=["title"],
        )
        fields = GraphQLMetaBase.Fields(
            read_only=["created_at", "updated_at"],
        )
        access = GraphQLMetaBase.AccessControl(
            roles=_reporting_roles(),
            operations=_reporting_operations(),
        )

    def __str__(self) -> str:
        return f"{self.title} ({self.kind})"

    def _resolve_config(self, bindings: dict[str, str]) -> dict[str, Any]:
        """
        Resolve placeholders in config_template recursively without JSON string interpolation.
        """
        placeholder_exact = re.compile(r"^\{\{(\w+)\}\}$")
        placeholder_inline = re.compile(r"\{\{(\w+)\}\}")

        def _substitute(node: Any) -> Any:
            if isinstance(node, dict):
                return {key: _substitute(value) for key, value in node.items()}
            if isinstance(node, list):
                return [_substitute(item) for item in node]
            if isinstance(node, str):
                exact_match = placeholder_exact.match(node)
                if exact_match:
                    slot = exact_match.group(1)
                    return bindings[slot] if slot in bindings else None
                return placeholder_inline.sub(
                    lambda match: str(bindings[match.group(1)])
                    if match.group(1) in bindings
                    else "",
                    node,
                )
            return copy.deepcopy(node)

        return _substitute(self.config_template or {})

    @action_form(
        title="Instancier le template",
        description="Cree une visualisation concrete a partir du template et des bindings.",
        submit_label="Creer",
        fields={
            "dataset_id": {
                "label": "ID du dataset",
                "type": "number",
                "help_text": "ID du ReportingDataset cible.",
            },
            "bindings": {
                "label": "Bindings",
                "type": "json",
                "help_text": "Mapping slot -> champ du dataset. Ex: {\"category\": \"region\", \"value\": \"revenue\"}.",
            },
            "code": {
                "label": "Code",
                "type": "text",
                "help_text": "Code unique pour la visualisation creee.",
            },
            "title_override": {
                "label": "Titre (optionnel)",
                "type": "text",
            },
        },
    )
    def instantiate(
        self,
        dataset_id: int,
        bindings: Optional[dict] = None,
        code: str = "",
        title_override: str = "",
        context: Any = None,
    ) -> dict:
        """
        Create a ReportingVisualization from this template with bindings.

        Args:
            dataset_id: ID of the target dataset.
            bindings: Mapping of slot names to actual field paths.
            code: Unique code for the new visualization.
            title_override: Optional title override.
            context: Optional execution context for visibility and field checks.

        Returns:
            Dictionary with created visualization details.
        """
        from .visualization import ReportingVisualization
        from .dataset import ReportingDataset

        bindings = bindings or {}
        if not isinstance(bindings, dict):
            return {
                "success": False,
                "error": "Les bindings doivent etre un objet JSON.",
            }

        dataset = ReportingDataset.objects.filter(pk=dataset_id).first()
        if dataset is None:
            return {
                "success": False,
                "error": f"Dataset introuvable: {dataset_id}",
            }

        user = getattr(context, "user", None)
        if context is not None and not dataset_is_visible_to_user(dataset, user):
            return {
                "success": False,
                "error": "Acces refuse pour ce dataset.",
            }

        engine = dataset.build_engine(context=context)
        declared_fields = (
            {d.get("field") for d in (dataset.dimensions or []) if d.get("field")}
            | {m.get("field") for m in (dataset.metrics or []) if m.get("field")}
            | set((dataset.metadata or {}).get("record_fields") or [])
            | set((dataset.metadata or {}).get("allowed_fields") or [])
        )
        for slot_name, raw_field in bindings.items():
            if not isinstance(raw_field, str) or not raw_field.strip():
                return {
                    "success": False,
                    "error": f"Champ invalide pour le slot '{slot_name}'.",
                }
            field_path = raw_field.strip()
            if field_path not in declared_fields and not (
                engine._validate_field_path(field_path)
                and engine._is_readable(field_path)
            ):
                return {
                    "success": False,
                    "error": f"Champ non autorise pour le slot '{slot_name}': {field_path}",
                }

        # Validate required slots
        for slot in (self.dimension_slots or []):
            if slot.get("required") and slot.get("name") not in bindings:
                return {
                    "success": False,
                    "error": f"Slot dimension requis manquant: {slot.get('name')}",
                }
        for slot in (self.metric_slots or []):
            if slot.get("required") and slot.get("name") not in bindings:
                return {
                    "success": False,
                    "error": f"Slot metrique requis manquant: {slot.get('name')}",
                }

        # Resolve config
        resolved_config = self._resolve_config(bindings)

        # Build dimensions/metrics from bindings
        query_config = resolved_config.get("query", {})
        if not query_config.get("dimensions"):
            dimensions = []
            for slot in (self.dimension_slots or []):
                field_path = bindings.get(slot.get("name", ""))
                if field_path:
                    dimensions.append({
                        "name": slot.get("name"),
                        "field": field_path,
                        "label": slot.get("label", slot.get("name")),
                    })
            if dimensions:
                query_config["dimensions"] = dimensions

        if not query_config.get("metrics"):
            metrics = []
            for slot in (self.metric_slots or []):
                field_path = bindings.get(slot.get("name", ""))
                if field_path:
                    metrics.append({
                        "name": slot.get("name"),
                        "field": field_path,
                        "aggregation": slot.get("aggregation", "sum"),
                        "label": slot.get("label", slot.get("name")),
                    })
            if metrics:
                query_config["metrics"] = metrics

        resolved_config["query"] = query_config

        viz = ReportingVisualization.objects.create(
            dataset_id=dataset_id,
            code=code or f"{self.code}_{dataset_id}",
            title=title_override or f"{self.title}",
            kind=self.kind,
            config=resolved_config,
            options=copy.deepcopy(self.default_options or {}),
        )

        return {
            "success": True,
            "visualization_id": viz.id,
            "visualization_code": viz.code,
            "template_code": self.code,
        }


__all__ = ["ReportingVisualizationTemplate"]
