"""Small, dependency-free statistics helpers."""
from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence


def percentile(values: Sequence[float], p: float) -> float | None:
    """Linear-interpolated percentile (p in 0..100); None for no data."""
    data = sorted(v for v in values if v is not None and not math.isnan(v))
    if not data:
        return None
    rank = p / 100.0 * (len(data) - 1)
    lo = int(rank)
    hi = min(lo + 1, len(data) - 1)
    return data[lo] + (data[hi] - data[lo]) * (rank - lo)


def median(values: Sequence[float]) -> float | None:
    return percentile(values, 50.0)


def spread(values: Iterable[float | None]) -> dict:
    """{'median', 'min', 'max', 'n'} over the non-None values."""
    data = [float(v) for v in values if v is not None]
    if not data:
        return {"median": None, "min": None, "max": None, "n": 0}
    return {"median": median(data), "min": min(data), "max": max(data), "n": len(data)}


def pct_change(before: float | None, after: float | None) -> float | None:
    """Relative change after vs before in percent (negative = lower)."""
    if before is None or after is None or before == 0:
        return None
    return (after - before) / abs(before) * 100.0


def dig(obj: object, path: str) -> float | None:
    """Fetch a numeric value by dotted path ('probe.wake_us.p99'); None if absent."""
    cur = obj
    for key in path.split("."):
        if not isinstance(cur, Mapping) or key not in cur:
            return None
        cur = cur[key]
    if isinstance(cur, bool):
        return float(cur)
    return float(cur) if isinstance(cur, (int, float)) else None


def linear_slope(xs: Sequence[float], ys: Sequence[float]) -> float | None:
    """Least-squares slope dy/dx; None with fewer than 2 points."""
    n = len(xs)
    if n < 2 or n != len(ys):
        return None
    mx, my = sum(xs) / n, sum(ys) / n
    den = sum((x - mx) ** 2 for x in xs)
    if den == 0:
        return None
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / den


class Agg:
    """Running count/sum/min/max: O(1) memory regardless of run length."""

    __slots__ = ("n", "total", "lo", "hi")

    def __init__(self) -> None:
        self.n = 0
        self.total = 0.0
        self.lo: float | None = None
        self.hi: float | None = None

    def add(self, v: float | None) -> None:
        if v is None:
            return
        self.n += 1
        self.total += v
        self.lo = v if self.lo is None else min(self.lo, v)
        self.hi = v if self.hi is None else max(self.hi, v)

    @property
    def mean(self) -> float | None:
        return self.total / self.n if self.n else None

    def as_dict(self) -> dict:
        return {"avg": self.mean, "min": self.lo, "max": self.hi, "n": self.n}
