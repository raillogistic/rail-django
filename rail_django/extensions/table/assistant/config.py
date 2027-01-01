"""Settings and error type for the Table AI Search assistant.

Reads ``RAIL_DJANGO_TABLE_ASSISTANT`` when defined and falls back to
``RAIL_DJANGO_REPORTING["assistant"]`` so projects configure one AI provider
and one set of superuser runtime limits for both reporting and table search.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Callable, Optional

from django.conf import settings
from django.utils.module_loading import import_string

from ...reporting.assistant.config import (
    DEFAULTS,
    DYNAMIC_KEYS,
    assistant_provider as reporting_assistant_provider,
    assistant_setting as reporting_assistant_setting,
)


class TableAiError(ValueError):
    """Expected, user-facing error raised by the table AI search assistant."""


def table_ai_setting(name: str) -> Any:
    override = getattr(settings, "RAIL_DJANGO_TABLE_ASSISTANT", None)
    if isinstance(override, Mapping) and override:
        resolver_path = override.get("settings_provider")
        if name in DYNAMIC_KEYS and resolver_path:
            resolved = import_string(resolver_path)()
            if isinstance(resolved, Mapping) and resolved.get(name) is not None:
                return resolved[name]
        if name in override:
            return override[name]
    return reporting_assistant_setting(name)


def table_ai_provider() -> Optional[Callable[[list[dict]], dict]]:
    """Project callable ``messages -> dict`` or ``None`` when AI search is off."""
    override = getattr(settings, "RAIL_DJANGO_TABLE_ASSISTANT", None)
    if isinstance(override, Mapping) and override.get("provider"):
        path = override.get("provider")
        available = override.get("available")
        if not path or (available and not import_string(available)()):
            return None
        return import_string(path)
    return reporting_assistant_provider()


__all__ = ["DEFAULTS", "TableAiError", "table_ai_provider", "table_ai_setting"]
