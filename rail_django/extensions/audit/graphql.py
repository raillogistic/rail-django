"""
GraphQL mutations and inputs for Audit.
"""

from datetime import datetime, timezone
import json
import graphene
from django.conf import settings
from django.core.cache import cache
from graphql import GraphQLError

from ...security import security, EventType, Severity, Outcome
from ...security.context import get_client_ip

_MAX_FRONTEND_METADATA_BYTES = 8192
_MAX_FRONTEND_TEXT_LEN = 512


class FrontendAuditEventInput(graphene.InputObjectType):
    """Input GraphQL pour tracer les actions de l'interface utilisateur."""

    app_name = graphene.String(required=True, description="Nom de l'application ciblée")
    model_name = graphene.String(required=True, description="Nom du modèle ciblé")
    operation = graphene.String(required=True, description="Action métier déclenchée")
    component = graphene.String(
        required=True, description="Composant UI source de l'action"
    )
    description = graphene.String(description="Description libre de l'action")
    severity = graphene.String(
        description="Niveau de gravité (low, medium, high, critical)",
        default_value="info",
    )
    metadata = graphene.JSONString(
        description="Données additionnelles pour aider à la corrélation"
    )
    success = graphene.Boolean(
        description="Indique si l'action a été réalisée avec succès",
        default_value=True,
    )
    source_route = graphene.String(
        description="Route frontend depuis laquelle l'action a été initiée"
    )
    roles = graphene.List(
        graphene.String,
        description="Liste des rôles/permissions détenus côté UI",
    )


class LogFrontendAuditMutation(graphene.Mutation):
    """Mutation GraphQL permettant de journaliser une action utilisateur côté frontend."""

    class Arguments:
        input = graphene.Argument(FrontendAuditEventInput, required=True)

    ok = graphene.Boolean()
    error = graphene.String()

    @staticmethod
    def mutate(root, info, input: dict):
        request = getattr(info, "context", None)
        if request is None:
            raise GraphQLError("Contexte de requête invalide.")
        user = getattr(request, "user", None)
        if not user or not getattr(user, "is_authenticated", False):
            raise GraphQLError(
                "Authentification requise pour journaliser cette action."
            )

        rate_limit = int(getattr(settings, "AUDIT_FRONTEND_RATE_LIMIT_PER_MINUTE", 60) or 60)
        if rate_limit > 0:
            rate_key = f"rail:frontend_audit:rate:{getattr(user, 'id', 'anon')}"
            try:
                if cache.add(rate_key, 1, timeout=60):
                    current = 1
                else:
                    current = cache.incr(rate_key)
                if current > rate_limit:
                    raise GraphQLError("Limite de journalisation frontend atteinte.")
            except GraphQLError:
                raise
            except Exception:
                pass

        metadata = input.get("metadata") or {}
        try:
            serialized_metadata = json.dumps(metadata, default=str)
        except (TypeError, ValueError):
            raise GraphQLError("Métadonnées d'audit invalides.")
        if len(serialized_metadata.encode("utf-8")) > _MAX_FRONTEND_METADATA_BYTES:
            raise GraphQLError("Métadonnées d'audit trop volumineuses.")

        severity_raw = str(input.get("severity") or "info").lower()
        severity_map = {
            "low": Severity.INFO,
            "info": Severity.INFO,
            "debug": Severity.INFO,
            "medium": Severity.WARNING,
            "warning": Severity.WARNING,
            "high": Severity.WARNING,
            "error": Severity.WARNING,
            "critical": Severity.WARNING,
        }
        severity = severity_map.get(severity_raw, Severity.INFO)

        derived_roles: list[str] = []
        try:
            from ...security.rbac.manager import role_manager

            derived_roles = list(role_manager.get_user_roles(user) or [])
        except Exception:
            derived_roles = []

        description = input.get("description")
        if isinstance(description, str) and len(description) > _MAX_FRONTEND_TEXT_LEN:
            description = description[:_MAX_FRONTEND_TEXT_LEN]
        source_route = input.get("source_route")
        if isinstance(source_route, str) and len(source_route) > _MAX_FRONTEND_TEXT_LEN:
            source_route = source_route[:_MAX_FRONTEND_TEXT_LEN]

        additional_data = {
            "app_name": str(input.get("app_name") or "")[:128],
            "model_name": str(input.get("model_name") or "")[:128],
            "operation": str(input.get("operation") or "")[:128],
            "component": str(input.get("component") or "")[:128],
            "roles": derived_roles,
            "metadata": metadata,
            "description": description,
            "source_route": source_route,
        }

        try:
            security.emit(
                EventType.UI_ACTION,
                request=request,
                severity=severity,
                outcome=Outcome.SUCCESS if input.get("success", True) else Outcome.FAILURE,
                context=additional_data,
                resource_type="ui_component",
                resource_name=input.get("component"),
                action=input.get("operation"),
            )
            return LogFrontendAuditMutation(ok=True, error=None)
        except Exception as exc:
            return LogFrontendAuditMutation(
                ok=False, error="Impossible d'enregistrer l'audit."
            )
