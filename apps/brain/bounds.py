"""Interval bounds for proportions from few labels — pure arithmetic, no dependencies.

Brain judges itself on small counts (tens of decisions a week), where a bare rate misleads: 9 of 10 is not 90%. Every
rate that gates an automatic decision is a bound, never a point estimate.

  wilson_lower(k, n)   a conservative lower bound on a success rate (what learning may fix by itself, `autonomy`)
"""
from __future__ import annotations

import math


def wilson_lower(k: int, n: int, z: float = 1.96) -> float:
    """The lower end of the Wilson score interval for k successes in n (0 when n is 0)."""
    if n <= 0:
        return 0.0
    p = k / n
    centre = p + z * z / (2 * n)
    spread = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return max(0.0, (centre - spread) / (1 + z * z / n))
