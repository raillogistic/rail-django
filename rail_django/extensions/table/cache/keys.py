"""Cache key utilities."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from .store import get_table_cache_version


def _digest(payload: dict[str, Any]) -> str:
    blob = json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()[:24]


def _normalize_scope(value: Any, default: str) -> str:
    cleaned = str(value or "").strip()
    return hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:8] if cleaned else default


def table_bootstrap_key(
    app: str,
    model: str,
    *,
    user_scope: str,
    persistence_scope: str | None = None,
    tenant_id: str | None = None,
) -> str:
    version = get_table_cache_version(f"{app}:{model}")
    tenant_scope = _normalize_scope(tenant_id, "global")
    suffix = _digest({"persistence_scope": persistence_scope or ""})
    return f"table:bootstrap:{app}:{model}:v{version}:{tenant_scope}:{user_scope}:{suffix}"


def table_rows_key(
    app: str,
    model: str,
    *,
    user_scope: str,
    payload: dict[str, Any],
    tenant_id: str | None = None,
) -> str:
    version = get_table_cache_version(f"{app}:{model}")
    tenant_scope = _normalize_scope(tenant_id, "global")
    signature = _digest(payload)
    return f"table:rows:{app}:{model}:v{version}:{tenant_scope}:{user_scope}:{signature}"
