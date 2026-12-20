"""
Security utilities for GraphQL filter inputs.

This module provides security validation functions and related utilities
for nested filter inputs, including regex pattern validation, filter depth
checking, and complexity limits.
"""

from __future__ import annotations

import logging
import threading
from typing import Any, Dict, Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from .applicator import NestedFilterApplicator
    from .generator import NestedFilterInputGenerator

logger = logging.getLogger(__name__)

# Security constants (defaults, can be overridden via FilteringSettings)
DEFAULT_MAX_REGEX_LENGTH = 500
DEFAULT_MAX_FILTER_DEPTH = 10
DEFAULT_MAX_FILTER_CLAUSES = 50


class FilterSecurityError(ValueError):
    """Raised when a filter violates security constraints."""

    pass


def validate_regex_pattern(
    pattern: str,
    max_length: int = DEFAULT_MAX_REGEX_LENGTH,
    check_redos: bool = True,
) -> str:
    """
    Validate regex pattern for safety.

    Checks for:
    - Pattern length limits
    - Valid regex syntax
    - Known ReDoS (Regular Expression Denial of Service) patterns

    Args:
        pattern: The regex pattern to validate
        max_length: Maximum allowed pattern length
        check_redos: Whether to check for ReDoS patterns

    Returns:
        The validated pattern (unchanged if valid)

    Raises:
        FilterSecurityError: If pattern is invalid or potentially dangerous
    """
    import re

    if not pattern:
        return pattern

    # Length limit
    if len(pattern) > max_length:
        raise FilterSecurityError(
            f"Regex pattern too long: {len(pattern)} chars (max {max_length})"
        )

    # Try to compile to check validity
    try:
        re.compile(pattern)
    except re.error as e:
        raise FilterSecurityError(f"Invalid regex pattern: {e}")

    # Check for structural ReDoS patterns (catastrophic backtracking)
    if check_redos and _has_redos_construct(pattern):
        raise FilterSecurityError(
            "Regex pattern contains potentially dangerous constructs that could cause "
            "catastrophic backtracking. Avoid nested quantifiers, backreferences, or quantified alternations."
        )

    return pattern


