"""
GraphQL mutations for authentication.

This module provides GraphQL mutations for user authentication operations
including login, registration, token refresh, and logout.
"""

import logging
import re

import graphene
from django.conf import settings
from django.contrib.auth import authenticate, get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import FieldError, ValidationError
from django.utils import timezone

from .cookies import set_auth_cookies, delete_auth_cookies
from .jwt import JWTManager, get_refresh_token_store
from .queries import (
    AuthPayload,
)
from .utils import _get_effective_permissions
from ...security import security, EventType, Outcome
from ...utils.sanitization import sanitize_log_value
from ..mfa.manager import mfa_manager
from ..mfa.models import MFADevice

logger = logging.getLogger(__name__)

_SENSITIVE_AUTH_LOG_PATTERNS = (
    re.compile(r"(?i)(password\s*[=:]\s*)([^\s,;]+)"),
    re.compile(r"(?i)(token\s*[=:]\s*)([^\s,;]+)"),
    re.compile(r"(?i)(authorization\s*[=:]\s*)([^\s,;]+)"),
    re.compile(r"(?i)(secret\s*[=:]\s*)([^\s,;]+)"),
)


def _redact_auth_log_value(value: object) -> str:
    """Redact obvious credential material from auth-related log messages."""
    text = str(sanitize_log_value(value))
    for pattern in _SENSITIVE_AUTH_LOG_PATTERNS:
        text = pattern.sub(r"\1[REDACTED]", text)
    return text


def authenticate_login(identifier: str, password: str):
    """Authenticate by username, or by e-mail when the identifier is an address.

    The e-mail is matched case-insensitively and only when exactly one account
    uses it, so a shared address can never pick an arbitrary user.
    """
    user = authenticate(username=identifier, password=password)
    if user is not None or "@" not in (identifier or ""):
        return user
    user_model = get_user_model()
    try:
        matches = list(
            user_model._default_manager.filter(email__iexact=identifier.strip())[:2]
        )
    except FieldError:  # custom user model without an e-mail field
        return None
    if len(matches) != 1:
        return None
    return authenticate(
        username=getattr(matches[0], user_model.USERNAME_FIELD), password=password
    )


class LoginMutation(graphene.Mutation):
    """
    Mutation for user login.

    This mutation authenticates a user with username and password,
    generates JWT tokens, and sets authentication cookies.
    """

    class Arguments:
        username = graphene.String(
            required=True, description="Nom d'utilisateur ou adresse e-mail"
        )
        password = graphene.String(required=True, description="Mot de passe")
        device_id = graphene.String(description="ID unique du dispositif")
        device_name = graphene.String(description="Nom du dispositif")

    Output = AuthPayload

    def mutate(
        self,
        info,
        username: str,
        password: str,
        device_id: str = None,
        device_name: str = None,
    ):
        """
        Authenticate a user and return a JWT token.
        """
        request = info.context
        try:
            # Authenticate the user
            user = authenticate_login(username, password)

            if not user:
                # Log failed login attempt
                security.auth_failure(
                    request=request,
                    username=username,
                    reason=f"Invalid credentials for username: {username}",
                )
                return AuthPayload(
                    ok=False, errors=["Identifiant ou mot de passe incorrect"]
                )

            if not user.is_active:
                # Log failed login attempt for inactive user
                security.auth_failure(
                    request=request,
                    username=username,
                    reason="Account is disabled",
                )
                return AuthPayload(ok=False, errors=["Compte utilisateur desactive"])

            # Check MFA requirements
            if mfa_manager.is_mfa_required(user):
                # Check if setup is required (user has no active devices)
                has_devices = user.mfa_devices.filter(is_active=True).exists()
                mfa_setup_required = not has_devices

                # Generate ephemeral token for MFA verification
                ephemeral_token = JWTManager.generate_ephemeral_token(user)
                return AuthPayload(
                    ok=True,
                    mfa_required=True,
                    mfa_setup_required=mfa_setup_required,
                    ephemeral_token=ephemeral_token,
                    errors=[],
                )

            # Generate JWT token
            token_data = JWTManager.generate_token(user)
            permissions = token_data.get("permissions", [])

            # Update last login
            user.last_login = timezone.now()
            user.save(update_fields=["last_login"])

            # Log successful login
            security.auth_success(
                request=request, user_id=user.id, username=user.username
            )

            logger.info(f"Connexion reussie pour l'utilisateur: {username}")

            # Set HttpOnly cookies
            set_auth_cookies(
                info.context,
                access_token=token_data["token"],
                refresh_token=token_data["refresh_token"],
            )

            return AuthPayload(
                ok=True,
                user=user,
                token=token_data["token"],
                refresh_token=token_data["refresh_token"],
                expires_at=token_data["expires_at"],
                permissions=permissions,
                errors=[],
            )

        except Exception as e:
            safe_error = _redact_auth_log_value(e)
            logger.error(f"Erreur lors de la connexion: {safe_error}")
            # Log error
            security.auth_failure(
                request=request, username=username, reason=safe_error
            )
            return AuthPayload(ok=False, errors=["Erreur interne lors de la connexion"])


