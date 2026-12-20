"""
Lightweight query cache hooks for GraphQL resolvers.

Caching is opt-in and disabled unless a backend is registered via
rail_django.core.services.set_query_cache_factory.
"""

from __future__ import annotations

import threading
import time
import uuid
from collections import OrderedDict
from typing import Any, Dict, Optional


class InMemoryQueryCacheBackend:
    """Simple bounded LRU in-memory cache backend for tests or local development."""

    def __init__(
        self,
        default_timeout: int = 300,
        max_entries: int = 5000,
        max_versions: int = 2000,
    ):
        self.default_timeout = default_timeout
        self.max_entries = max(1, int(max_entries))
        self.max_versions = max(1, int(max_versions))
        self._lock = threading.RLock()
        self._store: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._versions: OrderedDict[str, str] = OrderedDict()

    def get(self, key: str) -> Any:
        with self._lock:
            entry = self._store.get(key)
            if not entry:
                return None
            expires_at = entry.get("expires_at")
            if expires_at is not None and expires_at <= time.time():
                self._store.pop(key, None)
                return None
            self._store.move_to_end(key)
            return entry.get("value")

    def set(self, key: str, value: Any, timeout: Optional[int] = None) -> None:
        resolved_timeout = self.default_timeout if timeout is None else timeout
        now = time.time()
        expires_at = None
        if resolved_timeout and resolved_timeout > 0:
            expires_at = now + resolved_timeout
        with self._lock:
            if key in self._store:
                self._store.pop(key, None)
            elif len(self._store) >= self.max_entries:
                expired_keys = [
                    k
                    for k, item in self._store.items()
                    if item.get("expires_at") is not None and item["expires_at"] <= now
                ]
                for expired_key in expired_keys:
                    self._store.pop(expired_key, None)
                while len(self._store) >= self.max_entries:
                    self._store.popitem(last=False)
            self._store[key] = {"value": value, "expires_at": expires_at}

    def get_version(self, namespace: str) -> str:
        with self._lock:
            version = self._versions.get(namespace)
            if version:
                self._versions.move_to_end(namespace)
                return version
            version = _new_version()
            if len(self._versions) >= self.max_versions:
                self._versions.popitem(last=False)
            self._versions[namespace] = version
            return version

    def bump_version(self, namespace: str) -> str:
        version = _new_version()
        with self._lock:
            if namespace in self._versions:
                self._versions.move_to_end(namespace)
            elif len(self._versions) >= self.max_versions:
                self._versions.popitem(last=False)
            self._versions[namespace] = version
        return version


def _new_version() -> str:
    return uuid.uuid4().hex
