"""Helpers for webhook authentication."""

from __future__ import annotations

from collections import OrderedDict
import logging
import threading
import time
from typing import Any, Optional


from ..utils.network import SSRFError, safe_http_request, webhook_url_rules
from .config import WebhookEndpoint

try:
    import requests  # type: ignore
except Exception:  # pragma: no cover - optional dependency guard
    requests = None

logger = logging.getLogger(__name__)

_TOKEN_CACHE: OrderedDict[tuple[str, str, str], tuple[str, float]] = OrderedDict()
_TOKEN_CACHE_LOCK = threading.Lock()
_MAX_TOKEN_CACHE = 128


def _get_cached_token(cache_key: tuple[str, str, str]) -> Optional[str]:
    now = time.monotonic()
    with _TOKEN_CACHE_LOCK:
        entry = _TOKEN_CACHE.get(cache_key)
        if not entry:
            return None
        token, expires_at = entry
        if expires_at <= now:
            _TOKEN_CACHE.pop(cache_key, None)
            return None
        _TOKEN_CACHE.move_to_end(cache_key)
        return token


def _set_cached_token(cache_key: tuple[str, str, str], token: str, ttl_seconds: float) -> None:
    if ttl_seconds <= 0:
        return
    with _TOKEN_CACHE_LOCK:
        _TOKEN_CACHE[cache_key] = (token, time.monotonic() + ttl_seconds)
        _TOKEN_CACHE.move_to_end(cache_key)
        while len(_TOKEN_CACHE) > _MAX_TOKEN_CACHE:
            _TOKEN_CACHE.popitem(last=False)


def fetch_auth_token(
    endpoint: WebhookEndpoint, payload: Any, payload_json: str
) -> Optional[str]:
    """Fetch a bearer token from an auth endpoint defined on the webhook endpoint."""
    if requests is None:
        logger.warning("requests is unavailable; cannot fetch webhook auth token")
        return None
    if not endpoint.auth_url:
        return None

    token_field = endpoint.auth_token_field or "access_token"
    cache_key = (str(endpoint.name or ""), str(endpoint.auth_url), str(token_field))
    cached = _get_cached_token(cache_key)
    if cached:
        return cached

    try:
        response = safe_http_request(
            "POST",
            endpoint.auth_url,
            json=endpoint.auth_payload or {},
            headers=endpoint.auth_headers or {},
            max_redirects=0,
            **webhook_url_rules(endpoint.auth_url),
            timeout=endpoint.auth_timeout_seconds or endpoint.timeout_seconds,
        )
    except SSRFError as exc:
        logger.warning("Blocked webhook auth URL for '%s': %s", endpoint.name, exc)
        return None
    except Exception as exc:
        logger.warning("Webhook auth request failed for '%s': %s", endpoint.name, exc)
        return None

    if not response.ok:
        logger.warning(
            "Webhook auth request failed for '%s' (status %s)",
            endpoint.name,
            response.status_code,
        )
        return None

    try:
        data = response.json()
    except ValueError:
        logger.warning("Webhook auth response is not JSON for '%s'", endpoint.name)
        return None

    token = data.get(token_field)
    if not token:
        logger.warning("Webhook auth token missing '%s' for '%s'", token_field, endpoint.name)
        return None

    token_str = str(token)
    raw_expires = data.get("expires_in", 300)
    try:
        ttl = max(0.0, float(raw_expires) - 60.0) if "expires_in" in data else 300.0
    except (TypeError, ValueError):
        ttl = 300.0
    _set_cached_token(cache_key, token_str, ttl)
    return token_str