class VerifyMFALoginMutation(graphene.Mutation):
    """
    Mutation to verify MFA code during login.

    This mutation completes the login process by verifying the TOTP code
    provided by the user after initial authentication.
    """

    class Arguments:
        code = graphene.String(required=True, description="Code MFA (TOTP)")
        ephemeral_token = graphene.String(
            required=True, description="Token ephemere recu lors du login"
        )

    Output = AuthPayload

    def mutate(self, info, code: str, ephemeral_token: str):
        request = info.context
        try:
            # Verify ephemeral token
            payload = JWTManager.verify_ephemeral_token(ephemeral_token)
            if not payload:
                return AuthPayload(ok=False, errors=["Session MFA invalide ou expiree"])

            user = JWTManager._load_user(payload)
            if not user:
                return AuthPayload(
                    ok=False, errors=["Session MFA invalide ou expiree"]
                )

            # Verify MFA code
            if not mfa_manager.verify_mfa_token(user, code):
                JWTManager.record_ephemeral_failure(payload)
                security.auth_failure(
                    request=request,
                    username=user.username,
                    reason="Invalid MFA code",
                )
                return AuthPayload(ok=False, errors=["Code de validation invalide"])

            # Ephemeral tokens are strictly single-use
            if not JWTManager.consume_ephemeral_token(payload):
                return AuthPayload(ok=False, errors=["Session MFA invalide ou expiree"])

            # Generate full access tokens
            token_data = JWTManager.generate_token(user)
            permissions = token_data.get("permissions", [])

            # Update last login
            user.last_login = timezone.now()
            user.save(update_fields=["last_login"])

            # Log successful login
            security.auth_success(
                request=request, user_id=user.id, username=user.username
            )

            logger.info(f"Authentification MFA reussie pour: {user.username}")

            # Set HttpOnly cookies
            set_auth_cookies(
                info.context,
                access_token=token_data["token"],
                refresh_token=token_data["refresh_token"],
            )

            return AuthPayload(
                ok=True,
                user=user,
                token=token_data["token"],
                refresh_token=token_data["refresh_token"],
                expires_at=token_data["expires_at"],
                permissions=permissions,
                errors=[],
            )

        except Exception as e:
            logger.error(
                f"Erreur lors de la validation MFA: {_redact_auth_log_value(e)}"
            )
            return AuthPayload(
                ok=False, errors=["Erreur interne lors de la validation MFA"]
            )



class RegisterMutation(graphene.Mutation):
    """
    Mutation for user registration.

    This mutation creates a new user account with the provided
    credentials and profile information.

    Example:
        mutation {
            register(
                username: "newuser",
                email: "user@example.com",
                password: "SecurePass123!"
            ) {
                ok
                token
                user {
                    id
                    username
                }
                errors
            }
        }
    """

    class Arguments:
        username = graphene.String(required=True, description="Nom d'utilisateur")
        email = graphene.String(required=True, description="Adresse email")
        password = graphene.String(required=True, description="Mot de passe")
        first_name = graphene.String(description="Prenom")
        last_name = graphene.String(description="Nom de famille")

    Output = AuthPayload

    def mutate(
        self,
        info,
        username: str,
        email: str,
        password: str,
        first_name: str = "",
        last_name: str = "",
    ):
        """
        Create a new user and return a JWT token.

        Args:
            info: GraphQL resolve info.
            username: The desired username.
            email: The user's email address.
            password: The desired password.
            first_name: Optional first name.
            last_name: Optional last name.

        Returns:
            AuthPayload with token and user information.
        """
        from datetime import datetime, timezone as tz

        request = info.context
        try:
            # Get the User model dynamically
            User = get_user_model()

            # Data validation
            errors = []

            # Check username uniqueness
            if User.objects.filter(username=username).exists():
                errors.append("Ce nom d'utilisateur est deja utilise")

            # Check email uniqueness
            if User.objects.filter(email=email).exists():
                errors.append("Cette adresse email est deja utilisee")

            # Validate password
            try:
                validate_password(password)
            except ValidationError as e:
                errors.extend(e.messages)

            if errors:
                return AuthPayload(ok=False, errors=errors)

            # Create user
            user = User.objects.create_user(
                username=username,
                email=email,
                password=password,
                first_name=first_name,
                last_name=last_name,
            )

            # Generate JWT token
            token_data = JWTManager.generate_token(user)
            permissions = token_data.get("permissions", [])

            # Log successful registration
            security.emit(
                EventType.DATA_CREATE,
                request=request,
                outcome=Outcome.SUCCESS,
                action="User registered",
                resource_type="model",
                resource_name="User",
                resource_id=str(user.id),
                context={"username": user.username}
            )
            # Also log login since we return a token
            security.auth_success(request=request, user_id=user.id, username=user.username)

            logger.info(f"Inscription reussie pour l'utilisateur: {username}")

            # Set HttpOnly cookies
            set_auth_cookies(
                info.context,
                access_token=token_data["token"],
                refresh_token=token_data["refresh_token"],
            )

            return AuthPayload(
                ok=True,
                user=user,
                token=token_data["token"],
                refresh_token=token_data["refresh_token"],
                expires_at=token_data["expires_at"],
                permissions=permissions,
                errors=[],
            )

        except Exception as e:
            logger.error(f"Erreur lors de l'inscription: {_redact_auth_log_value(e)}")
            return AuthPayload(
                ok=False, errors=["Erreur interne lors de l'inscription"]
            )


