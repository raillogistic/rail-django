"""
Persisted query support (APQ-style) with optional allowlist enforcement.

This module is opt-in and only active when enabled in persisted_query_settings.
"""

from __future__ import annotations

from collections import OrderedDict
import json
import logging
import os
import threading
import time
from dataclasses import dataclass
from hashlib import sha256
from typing import Any, Dict, Optional, Set, Tuple

from django.core.cache import caches

from ..config_proxy import get_setting

logger = logging.getLogger(__name__)


PERSISTED_QUERY_NOT_FOUND = "PERSISTED_QUERY_NOT_FOUND"
PERSISTED_QUERY_NOT_ALLOWED = "PERSISTED_QUERY_NOT_ALLOWED"
PERSISTED_QUERY_HASH_MISMATCH = "PERSISTED_QUERY_HASH_MISMATCH"
PERSISTED_QUERY_DISABLED = "PERSISTED_QUERY_DISABLED"


@dataclass(frozen=True)
class PersistedQuerySettings:
    enabled: bool
    cache_alias: str
    ttl: int
    allow_unregistered: bool
    enforce_allowlist: bool
    allowlist: dict[str, str]
    allowlist_hashes: set[str]
    hash_algorithm: str
    max_query_length: int


@dataclass(frozen=True)
class PersistedQueryResolution:
    query: Optional[str]
    error_code: Optional[str] = None
    error_message: Optional[str] = None

    def has_error(self) -> bool:
        return bool(self.error_code)


class PersistedQueryStore:
    """Cache-backed store for persisted queries."""

    def __init__(self, cache_alias: str, default_ttl: int, max_entries: int = 5000):
        self.cache_alias = cache_alias
        self.default_ttl = default_ttl
        self.max_entries = max(1, int(max_entries))
        self._cache = self._resolve_cache()
        self._fallback_store: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._lock = threading.RLock()

    def _resolve_cache(self):
        try:
            return caches[self.cache_alias]
        except Exception:
            return None

    def get(self, key: str) -> Optional[str]:
        if self._cache is not None:
            return self._cache.get(key)
        with self._lock:
            entry = self._fallback_store.get(key)
            if not entry:
                return None
            expires_at = entry.get("expires_at")
            if expires_at is not None and expires_at <= time.time():
                self._fallback_store.pop(key, None)
                return None
            self._fallback_store.move_to_end(key)
            return entry.get("value")

    def set(self, key: str, value: str, ttl: Optional[int] = None) -> None:
        resolved_ttl = self.default_ttl if ttl is None else ttl
        if self._cache is not None:
            self._cache.set(key, value, timeout=resolved_ttl)
            return
        now = time.time()
        expires_at = None
        if resolved_ttl and resolved_ttl > 0:
            expires_at = now + resolved_ttl
        with self._lock:
            if key in self._fallback_store:
                self._fallback_store.pop(key, None)
            elif len(self._fallback_store) >= self.max_entries:
                expired_keys = [
                    k
                    for k, item in self._fallback_store.items()
                    if item.get("expires_at") is not None and item["expires_at"] <= now
                ]
                for expired_key in expired_keys:
                    self._fallback_store.pop(expired_key, None)
                while len(self._fallback_store) >= self.max_entries:
                    self._fallback_store.popitem(last=False)
            self._fallback_store[key] = {"value": value, "expires_at": expires_at}


_STORE_BY_ALIAS: dict[tuple[str, int], PersistedQueryStore] = {}
_STORE_LOCK = threading.Lock()
_ALLOWLIST_FILE_CACHE: OrderedDict[str, tuple[int, int, dict[str, str], set[str]]] = OrderedDict()
_ALLOWLIST_CACHE_LOCK = threading.Lock()


