"""
GraphQL queries for authentication.

This module provides GraphQL types and queries for retrieving
authenticated user information.
"""

import logging
from typing import TYPE_CHECKING

import graphene
from django.contrib.auth import get_user_model
from graphene_django import DjangoObjectType
from graphene.types.generic import GenericScalar

if TYPE_CHECKING:
    from django.contrib.auth.models import AbstractUser

from ...extensions.permissions import PermissionInfo
from .utils import (
    _get_effective_permissions,
    _build_model_permission_snapshot,
    _get_user_roles_detail,
)

logger = logging.getLogger(__name__)


# Lazy cache for UserSettingsType
_user_settings_type = None
_authenticated_user_type_cache = {}


def _get_user_settings_type():
    """
    Lazily resolve UserSettingsType to avoid AppRegistryNotReady.

    This function dynamically creates a GraphQL type for user settings
    only when needed and after Django apps are fully initialized.

    Returns:
        The UserSettingsType class or None if the model is not available.
    """
    global _user_settings_type
    if _user_settings_type:
        return _user_settings_type

    try:
        from django.apps import apps

        # Check if apps are ready before calling get_model
        if not apps.ready:
            return None

        UserSettingsModel = apps.get_model("users", "UserSettings")

        class UserSettingsType(DjangoObjectType):
            class Meta:
                model = UserSettingsModel
                fields = (
                    "id",
                    "theme",
                    "mode",
                    "layout",
                    "sidebar_collapse_mode",
                    "font_size",
                    "font_family",
                    "table_configs",
                )

        _user_settings_type = UserSettingsType
        return _user_settings_type
    except (LookupError, Exception):
        return None


class DummySettingsType(graphene.ObjectType):
    """
    Fallback type when UserSettings model is not available.

    This type provides placeholder fields that match the expected
    UserSettings interface, allowing the schema to be valid even
    when the UserSettings model is not defined.
    """

    info = graphene.String(description="Placeholder for missing UserSettings model")
    id = graphene.ID(description="Identifiant des preferences utilisateur")
    theme = graphene.String(description="Theme de l'interface")
    mode = graphene.String(description="Mode d'affichage")
    layout = graphene.String(description="Disposition de l'interface")
    sidebar_collapse_mode = graphene.String(
        description="Mode de repli de la barre laterale"
    )
    font_size = graphene.String(description="Taille de police")
    font_family = graphene.String(description="Famille de police")
    table_configs = GenericScalar(description="Configurations des tableaux")


class AuthPermissionType(graphene.ObjectType):
    """Permission details for auth payloads."""

    id = graphene.ID()
    name = graphene.String()
    codename = graphene.String()


class AuthRoleType(graphene.ObjectType):
    """Role details for auth payloads."""

    id = graphene.ID()
    name = graphene.String()
    permissions = graphene.List(AuthPermissionType)


def _get_safe_settings_type():
    """
    Return real UserSettingsType or a dummy fallback.

    This prevents Graphene errors when the UserSettings model
    is not available in the application.

    Returns:
        UserSettingsType if available, otherwise DummySettingsType.
    """
    return _get_user_settings_type() or DummySettingsType


class UserSessionType(graphene.ObjectType):
    """Active session family exposed to the authenticated user."""

    id = graphene.String(required=True)
    ip_address = graphene.String()
    user_agent = graphene.String()
    last_activity = graphene.DateTime()
    created_at = graphene.DateTime()
    is_current = graphene.Boolean(required=True)
    location = graphene.String()
    device_type = graphene.String()
    browser = graphene.String()
    os = graphene.String()


