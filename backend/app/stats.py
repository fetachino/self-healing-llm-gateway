"""Small deterministic statistics helpers shared by health and admin views."""

from __future__ import annotations

import math


def percentile(values: list[float], fraction: float) -> float:
    """Linear-interpolated percentile; zero for an empty sample."""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    position = (len(ordered) - 1) * min(1.0, max(0.0, fraction))
    low = math.floor(position)
    high = math.ceil(position)
    if low == high:
        return float(ordered[low])
    return float(ordered[low] + (ordered[high] - ordered[low]) * (position - low))
