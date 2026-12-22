"""Small, dependency-free statistics. Every proportion is reported with its n and a Wilson 95% interval."""

from __future__ import annotations

import math
from typing import Iterable, Sequence


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return (0.0, 1.0)
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (max(0.0, c - h), min(1.0, c + h))


def proportion(k: int, n: int) -> dict:
    lo, hi = wilson(k, n)
    return {"k": k, "n": n, "rate": (k / n) if n else None, "ci95": [round(lo, 4), round(hi, 4)]}


def mean_sd(xs: Sequence[float]) -> dict:
    xs = list(xs)
    if not xs:
        return {"n": 0, "mean": None, "sd": None}
    m = sum(xs) / len(xs)
    sd = math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1)) if len(xs) > 1 else 0.0
    return {"n": len(xs), "mean": m, "sd": sd}


def percentile(xs: Iterable[float], p: float) -> float | None:
    xs = sorted(xs)
    if not xs:
        return None
    k = (len(xs) - 1) * p / 100
    f, c = math.floor(k), math.ceil(k)
    return xs[f] if f == c else xs[f] + (xs[c] - xs[f]) * (k - f)


def trial_spread(per_trial_rates: Sequence[float]) -> dict:
    """Variation of a pass rate ACROSS repeated trials (non-determinism), not within one."""
    s = mean_sd(per_trial_rates)
    s["min"], s["max"] = (min(per_trial_rates), max(per_trial_rates)) if per_trial_rates else (None, None)
    return s