class RefreshTokenMutation(graphene.Mutation):
    """
    Mutation for refreshing authentication tokens.

    This mutation uses a refresh token to obtain a new access token,
    optionally rotating the refresh token as well.

    Example:
        mutation {
            refreshToken(refreshToken: "...") {
                ok
                token
                refreshToken
                errors
            }
        }
    """

    class Arguments:
        refresh_token = graphene.String(
            required=False,
            description="Token de rafraichissement (optionnel si cookie present)",
        )

    Output = AuthPayload

    def mutate(self, info, refresh_token: str = None):
        """
        Refresh an access token.

        Args:
            info: GraphQL resolve info.
            refresh_token: The refresh token (optional if cookie is present).

        Returns:
            AuthPayload with new token.
        """
        from datetime import datetime, timezone as tz

        request = info.context
        try:
            # Try to get refresh token from cookie if not provided
            if not refresh_token:
                cookie_name = getattr(settings, "JWT_REFRESH_COOKIE", "refresh_token")
                refresh_token = info.context.COOKIES.get(cookie_name)

            if not refresh_token:
                # Log invalid token refresh attempt
                security.emit(
                    EventType.AUTH_TOKEN_INVALID,
                    request=request,
                    outcome=Outcome.FAILURE,
                    error="Missing refresh token"
                )
                return AuthPayload(
                    ok=False, errors=["Token de rafraichissement manquant"]
                )

            token_data = JWTManager.refresh_token(refresh_token)

            if not token_data:
                # Log invalid token refresh attempt
                security.emit(
                    EventType.AUTH_TOKEN_INVALID,
                    request=request,
                    outcome=Outcome.FAILURE,
                    error="Invalid or expired refresh token"
                )
                return AuthPayload(
                    ok=False, errors=["Token de rafraichissement invalide ou expire"]
                )

            # Get user to return in response
            payload = JWTManager.verify_token(
                token_data["token"], expected_type="access"
            )
            User = get_user_model()
            user = User.objects.get(id=payload["user_id"])
            permissions = token_data.get(
                "permissions", []
            ) or _get_effective_permissions(user)

            # Log successful token refresh
            security.emit(
                EventType.AUTH_TOKEN_REFRESHED,
                request=request,
                outcome=Outcome.SUCCESS,
                context={"user_id": user.id, "username": user.username}
            )

            # Set new HttpOnly cookies
            set_auth_cookies(
                info.context,
                access_token=token_data["token"],
                refresh_token=token_data["refresh_token"],
            )

            return AuthPayload(
                ok=True,
                user=user,
                token=token_data["token"],
                refresh_token=token_data["refresh_token"],
                expires_at=token_data["expires_at"],
                permissions=permissions,
                errors=[],
            )

        except Exception as e:
            logger.error(
                f"Erreur lors du rafraichissement du token: {_redact_auth_log_value(e)}"
            )
            return AuthPayload(
                ok=False, errors=["Erreur interne lors du rafraichissement du token"]
            )


