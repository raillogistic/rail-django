"""
Configuration management for Rail Django GraphQL.

This module provides a settings proxy that handles hierarchical configuration
resolution from schema-specific, Django global, and library default settings.
"""

import threading
from typing import Any, Dict, Optional

from django.conf import settings
from django.core.signals import setting_changed

# Import comprehensive library defaults from defaults.py
from .config.defaults import LIBRARY_DEFAULTS


# Runtime storage for schema settings overrides (avoids modifying Django settings)
_RUNTIME_SCHEMA_SETTINGS: dict[str, Any] = {}

# Resolved values shared by every proxy, keyed by (schema_name, key).
# get_setting() builds a new proxy per call, so a per-instance cache never hit
# and each resolver walked the settings dicts again. Cleared by clear_cache(),
# set(), configure_schema_settings() and Django's setting_changed signal.
_SETTINGS_CACHE: dict[tuple[Optional[str], str], Any] = {}
_SETTINGS_LOCK = threading.RLock()
_UNCACHED = object()
_MISSING = object()


def _clone_setting_value(value: Any) -> Any:
    """Return a defensive copy of mutable container setting values."""
    if isinstance(value, dict):
        return {k: _clone_setting_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_clone_setting_value(v) for v in value]
    if isinstance(value, set):
        return {_clone_setting_value(v) for v in value}
    return value