def resolve_persisted_query(
    payload: dict[str, Any],
    *,
    schema_name: Optional[str] = None,
) -> PersistedQueryResolution:
    settings = _load_settings(schema_name)
    if not settings.enabled:
        return PersistedQueryResolution(
            query=payload.get("query"),
            error_code=None,
            error_message=None,
        )

    extensions = payload.get("extensions") or {}
    persisted = extensions.get("persistedQuery") or {}
    sha = str(persisted.get("sha256Hash") or "").strip()
    if not sha:
        query = payload.get("query")
        if (
            query
            and settings.enforce_allowlist
            and _hash_query(query, settings.hash_algorithm)
            not in settings.allowlist_hashes
        ):
            return PersistedQueryResolution(
                query=None,
                error_code=PERSISTED_QUERY_NOT_ALLOWED,
                error_message="Query not allowlisted",
            )
        return PersistedQueryResolution(
            query=payload.get("query"),
            error_code=None,
            error_message=None,
        )

    query = payload.get("query")

    if query:
        if settings.max_query_length and len(query) > settings.max_query_length:
            return PersistedQueryResolution(
                query=None,
                error_code=PERSISTED_QUERY_NOT_ALLOWED,
                error_message="Persisted query exceeds max length",
            )

        computed_hash = _hash_query(query, settings.hash_algorithm)
        if computed_hash != sha:
            return PersistedQueryResolution(
                query=None,
                error_code=PERSISTED_QUERY_HASH_MISMATCH,
                error_message="Persisted query hash mismatch",
            )

        if settings.enforce_allowlist and sha not in settings.allowlist_hashes:
            return PersistedQueryResolution(
                query=None,
                error_code=PERSISTED_QUERY_NOT_ALLOWED,
                error_message="Persisted query not allowlisted",
            )

        allowlisted_query = settings.allowlist.get(sha)
        if allowlisted_query:
            return PersistedQueryResolution(query=allowlisted_query)

        if not settings.allow_unregistered:
            return PersistedQueryResolution(
                query=None,
                error_code=PERSISTED_QUERY_NOT_ALLOWED,
                error_message="Unregistered persisted queries are not allowed",
            )

        _get_store(settings).set(sha, query)
        return PersistedQueryResolution(query=query)

    allowlisted_query = settings.allowlist.get(sha)
    if allowlisted_query:
        return PersistedQueryResolution(query=allowlisted_query)

    if settings.enforce_allowlist and sha not in settings.allowlist_hashes:
        return PersistedQueryResolution(
            query=None,
            error_code=PERSISTED_QUERY_NOT_ALLOWED,
            error_message="Persisted query not allowlisted",
        )

    stored_query = _get_store(settings).get(sha)
    if stored_query:
        return PersistedQueryResolution(query=stored_query)

    return PersistedQueryResolution(
        query=None,
        error_code=PERSISTED_QUERY_NOT_FOUND,
        error_message="Persisted query not found",
    )


def _hash_query(query: str, algorithm: str) -> str:
    algo = (algorithm or "sha256").lower()
    if algo != "sha256":
        algo = "sha256"
    return sha256(query.encode("utf-8")).hexdigest()


def _get_store(settings: PersistedQuerySettings) -> PersistedQueryStore:
    store_key = (settings.cache_alias, int(settings.ttl))
    with _STORE_LOCK:
        store = _STORE_BY_ALIAS.get(store_key)
        if store is None:
            store = PersistedQueryStore(settings.cache_alias, settings.ttl)
            _STORE_BY_ALIAS[store_key] = store
        return store


