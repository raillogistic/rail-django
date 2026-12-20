"""
GraphQLAuthenticationMiddleware implementation.
"""

import json
import logging
from datetime import datetime, timezone
from typing import Any, Optional

from django.conf import settings
from django.contrib.auth import get_user_model
from django.http import HttpRequest, HttpResponse
from django.utils.deprecation import MiddlewareMixin

from .utils import _get_anonymous_user
from ...utils.csrf import validate_csrf_request

logger = logging.getLogger(__name__)


class GraphQLAuthenticationMiddleware(MiddlewareMixin):
    """Middleware for GraphQL authentication with JWT support."""

    def __init__(self, get_response=None):
        super().__init__(get_response)
        self.get_response = get_response
        self.jwt_header_prefix = getattr(settings, "JWT_AUTH_HEADER_PREFIX", "Bearer")
        self.jwt_header_name = getattr(
            settings, "JWT_AUTH_HEADER_NAME", "HTTP_AUTHORIZATION"
        )
        self.allow_cookie_auth = getattr(settings, "JWT_ALLOW_COOKIE_AUTH", True)
        self.enforce_csrf = getattr(
            settings, "JWT_ENFORCE_CSRF", not getattr(settings, "DEBUG", False)
        )
        self.csrf_cookie_name = getattr(settings, "CSRF_COOKIE_NAME", "csrftoken")
        self.enable_audit_logging = getattr(
            settings, "GRAPHQL_ENABLE_AUDIT_LOGGING", True
        )
        self.debug_mode = getattr(settings, "DEBUG", False)
        self.debug_bypass = getattr(settings, "GRAPHQL_AUTH_DEBUG_BYPASS", False)

        # Pre-compute graphql endpoint prefixes for fast path matching
        self._graphql_endpoints: tuple[str, ...] = tuple(
            getattr(settings, "GRAPHQL_ENDPOINTS", ["/graphql/", "/graphql"])
        )

    def process_request(self, request: HttpRequest) -> Optional[HttpResponse]:
        if not self._is_graphql_request(request):
            return None
        if self.debug_mode and self.debug_bypass:
            self._setup_debug_user(request)
            logger.info("Authentication bypassed for GraphQL request (DEBUG=True)")
            return None

        token = self._extract_jwt_token(request)
        user, auth_method = None, "anonymous"
        if token:
            token_source = getattr(request, "_jwt_token_source", "header")
            if (
                token_source == "cookie"
                and self.enforce_csrf
                and request.method not in ("GET", "HEAD", "OPTIONS", "TRACE")
                and not self._is_csrf_token_valid(request)
            ):
                return self._csrf_failed_response()
            user = self._authenticate_jwt_token(token, request)
            if user:
                auth_method = "jwt"
                self._audit_auth_event(request, user, "success", auth_method)
            else:
                self._audit_auth_event(request, None, "invalid_token", "jwt")

        existing_user = getattr(request, "user", None)
        if user is not None:
            request.user = user
            request.auth_method = auth_method
        elif existing_user is not None and getattr(
            existing_user, "is_authenticated", False
        ):
            request.user = existing_user
            request.auth_method = getattr(request, "auth_method", None) or "session"
        else:
            request.user = _get_anonymous_user()
            request.auth_method = auth_method
        request.auth_timestamp = datetime.now(timezone.utc)
        return None

    def process_response(
        self, request: HttpRequest, response: HttpResponse
    ) -> HttpResponse:
        if self._is_graphql_request(request):
            (
                response["X-Content-Type-Options"],
                response["X-Frame-Options"],
                response["X-XSS-Protection"],
            ) = "nosniff", "DENY", "1; mode=block"
            if hasattr(request, "auth_method"):
                response["X-Auth-Method"] = request.auth_method
        if hasattr(request, "_set_auth_cookies"):
            for cookie in request._set_auth_cookies:
                response.set_cookie(**cookie)
        if hasattr(request, "_delete_auth_cookies"):
            for cookie_entry in request._delete_auth_cookies:
                if isinstance(cookie_entry, dict):
                    cookie_key = cookie_entry.get("key")
                    if cookie_key:
                        response.delete_cookie(
                            cookie_key,
                            path=cookie_entry.get("path", "/"),
                            domain=cookie_entry.get("domain"),
                            samesite=cookie_entry.get("samesite"),
                        )
                elif cookie_entry:
                    response.delete_cookie(cookie_entry)
        return response

    def _is_graphql_request(self, request: HttpRequest) -> bool:
        """Return True when the request targets a configured GraphQL endpoint."""
        request_path = getattr(request, "path", "") or ""
        return any(request_path.startswith(ep) for ep in self._graphql_endpoints)

    def _extract_jwt_token(self, request: HttpRequest) -> Optional[str]:
        cookie_name = getattr(settings, "JWT_AUTH_COOKIE", "jwt")
        auth_header = request.META.get(self.jwt_header_name, "")
        if auth_header:
            header = auth_header.strip()
            if header.lower().startswith(f"{self.jwt_header_prefix.lower()} "):
                parts = header.split(" ", 1)
                if len(parts) == 2 and parts[1]:
                    request._jwt_token_source = "header"
                    return parts[1]
        if cookie_name and self.allow_cookie_auth:
            token = request.COOKIES.get(cookie_name)
            if token:
                request._jwt_token_source = "cookie"
                return token
        return None

    def _authenticate_jwt_token(
        self, token: str, request: HttpRequest
    ) -> Optional[Any]:
        """Return the active user of a valid access token, else None."""
        from ...extensions.auth import JWTManager

        try:
            session = JWTManager.authenticate(token)
        except Exception:
            logger.exception("JWT authentication failed")
            return None
        if not session:
            return None
        user, request.jwt_payload = session
        return user

    def _audit_auth_event(
        self,
        request: HttpRequest,
        user: Optional[Any],
        event_type: str,
        auth_method: str,
    ) -> None:
        if not self.enable_audit_logging:
            return
        try:
            from ...security import security, EventType, Outcome

            if event_type == "success":
                security.auth_success(request, user.id, user.username)
            elif event_type == "invalid_token":
                security.emit(
                    EventType.AUTH_TOKEN_INVALID,
                    request=request,
                    outcome=Outcome.FAILURE,
                    error="Token JWT invalide",
                )
        except Exception as e:
            logger.warning(f"Error auditing auth event: {e}")

    def _is_csrf_token_valid(self, request: HttpRequest) -> bool:
        is_valid, reject_reason = validate_csrf_request(request)
        if not is_valid:
            logger.warning(
                "JWT cookie-auth CSRF rejection path=%s origin=%s referer=%s reason=%s",
                getattr(request, "path", ""),
                request.META.get("HTTP_ORIGIN"),
                request.META.get("HTTP_REFERER"),
                reject_reason,
            )
        return is_valid

    def _csrf_failed_response(self) -> HttpResponse:
        return HttpResponse(
            json.dumps(
                {
                    "errors": [
                        {"message": "CSRF validation failed", "code": "CSRF_FAILED"}
                    ]
                }
            ),
            content_type="application/json",
            status=403,
        )

    def _setup_debug_user(self, request: HttpRequest) -> None:
        try:
            UserModel = get_user_model()
            username_field = getattr(UserModel, "USERNAME_FIELD", "username")
            ident = "debug@example.com" if username_field == "email" else "debug_user"
            debug_user, created = UserModel.objects.get_or_create(
                **{username_field: ident},
                defaults={"is_active": True, "is_staff": True, "is_superuser": True},
            )
            if created:
                logger.info("Debug user created for development mode")
            request.user, request.auth_method, request.auth_timestamp = (
                debug_user,
                "debug",
                datetime.now(timezone.utc),
            )
        except Exception as e:
            logger.warning(f"Could not create debug user: {e}")
            request.user, request.auth_method, request.auth_timestamp = (
                _get_anonymous_user(),
                "debug_anonymous",
                datetime.now(timezone.utc),
            )