def _deep_merge_dicts(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Deep-merge setting dictionaries while preserving explicit None overrides."""
    merged = _clone_setting_value(base)
    for k, v in override.items():
        if isinstance(merged.get(k), dict) and isinstance(v, dict):
            merged[k] = _deep_merge_dicts(merged[k], v)
        else:
            merged[k] = _clone_setting_value(v)
    return merged


class SettingsProxy:
    """
    Proxy for accessing Rail Django GraphQL settings with hierarchical resolution.

    Settings are resolved in the following order:
    1. Runtime schema-specific settings (via configure_schema_settings)
    2. Schema-specific settings (RAIL_DJANGO_GRAPHQL_SCHEMAS[schema_name])
    3. Global Django settings (RAIL_DJANGO_GRAPHQL)
    4. Library defaults (LIBRARY_DEFAULTS)
    """

    def __init__(self, schema_name: Optional[str] = None):
        """
        Initialize the settings proxy.

        Args:
            schema_name: Name of the schema for schema-specific settings
        """
        self.schema_name = schema_name
        self._cache = _SETTINGS_CACHE

    def get(self, key: str, default: Any = None) -> Any:
        """
        Get a setting value with hierarchical resolution and caching.

        Args:
            key: Setting key to retrieve
            default: Default value if setting is not found

        Returns:
            The setting value from the highest priority source
        """
        cache_key = (self.schema_name, key)
        with _SETTINGS_LOCK:
            cached = self._cache.get(cache_key, _UNCACHED)
            if cached is not _UNCACHED:
                return default if cached is _MISSING else _clone_setting_value(cached)

            tier_values = self._resolve_tier_values(key)
            non_missing = [val for val in tier_values if val is not _MISSING]
            if not non_missing:
                # Remember the miss, not this caller's default: callers differ on defaults.
                self._cache[cache_key] = _MISSING
                return default

            highest_value = non_missing[-1]
            if isinstance(highest_value, dict):
                merged: Optional[dict[str, Any]] = None
                for val in non_missing:
                    if isinstance(val, dict):
                        merged = (
                            _clone_setting_value(val)
                            if merged is None
                            else _deep_merge_dicts(merged, val)
                        )
                    else:
                        merged = None
                resolved = merged if merged is not None else _clone_setting_value(highest_value)
            else:
                resolved = _clone_setting_value(highest_value)

            self._cache[cache_key] = resolved
            return _clone_setting_value(resolved)

    def _resolve_tier_values(self, key: str) -> list[Any]:
        """Resolve setting values from lowest to highest priority tier."""
        tiers: list[Any] = [
            self._get_nested_value_or_missing(LIBRARY_DEFAULTS, key),
            self._get_nested_value_or_missing(
                getattr(settings, "RAIL_DJANGO_GRAPHQL", {}), key
            ),
        ]
        if self.schema_name:
            schema_settings = getattr(settings, "RAIL_DJANGO_GRAPHQL_SCHEMAS", {})
            if isinstance(schema_settings, dict) and self.schema_name in schema_settings:
                tiers.append(
                    self._get_nested_value_or_missing(
                        schema_settings[self.schema_name], key
                    )
                )
            else:
                tiers.append(_MISSING)
            runtime_settings = _RUNTIME_SCHEMA_SETTINGS.get(self.schema_name)
            if runtime_settings is not None:
                tiers.append(self._get_nested_value_or_missing(runtime_settings, key))
            else:
                tiers.append(_MISSING)
        return tiers

    def _get_schema_setting(self, key: str) -> Any:
        """
        Get setting from schema-specific configuration.

        Args:
            key: Setting key to retrieve

        Returns:
            The setting value or None if not found
        """
        if not self.schema_name:
            return None

        # Check runtime settings first
        runtime_settings = _RUNTIME_SCHEMA_SETTINGS.get(self.schema_name)
        if runtime_settings is not None:
            val = self._get_nested_value_or_missing(runtime_settings, key)
            if val is not _MISSING:
                return _clone_setting_value(val)

        schema_settings = getattr(settings, "RAIL_DJANGO_GRAPHQL_SCHEMAS", {})
        if not isinstance(schema_settings, dict) or self.schema_name not in schema_settings:
            return None

        val = self._get_nested_value_or_missing(schema_settings[self.schema_name], key)
        return None if val is _MISSING else _clone_setting_value(val)

    def _get_django_setting(self, key: str) -> Any:
        """
        Get setting from global Django RAIL_DJANGO_GRAPHQL settings.

        Args:
            key: Setting key to retrieve

        Returns:
            The setting value or None if not found
        """
        django_settings = getattr(settings, "RAIL_DJANGO_GRAPHQL", {})
        val = self._get_nested_value_or_missing(django_settings, key)
        return None if val is _MISSING else _clone_setting_value(val)

    def _get_library_default(self, key: str) -> Any:
        """
        Get setting from library defaults.

        Args:
            key: Setting key to retrieve

        Returns:
            The setting value or None if not found
        """
        val = self._get_nested_value_or_missing(LIBRARY_DEFAULTS, key)
        return None if val is _MISSING else _clone_setting_value(val)

    def _get_nested_value_or_missing(self, data: Any, key: str) -> Any:
        if not isinstance(data, dict):
            return _MISSING

        keys = key.split(".")
        current: Any = data

        for k in keys:
            if not isinstance(current, dict) or k not in current:
                return _MISSING
            current = current[k]

        return current

    def _get_nested_value(self, data: dict[str, Any], key: str) -> Any:
        """
        Get nested value from dictionary using dot notation.

        Args:
            data: Dictionary to search in
            key: Key to retrieve (supports dot notation for nested access)

        Returns:
            The value or None if not found
        """
        val = self._get_nested_value_or_missing(data, key)
        return None if val is _MISSING else val

    def set(self, key: str, value: Any) -> None:
        """
        Set a setting value (runtime only, not persistent).

        Args:
            key: Setting key to set
            value: Value to set
        """
        # A global value also feeds every schema that does not override it.
        with _SETTINGS_LOCK:
            self._cache.clear()

            # Set in Django settings (runtime only)
            if not hasattr(settings, "RAIL_DJANGO_GRAPHQL"):
                settings.RAIL_DJANGO_GRAPHQL = {}

            self._set_nested_value(settings.RAIL_DJANGO_GRAPHQL, key, value)

    def _set_nested_value(self, data: dict[str, Any], key: str, value: Any) -> None:
        """
        Set nested value in dictionary using dot notation.

        Args:
            data: Dictionary to set value in
            key: Key to set (supports dot notation for nested access)
            value: Value to set
        """
        keys = key.split(".")
        current = data

        # Navigate to the parent of the target key
        for k in keys[:-1]:
            if k not in current:
                current[k] = {}
            current = current[k]

        # Set the final value
        current[keys[-1]] = value

    def clear_cache(self) -> None:
        """
        Clear the settings cache.
        """
        with _SETTINGS_LOCK:
            self._cache.clear()

    def validate(self) -> dict[str, Any]:
        """
        Validate current settings configuration.

        Returns:
            Dictionary with validation results
        """
        validation_results = {"valid": True, "errors": [], "warnings": []}

        # Validate schema-specific settings if schema_name is provided
        if self.schema_name:
            schema_settings = getattr(settings, "RAIL_DJANGO_GRAPHQL_SCHEMAS", {})
            runtime_exists = self.schema_name in _RUNTIME_SCHEMA_SETTINGS
            django_exists = self.schema_name in schema_settings

            if not runtime_exists and not django_exists:
                validation_results["warnings"].append(
                    f"Schema '{self.schema_name}' not found in RAIL_DJANGO_GRAPHQL_SCHEMAS or runtime settings"
                )

        # Validate critical settings
        critical_settings = [
            "schema_settings.disable_security_mutations",
            "performance_settings.max_query_depth",
            "performance_settings.max_query_complexity",
        ]
        for setting in critical_settings:
            value = self.get(setting)
            if value is None:
                validation_results["errors"].append(
                    f"Critical setting '{setting}' is None"
                )
                validation_results["valid"] = False

        return validation_results


# Global settings proxy instance (no schema-specific settings)
settings_proxy = SettingsProxy()


def get_settings_proxy(schema_name: Optional[str] = None) -> SettingsProxy:
    """
    Get a settings proxy instance for the specified schema.

    Args:
        schema_name: Name of the schema for schema-specific settings

    Returns:
        SettingsProxy instance
    """
    return SettingsProxy(schema_name)


def get_setting(
    key: str, default: Any = None, schema_name: Optional[str] = None
) -> Any:
    """
    Get a setting value using the hierarchical settings system.

    Args:
        key: Setting key to retrieve
        default: Default value if setting is not found
        schema_name: Name of the schema for schema-specific settings

    Returns:
        The setting value from the highest priority source
    """
    proxy = get_settings_proxy(schema_name)
    return proxy.get(key, default)


def configure_schema_settings(
    schema_name: str, clear_existing: bool = False, **overrides: Any
) -> None:
    """
    Configure schema-specific settings overrides.

    Args:
        schema_name: Name of the schema to configure
        clear_existing: Whether to clear existing runtime settings for this schema
        **overrides: Setting key-value pairs to override for this schema
    """
    # Use runtime settings instead of modifying Django settings directly
    with _SETTINGS_LOCK:
        if clear_existing or schema_name not in _RUNTIME_SCHEMA_SETTINGS:
            _RUNTIME_SCHEMA_SETTINGS[schema_name] = {}

        _RUNTIME_SCHEMA_SETTINGS[schema_name].update(overrides)
        _SETTINGS_CACHE.clear()


def clear_runtime_settings(schema_name: Optional[str] = None) -> None:
    """
    Clear runtime settings overrides.

    Args:
        schema_name: If provided, only clear settings for this schema.
                    If None, clear all runtime settings.
    """
    with _SETTINGS_LOCK:
        if schema_name:
            _RUNTIME_SCHEMA_SETTINGS.pop(schema_name, None)
        else:
            _RUNTIME_SCHEMA_SETTINGS.clear()

        # Also clear the settings proxy cache
        _SETTINGS_CACHE.clear()


def get_settings_for_schema(schema_name: str) -> SettingsProxy:
    """
    Get a settings proxy instance for the specified schema.

    Args:
        schema_name: Name of the schema to get settings for

    Returns:
        SettingsProxy instance configured for the schema
    """
    return get_settings_proxy(schema_name)


def get_schema_settings(schema_name: str) -> SettingsProxy:
    """
    Get settings for a specific schema.

    Args:
        schema_name: Name of the schema to get settings for

    Returns:
        SettingsProxy instance configured for the schema
    """
    return get_settings_for_schema(schema_name)


def get_mutation_generator_settings(schema_name: str) -> "MutationGeneratorSettings":
    """
    Get mutation generator settings for a specific schema using hierarchical loading.

    Args:
        schema_name: Name of the schema to get mutation settings for

    Returns:
        MutationGeneratorSettings instance
    """
    from .core.settings import MutationGeneratorSettings

    return MutationGeneratorSettings.from_schema(schema_name)


def get_type_generator_settings(schema_name: Optional[str] = None):
    """
    Get type generator settings for the specified schema using hierarchical loading.

    Args:
        schema_name: Name of the schema for schema-specific settings

    Returns:
        TypeGeneratorSettings instance
    """
    from .core.settings import TypeGeneratorSettings

    if schema_name is None:
        schema_name = "default"

    return TypeGeneratorSettings.from_schema(schema_name)


def get_query_generator_settings(schema_name: Optional[str] = None):
    """
    Get query generator settings for the specified schema using hierarchical loading.

    Args:
        schema_name: Name of the schema for schema-specific settings

    Returns:
        QueryGeneratorSettings instance
    """
    from .core.settings import QueryGeneratorSettings

    if schema_name is None:
        schema_name = "default"

    return QueryGeneratorSettings.from_schema(schema_name)


def get_subscription_generator_settings(schema_name: Optional[str] = None):
    """
    Get subscription generator settings for the specified schema using hierarchical loading.

    Args:
        schema_name: Name of the schema for schema-specific settings

    Returns:
        SubscriptionGeneratorSettings instance
    """
    from .core.settings import SubscriptionGeneratorSettings

    if schema_name is None:
        schema_name = "default"

    return SubscriptionGeneratorSettings.from_schema(schema_name)


def get_core_schema_settings(schema_name: Optional[str] = None) -> dict[str, Any]:
    """
    Get core schema settings for the specified schema using hierarchical loading.

    Args:
        schema_name: Name of the schema for schema-specific settings

    Returns:
        Dictionary containing core schema settings
    """
    from .core.settings import SchemaSettings

    if schema_name is None:
        schema_name = "default"

    schema_settings = SchemaSettings.from_schema(schema_name)

    # Convert dataclass to dictionary
    return {
        field.name: getattr(schema_settings, field.name)
        for field in schema_settings.__dataclass_fields__.values()
    }


def _clear_settings_cache_on_change(**kwargs: Any) -> None:
    """Drop resolved values when override_settings() swaps Django settings."""
    with _SETTINGS_LOCK:
        _SETTINGS_CACHE.clear()


setting_changed.connect(
    _clear_settings_cache_on_change, dispatch_uid="rail_django_settings_cache"
)
