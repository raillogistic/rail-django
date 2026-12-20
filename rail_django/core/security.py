"""
Security utilities for Rail Django GraphQL.

This module implements security-related settings from LIBRARY_DEFAULTS
including authentication, authorization, rate limiting, and input validation.
"""

import logging
from functools import wraps
from typing import Any, Optional, Union

from django.conf import settings
from django.contrib.auth.models import AnonymousUser

from .services import get_rate_limiter as get_unified_rate_limiter
from ..security.validation import InputValidator as UnifiedInputValidator
from ..config_proxy import get_setting
from ..security.rbac import role_manager
from ..utils.network import get_client_ip, get_trusted_proxies
from .runtime_settings import RuntimeSettings

logger = logging.getLogger(__name__)


SecuritySettings = RuntimeSettings

DEFAULT_INTROSPECTION_ROLES = ["admin", "developer"]


def _get_trusted_proxy_addresses() -> list[str]:
    return get_trusted_proxies()


def _extract_client_ip_from_request(request: Any) -> str:
    return (
        get_client_ip(
            request,
            trusted_proxies=_get_trusted_proxy_addresses(),
            default="unknown",
        )
        or "unknown"
    )


class AuthenticationManager:
    """Handle GraphQL authentication."""

    def __init__(self, schema_name: Optional[str] = None):
        self.schema_name = schema_name
        self.settings = RuntimeSettings.from_schema(schema_name)

    def authenticate_user(self, request: Any) -> Union[Any, AnonymousUser]:
        """
        Authenticate user from request.

        Args:
            request: Django request object

        Returns:
            Authenticated user or AnonymousUser
        """
        if not self.settings.enable_authentication:
            return AnonymousUser()

        # Check session authentication
        if hasattr(request, 'user') and request.user.is_authenticated:
            return request.user

        # Check token authentication
        auth_header = request.META.get('HTTP_AUTHORIZATION', '').strip()
        if auth_header.lower().startswith('bearer '):
            token = auth_header.split(None, 1)[1]
            user = self._authenticate_token(token)
            if user:
                return user

        return AnonymousUser()

    def _authenticate_token(self, token: str) -> Optional[Any]:
        """Authenticate user by JWT access token."""
        try:
            from ..extensions.auth.jwt import JWTManager

            session = JWTManager.authenticate(token)
            return session[0] if session else None
        except Exception as e:
            logger.warning(f"Token authentication failed: {e}")
            return None

    def require_authentication(self, func):
        """Decorator to require authentication for GraphQL resolvers."""
        @wraps(func)
        def wrapper(root, info, **kwargs):
            user = self.authenticate_user(info.context)
            if isinstance(user, AnonymousUser):
                raise PermissionError("Authentication required")

            # Add user to context
            info.context.user = user
            return func(root, info, **kwargs)

        return wrapper


class AuthorizationManager:
    """Handle GraphQL authorization."""

    def __init__(self, schema_name: Optional[str] = None):
        self.schema_name = schema_name
        self.settings = RuntimeSettings.from_schema(schema_name)

    def check_field_permission(
        self, user: Any, model_name: str, field_name: str, action: str = "read"
    ) -> bool:
        """
        Check if user has permission to access a specific field.

        Args:
            user: User instance
            model_name: Name of the model
            field_name: Name of the field
            action: Action type (read, write, delete)

        Returns:
            True if user has permission, False otherwise
        """
        if not self.settings.enable_field_permissions:
            return True

        if isinstance(user, AnonymousUser) or not getattr(user, "is_authenticated", False):
            return False

        action_map = {"read": "view", "write": "change", "update": "change", "create": "add", "delete": "delete"}
        perm_action = action_map.get(str(action or "read").lower(), str(action).lower())
        raw_model = str(model_name or "")
        if "." in raw_model:
            app_label, model_slug = raw_model.lower().split(".", 1)
            permission_name = f"{app_label}.{perm_action}_{model_slug}"
            return bool(user.has_perm(permission_name))
        from ..security.field_permissions import FieldContext, FieldAccessLevel, field_permission_manager

        access = field_permission_manager.get_field_access_level(
            FieldContext(
                user=user,
                field_name=field_name,
                operation_type=action,
                model_class=None,
            )
        )
        if action in ("write", "update", "create", "delete"):
            return access in (FieldAccessLevel.WRITE, FieldAccessLevel.ADMIN)
        return access != FieldAccessLevel.NONE

    def check_object_permission(
        self, user: Any, obj: Any, action: str = "read"
    ) -> bool:
        """
        Check if user has permission to access a specific object.

        Args:
            user: User instance
            obj: Model instance
            action: Action type (read, write, delete)

        Returns:
            True if user has permission, False otherwise
        """
        if not self.settings.enable_object_permissions:
            return True

        if isinstance(user, AnonymousUser):
            return False

        # Check Django object-level permissions
        model_name = obj._meta.model_name
        permission_name = f"{obj._meta.app_label}.{action}_{model_name}"

        # Django's own backend answers False for any object; only backends such as
        # django-guardian grant rights on one record.
        return user.has_perm(permission_name) or user.has_perm(permission_name, obj)

    def require_permission(self, permission: str):
        """Decorator to require specific permission for GraphQL resolvers."""
        def decorator(func):
            @wraps(func)
            def wrapper(root, info, **kwargs):
                user = getattr(info.context, 'user', AnonymousUser())
                if isinstance(user, AnonymousUser) or not user.has_perm(permission):
                    raise PermissionError(f"Permission required: {permission}")

                return func(root, info, **kwargs)

            return wrapper
        return decorator


