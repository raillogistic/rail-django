"""
Caching helpers for Form API configuration.
"""

from __future__ import annotations

import json
import time
from typing import Any, Optional

from django.conf import settings
from django.core.cache import cache

from ..config import get_form_settings
from ....utils.hashing import short_hash


def _is_cache_enabled() -> bool:
    if getattr(settings, "DEBUG", False):
        return False
    return bool(get_form_settings().enable_cache)


def get_form_version(app: str, model: str) -> str:
    """Get a version token for a model's form config."""
    key = f"form_version:{app}:{model}"
    version = cache.get(key)
    if not version:
        version = str(int(time.time() * 1000))
        cache.set(key, version, timeout=None)
    return str(version)


def _make_cache_key(
    app: str,
    model: str,
    *,
    user_id: Optional[str] = None,
    object_id: Optional[str] = None,
    mode: Optional[str] = None,
    schema_name: str = "default",
    tenant_id: Optional[str] = None,
) -> str:
    version = get_form_version(app, model)
    schema_scope = short_hash(str(schema_name or "default"), length=8)
    tenant_scope = short_hash(str(tenant_id), length=8) if tenant_id else "global"
    key = f"form:{version}:{schema_scope}:{tenant_scope}:{app}:{model}"
    if object_id:
        key = f"{key}:obj:{object_id}"
    if user_id:
        user_hash = short_hash(str(user_id), length=8)
        key = f"{key}:user:{user_hash}"
    if mode:
        key = f"{key}:mode:{mode}"
    return key


def get_cached_config(
    app: str,
    model: str,
    *,
    user_id: Optional[str] = None,
    object_id: Optional[str] = None,
    mode: Optional[str] = None,
    schema_name: str = "default",
    tenant_id: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    if not _is_cache_enabled():
        return None
    key = _make_cache_key(
        app,
        model,
        user_id=user_id,
        object_id=object_id,
        mode=mode,
        schema_name=schema_name,
        tenant_id=tenant_id,
    )
    return cache.get(key)


def set_cached_config(
    app: str,
    model: str,
    data: dict[str, Any],
    *,
    user_id: Optional[str] = None,
    object_id: Optional[str] = None,
    mode: Optional[str] = None,
    schema_name: str = "default",
    tenant_id: Optional[str] = None,
) -> None:
    if not _is_cache_enabled():
        return
    ttl_seconds = int(get_form_settings().cache_ttl_seconds)
    if ttl_seconds <= 0:
        return
    key = _make_cache_key(
        app,
        model,
        user_id=user_id,
        object_id=object_id,
        mode=mode,
        schema_name=schema_name,
        tenant_id=tenant_id,
    )
    cache.set(key, data, timeout=ttl_seconds)


def invalidate_form_cache(app: str, model: str) -> str:
    """Rotate cache version token for a model and return the new version."""
    key = f"form_version:{app}:{model}"
    now_ms = int(time.time() * 1000)
    version_int = now_ms
    current = cache.get(key)
    if current is not None:
        try:
            current_int = int(str(current))
            if version_int <= current_int:
                version_int = current_int + 1
        except (TypeError, ValueError):
            pass
    version = str(version_int)
    cache.set(key, version, timeout=None)
    return version


def compute_config_version(payload: dict[str, Any]) -> str:
    """Compute a deterministic hash for a form config payload."""
    def _strip(obj: Any) -> Any:
        if isinstance(obj, dict):
            return {
                k: _strip(v)
                for k, v in obj.items()
                if k not in {"generatedAt", "generated_at", "configVersion", "config_version"}
            }
        if isinstance(obj, list):
            return [_strip(v) for v in obj]
        return obj

    safe_payload = _strip(payload)
    serialized = json.dumps(safe_payload, sort_keys=True, default=str)
    return short_hash(serialized, length=64)