def _has_redos_construct(pattern: str) -> bool:
    """Detect nested quantifiers, quantified alternations with wildcards, and backreferences."""
    # Backreferences outside character classes (skipping escaped backslashes).
    in_char_class = False
    escaped = False
    group_stack: list[dict[str, bool]] = []
    last_atom_was_quantified_group = False
    last_atom_quantified = False
    i = 0
    n = len(pattern)

    def _mark_group_quantified(unbounded: bool) -> None:
        if group_stack:
            group_stack[-1]["has_quantifier"] = True
            if unbounded:
                group_stack[-1]["has_unbounded_quantifier"] = True

    while i < n:
        ch = pattern[i]
        if escaped:
            if not in_char_class and ch.isdigit() and ch != "0":
                return True
            escaped = False
            last_atom_was_quantified_group = False
            last_atom_quantified = False
            i += 1
            continue

        if ch == "\\":
            escaped = True
            i += 1
            continue

        if ch == "[" and not in_char_class:
            in_char_class = True
            last_atom_was_quantified_group = False
            last_atom_quantified = False
            i += 1
            continue
        if ch == "]" and in_char_class:
            in_char_class = False
            last_atom_was_quantified_group = False
            last_atom_quantified = False
            i += 1
            continue
        if in_char_class:
            i += 1
            continue

        if ch == "(":
            # Detect group prefix (?...) without mistaking '?' for a quantifier.
            group_stack.append(
                {
                    "has_quantifier": False,
                    "has_unbounded_quantifier": False,
                    "has_alternation": False,
                    "has_wildcard": False,
                }
            )
            last_atom_was_quantified_group = False
            last_atom_quantified = False
            if i + 1 < n and pattern[i + 1] == "?":
                i += 2
                continue
            i += 1
            continue

        if ch == ")":
            closed = group_stack.pop() if group_stack else None
            # Check if this closing group is immediately quantified.
            j = i + 1
            quant_is_unbounded = False
            is_quantified = False
            if j < n and pattern[j] in ("*", "+"):
                is_quantified = True
                quant_is_unbounded = True
            elif j < n and pattern[j] == "{":
                end_brace = pattern.find("}", j + 1)
                if end_brace != -1:
                    inner = pattern[j + 1 : end_brace]
                    if "," in inner or inner.strip().isdigit():
                        is_quantified = True
                        quant_is_unbounded = "," in inner and inner.split(",", 1)[1].strip() == ""
            elif j < n and pattern[j] == "?" and not (
                last_atom_quantified
            ):
                # Optional group (...)?
                is_quantified = False

            if is_quantified and closed is not None:
                if closed["has_quantifier"]:
                    return True
                if closed["has_alternation"]:
                    return True
                if group_stack:
                    group_stack[-1]["has_quantifier"] = True
                    if quant_is_unbounded:
                        group_stack[-1]["has_unbounded_quantifier"] = True
                last_atom_was_quantified_group = True
            else:
                if closed is not None and closed["has_quantifier"] and group_stack:
                    group_stack[-1]["has_quantifier"] = True
                last_atom_was_quantified_group = False
            last_atom_quantified = is_quantified
            i += 1
            continue

        if ch == "|":
            if group_stack:
                group_stack[-1]["has_alternation"] = True
            last_atom_was_quantified_group = False
            last_atom_quantified = False
            i += 1
            continue

        if ch in ("*", "+"):
            if last_atom_quantified:
                # e.g. a** or consecutive quantifiers without lazy marker
                return True
            _mark_group_quantified(unbounded=True)
            last_atom_quantified = True
            i += 1
            continue

        if ch == "?":
            # Lazy quantifier after */+/{...}
            if last_atom_quantified:
                last_atom_quantified = False
            else:
                _mark_group_quantified(unbounded=False)
            i += 1
            continue

        if ch == "{":
            end_brace = pattern.find("}", i + 1)
            if end_brace != -1:
                inner = pattern[i + 1 : end_brace]
                if "," in inner or inner.strip().isdigit():
                    unbounded = "," in inner and inner.split(",", 1)[1].strip() == ""
                    _mark_group_quantified(unbounded=unbounded)
                    last_atom_quantified = True
                    i = end_brace + 1
                    continue

        last_atom_was_quantified_group = False
        last_atom_quantified = False
        i += 1

    return False


def validate_filter_depth(
    where_input: Dict[str, Any],
    current_depth: int = 0,
    max_allowed_depth: int = DEFAULT_MAX_FILTER_DEPTH,
) -> int:
    """
    Validate that filter nesting depth doesn't exceed the limit.

    Args:
        where_input: The where filter dictionary
        current_depth: Current nesting depth
        max_allowed_depth: Maximum allowed nesting depth

    Returns:
        Maximum depth found

    Raises:
        FilterSecurityError: If depth exceeds max_allowed_depth
    """
    if current_depth > max_allowed_depth:
        raise FilterSecurityError(
            f"Filter nesting too deep: depth {current_depth} exceeds maximum {max_allowed_depth}"
        )

    found_max_depth = current_depth

    for key, value in where_input.items():
        if value is None:
            continue

        if key in ("AND", "OR") and isinstance(value, list):
            for item in value:
                if isinstance(item, dict):
                    depth = validate_filter_depth(
                        item, current_depth + 1, max_allowed_depth
                    )
                    found_max_depth = max(found_max_depth, depth)

        elif key == "NOT" and isinstance(value, dict):
            depth = validate_filter_depth(value, current_depth + 1, max_allowed_depth)
            found_max_depth = max(found_max_depth, depth)

        elif isinstance(value, dict):
            # Nested field filter or relation filter
            depth = validate_filter_depth(value, current_depth + 1, max_allowed_depth)
            found_max_depth = max(found_max_depth, depth)

    return found_max_depth