def _load_settings(schema_name: Optional[str]) -> PersistedQuerySettings:
    enabled = bool(
        get_setting("persisted_query_settings.enabled", False, schema_name)
    )
    cache_alias = str(
        get_setting("persisted_query_settings.cache_alias", "default", schema_name)
    )
    ttl = _coerce_int(
        get_setting("persisted_query_settings.ttl", 86400, schema_name),
        default=86400,
    )
    allow_unregistered = bool(
        get_setting("persisted_query_settings.allow_unregistered", True, schema_name)
    )
    enforce_allowlist = bool(
        get_setting("persisted_query_settings.enforce_allowlist", False, schema_name)
    )
    hash_algorithm = str(
        get_setting("persisted_query_settings.hash_algorithm", "sha256", schema_name)
    )
    max_query_length = _coerce_int(
        get_setting("persisted_query_settings.max_query_length", 0, schema_name),
        default=0,
    )

    allowlist_raw = get_setting(
        "persisted_query_settings.allowlist", None, schema_name
    )
    allowlist_path = get_setting(
        "persisted_query_settings.allowlist_path", None, schema_name
    )

    allowlist, allowlist_hashes = _load_allowlist(
        allowlist_raw, allowlist_path
    )

    return PersistedQuerySettings(
        enabled=enabled,
        cache_alias=cache_alias,
        ttl=ttl,
        allow_unregistered=allow_unregistered,
        enforce_allowlist=enforce_allowlist,
        allowlist=allowlist,
        allowlist_hashes=allowlist_hashes,
        hash_algorithm=hash_algorithm,
        max_query_length=max_query_length,
    )


def _coerce_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _load_allowlist(
    allowlist_raw: Any, allowlist_path: Any
) -> tuple[dict[str, str], set[str]]:
    allowlist: dict[str, str] = {}
    allowlist_hashes: set[str] = set()

    def merge_from(value: Any) -> None:
        if isinstance(value, dict):
            for key, query in value.items():
                key_str = str(key).strip()
                if not key_str:
                    continue
                allowlist_hashes.add(key_str)
                if isinstance(query, str) and query.strip():
                    allowlist[key_str] = query
        elif isinstance(value, (list, tuple, set)):
            for item in value:
                key_str = str(item).strip()
                if key_str:
                    allowlist_hashes.add(key_str)

    merge_from(allowlist_raw)

    if allowlist_path:
        path_str = str(allowlist_path)
        try:
            stat = os.stat(path_str)
            with _ALLOWLIST_CACHE_LOCK:
                cached = _ALLOWLIST_FILE_CACHE.get(path_str)
                if cached and cached[0] == stat.st_mtime_ns and cached[1] == stat.st_size:
                    _ALLOWLIST_FILE_CACHE.move_to_end(path_str)
                    file_allowlist, file_hashes = cached[2], cached[3]
                else:
                    file_allowlist = None
                    file_hashes = None
            if file_allowlist is None:
                with open(path_str, "r", encoding="utf-8") as handle:
                    data = json.load(handle)
                parsed_allowlist: dict[str, str] = {}
                parsed_hashes: set[str] = set()
                if isinstance(data, dict):
                    for key, query in data.items():
                        key_str = str(key).strip()
                        if not key_str:
                            continue
                        parsed_hashes.add(key_str)
                        if isinstance(query, str) and query.strip():
                            parsed_allowlist[key_str] = query
                elif isinstance(data, (list, tuple, set)):
                    for item in data:
                        key_str = str(item).strip()
                        if key_str:
                            parsed_hashes.add(key_str)
                with _ALLOWLIST_CACHE_LOCK:
                    _ALLOWLIST_FILE_CACHE[path_str] = (
                        stat.st_mtime_ns,
                        stat.st_size,
                        parsed_allowlist,
                        parsed_hashes,
                    )
                    _ALLOWLIST_FILE_CACHE.move_to_end(path_str)
                    while len(_ALLOWLIST_FILE_CACHE) > 64:
                        _ALLOWLIST_FILE_CACHE.popitem(last=False)
                file_allowlist, file_hashes = parsed_allowlist, parsed_hashes
            allowlist.update(file_allowlist)
            allowlist_hashes.update(file_hashes)
        except Exception as exc:
            logger.error("Query allowlist %s could not be read: %s", allowlist_path, exc)

    return allowlist, allowlist_hashes