class LogoutMutation(graphene.Mutation):
    """
    Mutation for user logout.

    This mutation clears authentication cookies and invalidates
    the current session.

    Example:
        mutation {
            logout {
                ok
                errors
            }
        }
    """

    class Arguments:
        pass  # No arguments needed, token is in context

    ok = graphene.Boolean(required=True)
    errors = graphene.List(graphene.String, required=True)

    def mutate(self, info):
        """
        Log out the user.

        Revokes the session's access and refresh tokens and clears the cookies.

        Args:
            info: GraphQL resolve info.

        Returns:
            LogoutMutation with success status.
        """
        try:
            request = info.context
            user = getattr(request, "user", None)

            # Log the logout event
            if user and getattr(user, "is_authenticated", False):
                security.emit(
                    EventType.AUTH_LOGOUT,
                    request=request,
                    outcome=Outcome.SUCCESS,
                    action=f"User {user.username} logged out"
                )

            # End the session on the server: deleting cookies does not stop a copy.
            cookie_name = getattr(settings, "JWT_REFRESH_COOKIE", "refresh_token")
            refresh_token = request.COOKIES.get(cookie_name)
            if refresh_token:
                JWTManager.revoke_token(refresh_token)
            session_id = (getattr(request, "jwt_payload", None) or {}).get("sid")
            if session_id:
                JWTManager.revoke_session(session_id)
            delete_auth_cookies(info.context)

            return LogoutMutation(ok=True, errors=[])

        except Exception as e:
            logger.error(f"Erreur lors de la deconnexion: {_redact_auth_log_value(e)}")
            return LogoutMutation(
                ok=False, errors=["Erreur interne lors de la deconnexion"]
            )


class RevokeSessionMutation(graphene.Mutation):
    """
    Mutation to revoke a specific session (refresh token family).
    """

    class Arguments:
        session_id = graphene.String(
            required=True, description="ID de la session (family_id du refresh token)"
        )

    ok = graphene.Boolean(required=True)
    errors = graphene.List(graphene.String, required=True)

    def mutate(self, info, session_id: str):
        user = info.context.user
        if not user or not user.is_authenticated:
            return RevokeSessionMutation(
                ok=False, errors=["Authentification requise"]
            )

        try:
            owner_id = get_refresh_token_store().get_family_owner(session_id)
            if owner_id is None or (
                str(owner_id) != str(user.pk)
                and not getattr(user, "is_superuser", False)
            ):
                return RevokeSessionMutation(
                    ok=False, errors=["Session introuvable ou non autorisee"]
                )
            JWTManager.revoke_session(session_id)

            return RevokeSessionMutation(ok=True, errors=[])
        except Exception as e:
            logger.error(
                f"Erreur lors de la revocation de session: {_redact_auth_log_value(e)}"
            )
            return RevokeSessionMutation(
                ok=False, errors=["Erreur interne lors de la revocation"]
            )


class RevokeAllSessionsMutation(graphene.Mutation):
    """
    Mutation to revoke all sessions for the current user.
    """

    class Arguments:
        pass

    ok = graphene.Boolean(required=True)
    errors = graphene.List(graphene.String, required=True)

    def mutate(self, info):
        user = info.context.user
        if not user or not user.is_authenticated:
            return RevokeAllSessionsMutation(
                ok=False, errors=["Authentification requise"]
            )

        try:
            JWTManager.revoke_all(user)
            delete_auth_cookies(info.context)
            return RevokeAllSessionsMutation(ok=True, errors=[])

        except Exception as e:
            logger.error(
                f"Erreur lors de la revocation des sessions: {_redact_auth_log_value(e)}"
            )
            return RevokeAllSessionsMutation(
                ok=False, errors=["Erreur interne"]
            )


class AuthMutations(graphene.ObjectType):
    """
    Collection of authentication mutations.

    This ObjectType groups all authentication-related mutations
    for easy inclusion in GraphQL schemas.

    Example:
        class Mutation(AuthMutations, graphene.ObjectType):
            pass

        schema = graphene.Schema(mutation=Mutation)
    """

    login = LoginMutation.Field(description="Connexion utilisateur")
    verify_mfa_login = VerifyMFALoginMutation.Field(
        description="Verification MFA lors du login"
    )
    # register = RegisterMutation.Field(description="Inscription utilisateur")
    refresh_token = RefreshTokenMutation.Field(description="Rafraichissement du token")
    revoke_session = RevokeSessionMutation.Field(description="Revocation d'une session")
    revoke_all_sessions = RevokeAllSessionsMutation.Field(
        description="Revocation de toutes les sessions"
    )
    logout = LogoutMutation.Field(description="Deconnexion utilisateur")
