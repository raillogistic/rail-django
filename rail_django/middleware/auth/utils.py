"""
Internal utility functions for authentication middleware.
"""

from django.http import HttpRequest

from ...utils.network import get_client_ip as network_get_client_ip


def _get_anonymous_user():
    """Lazily import AnonymousUser."""
    from django.contrib.auth.models import AnonymousUser

    return AnonymousUser()


def get_client_ip(request: HttpRequest) -> str:
    """Resolve client IP with trusted-proxy awareness."""
    return network_get_client_ip(request, default="Unknown") or "Unknown"