def _build_auth_user_type_fields():
    """Return auth-specific fields/resolvers layered onto a user GraphQL type."""

    type_attrs = {
        "permissions": graphene.List(
            graphene.String, description="Permissions effectives de l'utilisateur"
        ),
        "roles": graphene.List(
            AuthRoleType,
            description="Roles RBAC et groupes Django de l'utilisateur",
        ),
        "model_permissions": graphene.List(
            PermissionInfo,
            description="Permissions CRUD detaillees par modele",
        ),
        "settings": graphene.Field(
            lambda: _get_safe_settings_type(),
            description="Preferences d'interface utilisateur",
        ),
        "mfa_enabled": graphene.Boolean(
            description="Indique si l'authentification multi-facteurs est active"
        ),
    }

    def resolve_permissions(self, info):
        """Resolve the user's effective permissions."""
        return _get_effective_permissions(self)

    def resolve_roles(self, info):
        """Resolve the user's RBAC roles and Django groups."""
        return _get_user_roles_detail(self)

    def resolve_model_permissions(self, info):
        """Resolve the user's model-level CRUD permissions."""
        return _build_model_permission_snapshot(self)

    def resolve_settings(self, info):
        """Resolve the user's settings preferences."""
        if not _get_user_settings_type():
            return None

        try:
            return self.settings
        except Exception:
            return None

    def resolve_mfa_enabled(self, info):
        """Resolve whether the user has at least one active MFA device."""
        try:
            manager = getattr(self, "mfa_devices", None)
            if manager is None:
                return False
            return bool(manager.filter(is_active=True).exists())
        except Exception:
            return False

    type_attrs["resolve_permissions"] = resolve_permissions
    type_attrs["resolve_roles"] = resolve_roles
    type_attrs["resolve_model_permissions"] = resolve_model_permissions
    type_attrs["resolve_settings"] = resolve_settings
    type_attrs["resolve_mfa_enabled"] = resolve_mfa_enabled
    return type_attrs


def get_authenticated_user_type(base_type=None):
    """
    Factory function to create the GraphQL type exposed by auth queries.

    This function creates a DjangoObjectType for the authenticated user
    with additional fields for permissions and settings.

    Returns:
        The AuthenticatedUserType class.

    Example:
        UserType = get_authenticated_user_type()
        # Use UserType in your GraphQL schema
    """
    cache_key = base_type or "__default__"
    cached = _authenticated_user_type_cache.get(cache_key)
    if cached is not None:
        return cached

    if base_type is not None:
        existing_fields = set(getattr(base_type._meta, "fields", {}).keys())
        base_model = getattr(base_type._meta, "model", None)
        meta_attrs = {
            "model": base_model,
        }
        exclude = getattr(base_type._meta, "exclude", None)
        if exclude:
            meta_attrs["exclude"] = tuple(exclude)
        elif existing_fields and base_model is not None:
            model_field_names = {
                f.name for f in base_model._meta.get_fields() if hasattr(f, "name")
            }
            preserved_fields = tuple(
                sorted(name for name in existing_fields if name in model_field_names)
            )
            meta_attrs["fields"] = preserved_fields or ("id",)
        else:
            meta_attrs["fields"] = "__all__"
        if getattr(base_type._meta, "interfaces", None):
            meta_attrs["interfaces"] = getattr(base_type._meta, "interfaces")
        auth_type_attrs = {}
        for name, value in _build_auth_user_type_fields().items():
            if name.startswith("resolve_"):
                field_name = name.replace("resolve_", "", 1)
                if field_name not in existing_fields:
                    auth_type_attrs[name] = value
                continue
            if name not in existing_fields:
                auth_type_attrs[name] = value
        auth_type_attrs["Meta"] = type("Meta", (), meta_attrs)

        authenticated_type = type(
            f"{base_type.__name__}Authenticated",
            (base_type,),
            auth_type_attrs,
        )
        _authenticated_user_type_cache[cache_key] = authenticated_type
        return authenticated_type

    meta_class = type(
        "Meta",
        (),
        {
            "model": get_user_model(),
            "fields": (
                "id",
                "username",
                "email",
                "first_name",
                "last_name",
                "is_staff",
                "is_superuser",
                "is_active",
                "date_joined",
                "last_login",
            ),
        },
    )

    def resolve_desc(self, info):
        """Resolve the user description (full name)."""
        return self.get_full_name()

    type_attrs = {
        "__doc__": "GraphQL type for authenticated user payloads.",
        "Meta": meta_class,
        "desc": graphene.String(description="Description de l'utilisateur"),
        "resolve_desc": resolve_desc,
        **_build_auth_user_type_fields(),
    }
    authenticated_type = type("AuthenticatedUserType", (DjangoObjectType,), type_attrs)
    _authenticated_user_type_cache[cache_key] = authenticated_type
    return authenticated_type


# Create a lazy reference that will be resolved when needed
_authenticated_user_type = None


def UserType():
    """
    Lazy UserType that resolves the model when Django apps are ready.

    This function returns a cached AuthenticatedUserType, creating it
    on first access to avoid issues with Django's app registry.

    Returns:
        The AuthenticatedUserType class.
    """
    global _authenticated_user_type
    if _authenticated_user_type is None:
        _authenticated_user_type = get_authenticated_user_type()
    return _authenticated_user_type