def count_filter_clauses(where_input: Dict[str, Any]) -> int:
    """
    Count the total number of filter clauses in a where input.

    Args:
        where_input: The where filter dictionary

    Returns:
        Total number of filter clauses
    """
    count = 0

    for key, value in where_input.items():
        if value is None:
            continue

        count += 1

        if key in ("AND", "OR") and isinstance(value, list):
            for item in value:
                if isinstance(item, dict):
                    count += count_filter_clauses(item)

        elif key == "NOT" and isinstance(value, dict):
            count += count_filter_clauses(value)

        elif isinstance(value, dict):
            count += count_filter_clauses(value)

    return count


def validate_filter_complexity(
    where_input: Dict[str, Any],
    max_depth: int = DEFAULT_MAX_FILTER_DEPTH,
    max_clauses: int = DEFAULT_MAX_FILTER_CLAUSES,
) -> None:
    """
    Validate that filter complexity doesn't exceed limits.

    Checks both depth and total clause count.

    Args:
        where_input: The where filter dictionary
        max_depth: Maximum allowed nesting depth
        max_clauses: Maximum allowed filter clauses

    Raises:
        FilterSecurityError: If filter exceeds complexity limits
    """
    if not where_input:
        return

    # Check depth
    validate_filter_depth(where_input, max_allowed_depth=max_depth)

    # Check clause count
    clause_count = count_filter_clauses(where_input)
    if clause_count > max_clauses:
        raise FilterSecurityError(
            f"Filter too complex: {clause_count} clauses (max {max_clauses})"
        )


# =============================================================================
# Singleton Registries for Filter Generators and Applicators
# =============================================================================

_filter_applicator_registry: Dict[str, "NestedFilterApplicator"] = {}
_filter_generator_registry: Dict[str, "NestedFilterInputGenerator"] = {}
_registry_lock = threading.RLock()


def get_nested_filter_applicator(
    schema_name: str = "default",
) -> "NestedFilterApplicator":
    """
    Get or create a filter applicator for the schema (singleton pattern).

    This ensures filter applicators are reused across requests, avoiding
    repeated initialization overhead.

    Args:
        schema_name: Schema name for multi-schema support

    Returns:
        NestedFilterApplicator instance for the schema
    """
    # Import here to avoid circular imports
    from .applicator import NestedFilterApplicator
    with _registry_lock:
        if schema_name not in _filter_applicator_registry:
            _filter_applicator_registry[schema_name] = NestedFilterApplicator(schema_name)
        return _filter_applicator_registry[schema_name]


def get_nested_filter_generator(
    schema_name: str = "default",
) -> "NestedFilterInputGenerator":
    """
    Get or create a filter generator for the schema (singleton pattern).

    This ensures filter generators are reused across requests, avoiding
    repeated initialization and cache misses.

    Args:
        schema_name: Schema name for multi-schema support

    Returns:
        NestedFilterInputGenerator instance for the schema
    """
    # Import here to avoid circular imports
    from .generator import NestedFilterInputGenerator

    with _registry_lock:
        if schema_name not in _filter_generator_registry:
            _filter_generator_registry[schema_name] = NestedFilterInputGenerator(
                schema_name=schema_name
            )
        return _filter_generator_registry[schema_name]


def clear_filter_caches(schema_name: Optional[str] = None) -> None:
    """
    Clear filter caches. Call on schema reload or in tests.

    Args:
        schema_name: Specific schema to clear, or None for all schemas
    """
    with _registry_lock:
        if schema_name:
            _filter_applicator_registry.pop(schema_name, None)
            generator = _filter_generator_registry.pop(schema_name, None)
            if generator:
                generator.clear_cache()
        else:
            for generator in _filter_generator_registry.values():
                generator.clear_cache()
            _filter_applicator_registry.clear()
            _filter_generator_registry.clear()


__all__ = [
    "FilterSecurityError",
    "validate_regex_pattern",
    "validate_filter_depth",
    "count_filter_clauses",
    "validate_filter_complexity",
    "get_nested_filter_applicator",
    "get_nested_filter_generator",
    "clear_filter_caches",
    "DEFAULT_MAX_REGEX_LENGTH",
    "DEFAULT_MAX_FILTER_DEPTH",
    "DEFAULT_MAX_FILTER_CLAUSES",
    "_filter_generator_registry",
    "_filter_applicator_registry",
]
