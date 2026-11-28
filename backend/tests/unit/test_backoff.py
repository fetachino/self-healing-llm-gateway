from __future__ import annotations

import random

import pytest
from app.routing.backoff import backoff_delay


def test_backoff_stays_within_jitter_bounds() -> None:
    rng = random.Random(7)
    for attempt in range(1, 8):
        delay = backoff_delay(attempt, base_seconds=0.2, max_seconds=3.0, rng=rng)
        raw = min(3.0, 0.2 * (2 ** (attempt - 1)))
        assert raw / 2 <= delay <= raw


def test_backoff_is_capped() -> None:
    rng = random.Random(1)
    assert backoff_delay(50, base_seconds=0.2, max_seconds=3.0, rng=rng) <= 3.0


def test_backoff_rejects_non_positive_attempt() -> None:
    with pytest.raises(ValueError):
        backoff_delay(0, base_seconds=0.2, max_seconds=3.0)
