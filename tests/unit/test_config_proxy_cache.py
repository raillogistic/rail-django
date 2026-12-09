"""Shared settings cache: misses keep each caller's default, overrides invalidate."""

import pytest
from django.test import override_settings

from rail_django.config_proxy import (
    clear_runtime_settings,
    configure_schema_settings,
    get_setting,
)

pytestmark = pytest.mark.unit


def test_missing_key_returns_each_callers_default():
    assert get_setting("nope.missing_key", 1, "cache_schema") == 1
    assert get_setting("nope.missing_key", 2, "cache_schema") == 2


def test_override_settings_invalidates_cached_value():
    with override_settings(RAIL_DJANGO_GRAPHQL={"custom": {"flag": "a"}}):
        assert get_setting("custom.flag") == "a"
    with override_settings(RAIL_DJANGO_GRAPHQL={"custom": {"flag": "b"}}):
        assert get_setting("custom.flag") == "b"


def test_configure_schema_settings_invalidates_cached_value():
    try:
        configure_schema_settings("cache_schema", custom={"flag": "x"})
        assert get_setting("custom.flag", None, "cache_schema") == "x"
        configure_schema_settings("cache_schema", custom={"flag": "y"})
        assert get_setting("custom.flag", None, "cache_schema") == "y"
    finally:
        clear_runtime_settings("cache_schema")
    assert get_setting("custom.flag", "gone", "cache_schema") == "gone"
