"""
JWT Authentication decorators for Django views.

This module provides decorators to protect Django views with JWT token authentication,
similar to the authentication used in GraphQL schemas.
"""

import logging
from functools import wraps
from typing import Any, Callable, Dict, Optional

from django.http import HttpRequest, JsonResponse
from django.middleware.csrf import CsrfViewMiddleware
from django.views.decorators.csrf import csrf_exempt

from .jwt import JWTManager

logger = logging.getLogger(__name__)


def jwt_required(view_func: Callable) -> Callable:
    """
    Decorator that requires JWT authentication for a Django view.

    This decorator validates JWT tokens in the Authorization header and
    injects the authenticated user into the request object.

    Usage:
        @jwt_required
        def my_protected_view(request):
            # request.user will contain the authenticated user
            return JsonResponse({'message': 'Success'})

    Args:
        view_func: The view function to protect

    Returns:
        Wrapped view function with JWT authentication
    """
    @wraps(view_func)
    @csrf_exempt
    def wrapper(request: HttpRequest, *args, **kwargs):
        # Extract token from Authorization header
        auth_header = request.META.get('HTTP_AUTHORIZATION', '')

        if not auth_header:
            return JsonResponse({
                'error': 'Authentication required',
                'message': 'Authorization header is missing'
            }, status=401)

        # Validate header format
        if not (auth_header.startswith('Bearer ') or auth_header.startswith('Token ')):
            return JsonResponse({
                'error': 'Invalid authentication format',
                'message': 'Authorization header must start with "Bearer " or "Token "'
            }, status=401)

        # Extract token
        try:
            token = auth_header.split(' ')[1]
        except IndexError:
            return JsonResponse({
                'error': 'Invalid token format',
                'message': 'Token is missing from Authorization header'
            }, status=401)

        # Verify JWT token
        session = JWTManager.authenticate(token)
        if not session:
            return JsonResponse({
                'error': 'Invalid or expired token',
                'message': 'JWT token validation failed'
            }, status=401)
        user, payload = session

        # Inject user into request
        request.user = user
        request.jwt_payload = payload

        # Log successful authentication
        logger.info(f"JWT authentication successful for user {user.username} (ID: {user.id})")

        # Call the original view
        return view_func(request, *args, **kwargs)

    return wrapper


def jwt_optional(view_func: Callable) -> Callable:
    """
    Decorator that optionally validates JWT authentication for a Django view.

    If a valid JWT token is provided, the user will be injected into the request.
    If no token or an invalid token is provided, the view will still execute
    but request.user will be AnonymousUser.

    Usage:
        @jwt_optional
        def my_view(request):
            if request.user.is_authenticated:
                # User is authenticated via JWT
                pass
            else:
                # Anonymous user
                pass
            return JsonResponse({'message': 'Success'})

    Args:
        view_func: The view function to optionally protect

    Returns:
        Wrapped view function with optional JWT authentication
    """
    @wraps(view_func)
    @csrf_exempt
    def wrapper(request: HttpRequest, *args, **kwargs):
        # Extract token from Authorization header
        auth_header = request.META.get("HTTP_AUTHORIZATION", "")
        header_lower = auth_header.strip().lower()
        authenticated_via_header = False

        if header_lower.startswith("bearer ") or header_lower.startswith("token "):
            try:
                token = auth_header.strip().split(None, 1)[1]
                session = JWTManager.authenticate(token)
                if session:
                    request.user, request.jwt_payload = session
                    authenticated_via_header = True
                    logger.info(
                        f"Optional JWT authentication successful for user {request.user.username}"
                    )
            except (IndexError, Exception) as e:
                logger.warning(f"Optional JWT authentication failed: {e}")

        if not authenticated_via_header:
            csrf_response = CsrfViewMiddleware(lambda req: None).process_view(
                request, view_func, args, kwargs
            )
            if csrf_response is not None:
                return csrf_response

        # Call the original view (with or without authenticated user)
        return view_func(request, *args, **kwargs)

    return wrapper


def get_user_from_jwt(request: HttpRequest) -> Optional[dict[str, Any]]:
    """
    Extract user information from JWT token in request.

    This is a utility function that can be used in views to manually
    extract user information from JWT tokens without using decorators.

    Args:
        request: Django HTTP request object

    Returns:
        Dictionary with user information or None if authentication fails
    """
    auth_header = request.META.get('HTTP_AUTHORIZATION', '')

    if not auth_header or not (auth_header.startswith('Bearer ') or auth_header.startswith('Token ')):
        return None

    try:
        token = auth_header.split(' ')[1]
        session = JWTManager.authenticate(token)
        return {'user': session[0], 'payload': session[1]} if session else None

    except Exception:
        return None


def require_permissions(*permissions: str):
    """
    Decorator that requires specific permissions in addition to JWT authentication.

    This decorator first validates JWT authentication, then checks if the user
    has the required permissions.

    Usage:
        @require_permissions('blog.add_post', 'blog.change_post')
        def create_post_view(request):
            return JsonResponse({'message': 'Post created'})

    Args:
        permissions: List of permission strings to check

    Returns:
        Decorator function
    """
    def decorator(view_func: Callable) -> Callable:
        @wraps(view_func)
        @jwt_required
        def wrapper(request: HttpRequest, *args, **kwargs):
            # Check if user has required permissions
            missing_permissions = []
            for permission in permissions:
                if not request.user.has_perm(permission):
                    missing_permissions.append(permission)

            if missing_permissions:
                return JsonResponse({
                    'error': 'Insufficient permissions',
                    'message': f'Missing permissions: {", ".join(missing_permissions)}'
                }, status=403)

            return view_func(request, *args, **kwargs)

        return wrapper
    return decorator