class AuthPayload(graphene.ObjectType):
    """
    Payload returned by authentication mutations.

    This type represents the response from login, register, and
    token refresh operations.

    Attributes:
        ok: Indicates if the operation was successful.
        user: The authenticated user (if successful).
        permissions: List of effective permissions for the user.
        token: The JWT access token.
        refresh_token: The JWT refresh token.
        expires_at: When the access token expires.
        errors: List of error messages (if unsuccessful).
    """

    ok = graphene.Boolean(required=True, description="Indique si l'operation a reussi")
    user = graphene.Field(lambda: UserType(), description="Utilisateur authentifie")
    permissions = graphene.List(
        graphene.String,
        description="Liste des permissions effectives disponibles pour l'utilisateur",
    )
    mfa_required = graphene.Boolean(
        description="Indique si l'authentification MFA est requise"
    )
    mfa_setup_required = graphene.Boolean(
        description="Indique si la configuration MFA est requise (pas d'appareil actif)"
    )
    ephemeral_token = graphene.String(
        description="Token ephemere pour la validation MFA"
    )
    token = graphene.String(description="Token JWT d'authentification")
    refresh_token = graphene.String(description="Token de rafraichissement")
    expires_at = graphene.DateTime(description="Date d'expiration du token")
    errors = graphene.List(
        graphene.String, required=True, description="Liste des erreurs"
    )


class MeQuery(graphene.ObjectType):
    """
    Query for retrieving information about the connected user.

    This query type provides a 'me' field that returns the currently
    authenticated user's information.

    Example:
        query {
            me {
                id
                username
                email
                permissions
            }
        }
    """

    me = graphene.Field(
        lambda: UserType(), description="Informations de l'utilisateur connecte"
    )
    viewer = graphene.Field(
        lambda: UserType(),
        description="Alias de `me` pour les tests d'integration",
    )
    my_sessions = graphene.List(
        UserSessionType,
        description="Sessions actives de l'utilisateur connecte",
    )

    def resolve_me(self, info):
        """
        Return information about the connected user.

        This resolver first checks for a user attached to the request
        context, then falls back to JWT authentication from the
        Authorization header.

        Returns:
            The User instance or None if not authenticated.
        """
        # Try the user injected in the request/context first
        user = getattr(info.context, "user", None)

        if user and getattr(user, "is_authenticated", False):
            return user

        # Fallback: authenticate via JWT from Authorization header
        try:
            from .utils import authenticate_request

            user_from_jwt = authenticate_request(info)
            if user_from_jwt and getattr(user_from_jwt, "is_authenticated", False):
                return user_from_jwt
        except Exception:
            # Silently ignore and return None if auth fails
            pass
        return None

    def resolve_viewer(self, info):
        """Return the authenticated user through a stable integration-test alias."""
        return self.resolve_me(info)

    def resolve_my_sessions(self, info):
        """Return active session families belonging to the authenticated user."""
        user = self.resolve_me(info)
        if not user or not getattr(user, "is_authenticated", False):
            return []

        from datetime import datetime, timezone as dt_timezone
        from .jwt import get_refresh_token_store

        jwt_payload = getattr(info.context, "jwt_payload", None) or {}
        current_family = jwt_payload.get("family") or jwt_payload.get("sid")
        store = get_refresh_token_store()
        raw_sessions = store.get_user_families(user.pk)
        results = []
        for entry in raw_sessions:
            created_ts = entry.get("created_at")
            last_ts = entry.get("last_activity")
            results.append(
                UserSessionType(
                    id=str(entry.get("id") or ""),
                    ip_address=entry.get("ip_address") or "",
                    user_agent=entry.get("user_agent") or "",
                    created_at=(
                        datetime.fromtimestamp(float(created_ts), tz=dt_timezone.utc)
                        if created_ts
                        else None
                    ),
                    last_activity=(
                        datetime.fromtimestamp(float(last_ts), tz=dt_timezone.utc)
                        if last_ts
                        else None
                    ),
                    is_current=bool(
                        current_family and str(entry.get("id")) == str(current_family)
                    ),
                    location="",
                    device_type="",
                    browser="",
                    os="",
                )
            )
        return results
