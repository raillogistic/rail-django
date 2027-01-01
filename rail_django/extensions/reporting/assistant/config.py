"""Settings of the assistant: ``RAIL_DJANGO_REPORTING["assistant"]``."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Callable, Optional

from django.conf import settings
from django.utils.module_loading import import_string

DEFAULTS = {
    "provider": "",
    "available": "",
    "settings_provider": "",
    "email_sender": "",
    "app_name": "Assistant d'états IA",
    "app_url": "",
    "email_signature": "",
    "time_zone": "",
    "questions_per_hour": 20,
    "runs_per_minute": 30,
    "shares_per_hour": 30,
    "saved_per_user": 200,
    "allow_value_inspection": False,
}

# Only safe runtime values may come from a dynamic settings_provider (never callables).
DYNAMIC_KEYS = frozenset({
    "time_zone",
    "questions_per_hour",
    "runs_per_minute",
    "saved_per_user",
    "allow_value_inspection",
})


def assistant_setting(name: str) -> Any:
    config = (getattr(settings, "RAIL_DJANGO_REPORTING", None) or {}).get("assistant") or {}
    resolver_path = config.get("settings_provider")
    if name in DYNAMIC_KEYS and resolver_path:
        resolved = import_string(resolver_path)()
        if isinstance(resolved, Mapping) and resolved.get(name) is not None:
            return resolved[name]
    return config.get(name, DEFAULTS[name])


def assistant_provider() -> Optional[Callable[[list[dict]], dict]]:
    """The project's function ``messages -> dict``; None when the assistant is off."""
    path, available = assistant_setting("provider"), assistant_setting("available")
    if not path or (available and not import_string(available)()):
        return None
    return import_string(path)


def assistant_email_sender() -> Optional[Callable[..., Any]]:
    """Optional project email delivery hook; falls back to Django's EmailMultiAlternatives."""
    path = assistant_setting("email_sender")
    return import_string(path) if path else None


__all__ = ["DYNAMIC_KEYS", "assistant_email_sender", "assistant_provider", "assistant_setting"]
