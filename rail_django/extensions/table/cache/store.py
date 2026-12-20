"""Django-cache-backed store with bounded prefix tracking and versioning."""

from __future__ import annotations

from collections import OrderedDict
from threading import Lock
import time

from django.core.cache import cache

_MAX_TRACKED_KEYS = 2048
_KEY_PREFIX = "rail:table:"
_VERSION_PREFIX = "rail:table_ver:"
_tracked_keys: OrderedDict[str, str] = OrderedDict()
_lock = Lock()


def _extract_model_scope(key_or_prefix: str) -> str | None:
    parts = str(key_or_prefix or "").split(":")
    # Format: table:rows:<app>:<model>:... or table:bootstrap:<app>:<model>:...
    if len(parts) >= 4 and parts[0] == "table":
        return f"{parts[2]}:{parts[3]}"
    return None


def get_table_cache_version(scope_key: str) -> str:
    """Return current cache epoch token for a table model scope."""
    ver_key = f"{_VERSION_PREFIX}{scope_key}"
    version = cache.get(ver_key)
    if version is None:
        version = "1"
        cache.set(ver_key, version, timeout=None)
    return str(version)


def bump_table_cache_version(scope_key: str) -> str:
    """Rotate cache epoch token monotonically for a table model scope."""
    ver_key = f"{_VERSION_PREFIX}{scope_key}"
    now_ms = int(time.time() * 1000)
    current = cache.get(ver_key)
    if current is not None:
        try:
            current_int = int(str(current))
            if now_ms <= current_int:
                now_ms = current_int + 1
        except (TypeError, ValueError):
            pass
    new_version = str(now_ms)
    cache.set(ver_key, new_version, timeout=None)
    return new_version


def set_cache(key: str, value: object, ttl_seconds: int = 60) -> None:
    namespaced = f"{_KEY_PREFIX}{key}"
    cache.set(namespaced, value, timeout=max(1, int(ttl_seconds)))
    with _lock:
        _tracked_keys[key] = namespaced
        _tracked_keys.move_to_end(key)
        while len(_tracked_keys) > _MAX_TRACKED_KEYS:
            _tracked_keys.popitem(last=False)


def get_cache(key: str):
    return cache.get(f"{_KEY_PREFIX}{key}")


def clear_cache_prefix(prefix: str) -> None:
    scope = _extract_model_scope(prefix)
    if scope:
        bump_table_cache_version(scope)
    with _lock:
        matching = [k for k in _tracked_keys if k.startswith(prefix)]
        namespaced = [_tracked_keys.pop(k) for k in matching]
    if namespaced:
        cache.delete_many(namespaced)