class RateLimiter:
    """Compatibility wrapper around the unified rate limiting engine."""

    def __init__(self, schema_name: Optional[str] = None):
        self.schema_name = schema_name
        self._limiter = get_unified_rate_limiter(schema_name)

    def check_rate_limit(self, identifier: str, window: str = "minute") -> bool:
        """
        Legacy compatibility: identifier can be user or ip. Window is ignored and
        delegated to the unified configuration (multiple rules can apply).
        """
        user = None
        ip = None
        if identifier.startswith("user:"):
            user_id = identifier.split(":", 1)[1]
            user = type("_UserStub", (), {"id": user_id, "is_authenticated": True})()
        elif identifier.startswith("ip:"):
            ip = identifier.split(":", 1)[1]
        else:
            ip = identifier

        result = self._limiter.check("graphql", user=user, ip=ip)
        return result.allowed

    def get_client_identifier(self, request: Any) -> str:
        if hasattr(request, "user") and request.user.is_authenticated:
            return f"user:{request.user.id}"
        ip = _extract_client_ip_from_request(request)
        return f"ip:{ip}"

    def rate_limit(self, func):
        """Decorator to apply unified rate limiting to GraphQL resolvers."""
        @wraps(func)
        def wrapper(root, info, **kwargs):
            result = self._limiter.check("graphql", request=info.context)
            if not result.allowed:
                raise PermissionError("Rate limit exceeded")
            return func(root, info, **kwargs)

        return wrapper


class InputValidator:
    """Compatibility wrapper for unified input validation."""

    def __init__(self, schema_name: Optional[str] = None):
        self.schema_name = schema_name
        self._validator = UnifiedInputValidator(schema_name)

    def validate_input(self, input_data: dict[str, Any]) -> list[str]:
        report = self._validator.validate_payload(input_data)
        return report.error_messages()

    def validate_payload(self, input_data: Any) -> Any:
        return self._validator.validate_payload(input_data)

    def validate_and_sanitize(self, model_name: Optional[str], input_data: dict[str, Any]) -> dict[str, Any]:
        return self._validator.validate_input(model_name, input_data)


def get_introspection_roles(schema_name: Optional[str] = None) -> list[str]:
    roles = get_setting("security_settings.introspection_roles", None, schema_name)
    if isinstance(roles, str):
        roles = [r.strip() for r in roles.split(",") if r.strip()]
    if isinstance(roles, (list, tuple, set)):
        return [str(role) for role in roles if role]
    return list(DEFAULT_INTROSPECTION_ROLES)


def is_introspection_allowed(
    user: Any,
    schema_name: Optional[str],
    *,
    enable_introspection: bool,
) -> bool:
    if enable_introspection:
        return True
    if not user or not getattr(user, "is_authenticated", False):
        return False

    if getattr(user, "is_superuser", False):
        return True

    allowed_roles = {
        str(role).strip().lower()
        for role in get_introspection_roles(schema_name)
        if str(role).strip()
    }
    if not allowed_roles:
        return False
    if "authenticated" in allowed_roles:
        return True

    user_roles: set[str] = set()
    if getattr(user, "is_staff", False):
        user_roles.update({"admin", "staff"})
    try:
        user_roles.update(
            str(role).strip().lower()
            for role in role_manager.get_user_roles(user)
            if str(role).strip()
        )
    except Exception:
        try:
            user_roles.update(
                str(group_name).strip().lower()
                for group_name in user.groups.values_list("name", flat=True)
                if str(group_name).strip()
            )
        except Exception:
            pass

    return bool(user_roles.intersection(allowed_roles))


# Global instances
auth_manager = AuthenticationManager()
authz_manager = AuthorizationManager()
rate_limiter = RateLimiter()
_input_validator_cache: dict[str, InputValidator] = {}
input_validator = InputValidator()
_input_validator_cache[""] = input_validator


def get_auth_manager(schema_name: Optional[str] = None) -> AuthenticationManager:
    """Get authentication manager instance for schema."""
    return AuthenticationManager(schema_name)


def get_authz_manager(schema_name: Optional[str] = None) -> AuthorizationManager:
    """Get authorization manager instance for schema."""
    return AuthorizationManager(schema_name)


def get_rate_limiter(schema_name: Optional[str] = None) -> RateLimiter:
    """Get rate limiter instance for schema."""
    return RateLimiter(schema_name)


def get_input_validator(schema_name: Optional[str] = None) -> InputValidator:
    """Get input validator instance for schema."""
    key = schema_name or ""
    cached = _input_validator_cache.get(key)
    if cached is None:
        cached = InputValidator(schema_name)
        _input_validator_cache[key] = cached
    return cached
