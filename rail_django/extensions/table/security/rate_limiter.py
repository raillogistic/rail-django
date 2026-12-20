"""Fixed-window rate limiter."""

from __future__ import annotations

from ....core.rate_limiting import _consume

WINDOW_SECONDS = 60
REQUEST_LIMIT = 120


def is_rate_limited(subject: str, limit: int = REQUEST_LIMIT, window: int = WINDOW_SECONDS) -> bool:
    return not _consume(f"rail:table:rl:{subject}", limit, window, 1)
