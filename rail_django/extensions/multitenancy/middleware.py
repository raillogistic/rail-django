"""
Multitenancy GraphQL middleware.
"""

from typing import Optional
from .settings import get_multitenancy_settings
from .resolver import resolve_tenant_id
from .applicator import _ensure_supported_isolation_mode, filter_result_for_tenant


class TenantContextMiddleware:
    """
    GraphQL middleware that resolves tenant context and enforces tenant scoping.
    """

    def __init__(self, schema_name: Optional[str] = None):
        self.schema_name = schema_name

    @staticmethod
    def _get_cached_settings(context, schema_name: Optional[str]):
        key = schema_name or "default"
        if context is not None:
            cache = getattr(context, "_rail_mt_settings_cache", None)
            if isinstance(cache, dict) and key in cache:
                return cache[key]
        settings = get_multitenancy_settings(schema_name)
        if context is not None:
            cache = getattr(context, "_rail_mt_settings_cache", None)
            if not isinstance(cache, dict):
                cache = {}
                try:
                    setattr(context, "_rail_mt_settings_cache", cache)
                except Exception:
                    cache = None
            if isinstance(cache, dict):
                cache[key] = settings
        return settings

    @staticmethod
    def _is_root_field(info) -> bool:
        path = getattr(info, "path", None)
        return path is None or getattr(path, "prev", None) is None

    def resolve(self, next_resolver, root, info, **kwargs):
        context = getattr(info, "context", None)
        schema_name = self.schema_name or getattr(context, "schema_name", None)
        settings = self._get_cached_settings(context, schema_name)
        _ensure_supported_isolation_mode(settings)
        if not settings.enabled:
            return next_resolver(root, info, **kwargs)

        if self._is_root_field(info):
            resolve_tenant_id(context, schema_name=schema_name)
        result = next_resolver(root, info, **kwargs)
        if result is None or isinstance(result, (str, int, float, bool, dict)):
            return result
        return filter_result_for_tenant(
            result, info, schema_name=schema_name, settings=settings
        )
