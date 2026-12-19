"""Interval bounds for proportions from few labels — pure arithmetic, no dependencies.

Brain judges itself on small counts (tens of decisions a week), where a bare rate misleads: 9 of 10 is not 90%. Every
rate that gates an automatic decision is a bound, never a point estimate.

  wilson_lower(k, n)            a conservative lower bound on a success rate (the auto-decider's calibration gate)
  clopper_pearson_upper(k, n)   the exact upper bound on an error rate (the gate for letting it act)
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


def _binom_cdf(k: int, n: int, p: float) -> float:
    """P(X <= k) for X ~ Binomial(n, p), summed in log space so large n does not underflow."""
    if p <= 0:
        return 1.0
    if p >= 1:
        return 1.0 if k >= n else 0.0
    lp, lq = math.log(p), math.log1p(-p)
    log_n = math.lgamma(n + 1)
    return min(1.0, sum(math.exp(log_n - math.lgamma(i + 1) - math.lgamma(n - i + 1) + i * lp + (n - i) * lq)
                        for i in range(0, k + 1)))


def clopper_pearson_upper(k: int, n: int, alpha: float = 0.05) -> float:
    """The exact one-sided (1 - alpha) upper bound on a rate seen k times in n: the p at which seeing k or fewer has
    probability alpha. 1 when n is 0 — no evidence bounds nothing."""
    if n <= 0:
        return 1.0
    if k >= n:
        return 1.0
    lo, hi = k / n, 1.0
    for _ in range(60):
        mid = (lo + hi) / 2
        if _binom_cdf(k, n, mid) > alpha:
            lo = mid
        else:
            hi = mid
    return hi
