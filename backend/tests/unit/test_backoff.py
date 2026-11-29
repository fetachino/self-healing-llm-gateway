from __future__ import annotations

import random

import pytest
from app.routing.backoff import backoff_delay


def test_backoff_uses_full_jitter_bounds() -> None:
    rng = random.Random(7)
    for attempt in range(1, 8):
        delay = backoff_delay(attempt, base_seconds=0.2, max_seconds=3.0, rng=rng)
        raw = min(3.0, 0.2 * (2 ** (attempt - 1)))
        assert 0.0 <= delay <= raw


def test_backoff_draws_uniformly_from_zero_to_capped_delay() -> None:
    raw = 0.8
    expected = random.Random(11).uniform(0.0, raw)
    actual = backoff_delay(3, base_seconds=0.2, max_seconds=3.0, rng=random.Random(11))
    assert actual == pytest.approx(expected)


def test_backoff_is_capped_before_jittering() -> None:
    cap = 3.0
    expected = random.Random(1).uniform(0.0, cap)
    actual = backoff_delay(50, base_seconds=0.2, max_seconds=cap, rng=random.Random(1))
    assert actual == pytest.approx(expected)
    assert 0.0 <= actual <= cap


def test_backoff_rejects_non_positive_attempt() -> None:
    with pytest.raises(ValueError):
        backoff_delay(0, base_seconds=0.2, max_seconds=3.0)


def test_backoff_rejects_negative_bounds() -> None:
    with pytest.raises(ValueError):
        backoff_delay(1, base_seconds=-0.1, max_seconds=3.0)
    with pytest.raises(ValueError):
        backoff_delay(1, base_seconds=0.2, max_seconds=-3.0)
