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
    """Full-jitter exponential backoff.

    attempt is 1-based: the delay after the first failure uses base_seconds.
    The capped delay is computed first, then the actual delay is drawn
    uniformly from [0, capped_delay] so retries stay bounded and decorrelated.
    """
    if attempt < 1:
        raise ValueError("attempt must be >= 1")
    if base_seconds < 0 or max_seconds < 0:
        raise ValueError("base_seconds and max_seconds must be >= 0")
    raw = min(max_seconds, base_seconds * (2 ** (attempt - 1)))
    generator = rng or random.Random()  # noqa: S311 - jitter does not need crypto randomness
    return generator.uniform(0.0, raw)
