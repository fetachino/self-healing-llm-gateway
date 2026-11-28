"""Bounded exponential backoff with jitter."""

from __future__ import annotations

import random


def backoff_delay(
    attempt: int,
    *,
    base_seconds: float,
    max_seconds: float,
    rng: random.Random | None = None,
) -> float:
    """Equal-jitter exponential backoff.

    attempt is 1-based: the delay after the first failure uses base_seconds.
    The result is always inside [raw / 2, raw] so retries stay bounded.
    """
    if attempt < 1:
        raise ValueError("attempt must be >= 1")
    raw = min(max_seconds, base_seconds * (2 ** (attempt - 1)))
    generator = rng or random.Random()  # noqa: S311 - jitter does not need crypto randomness
    return raw / 2 + generator.uniform(0, raw / 2)
