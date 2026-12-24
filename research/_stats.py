"""Small pure statistics shared by the research scripts (floats; money stays Decimal upstream)."""

from __future__ import annotations

import math
from collections.abc import Callable, Hashable, Sequence
from typing import TypeVar

__all__ = [
    "clustered_se",
    "mean_se",
    "quantile",
    "quarters",
    "rank_correlation",
    "rank_correlation_ci",
    "ranks",
    "share_se",
]

T = TypeVar("T")


def mean_se(xs: Sequence[float]) -> tuple[float, float]:
    """Mean and its standard error (sample variance; 0 for a single value)."""
    n = len(xs)
    if n == 0:
        raise ValueError("no observations")
    m = sum(xs) / n
    if n == 1:
        return m, 0.0
    var = sum((x - m) ** 2 for x in xs) / (n - 1)
    return m, math.sqrt(var / n)


def clustered_se(xs: Sequence[float], clusters: Sequence[Hashable]) -> float:
    """Cluster-robust standard error of the mean of ``xs`` (observations in one cluster,
    e.g. one game, may be correlated): ``sqrt(G/(G-1) * sum_g (sum_i (x_i - m))^2) / n``.
    0 with fewer than two clusters."""
    n = len(xs)
    if n == 0 or n != len(clusters):
        raise ValueError("need one cluster per observation")
    m = sum(xs) / n
    resid: dict[Hashable, float] = {}
    for x, c in zip(xs, clusters, strict=True):
        resid[c] = resid.get(c, 0.0) + x - m
    g = len(resid)
    if g < 2:
        return 0.0
    return math.sqrt(g / (g - 1) * sum(r * r for r in resid.values())) / n


def share_se(share: float, n: int) -> float:
    return math.sqrt(share * (1 - share) / n)


def ranks(xs: Sequence[float]) -> list[float]:
    """1-based ranks, ties get their average rank."""
    order = sorted(range(len(xs)), key=lambda i: xs[i])
    out = [0.0] * len(xs)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and xs[order[j + 1]] == xs[order[i]]:
            j += 1
        for k in range(i, j + 1):
            out[order[k]] = (i + j) / 2 + 1
        i = j + 1
    return out


def rank_correlation(xs: Sequence[float], ys: Sequence[float]) -> float:
    """Spearman's rho: the Pearson correlation of the ranks."""
    if len(xs) != len(ys) or len(xs) < 3:
        raise ValueError("need two equal-length sequences of at least 3 values")
    rx, ry = ranks(xs), ranks(ys)
    mx, my = sum(rx) / len(rx), sum(ry) / len(ry)
    cov = sum((a - mx) * (b - my) for a, b in zip(rx, ry, strict=True))
    vx = sum((a - mx) ** 2 for a in rx)
    vy = sum((b - my) ** 2 for b in ry)
    if vx == 0 or vy == 0:
        raise ValueError("a constant sequence has no rank correlation")
    return cov / math.sqrt(vx * vy)


def rank_correlation_ci(rho: float, n: int) -> tuple[float, float]:
    """Approximate 95% interval via Fisher's z with the Fieller variance ``1.06 / (n - 3)``."""
    if n <= 3:
        raise ValueError("need more than 3 pairs")
    z = math.atanh(max(min(rho, 0.999999), -0.999999))
    half = 1.96 * math.sqrt(1.06 / (n - 3))
    return math.tanh(z - half), math.tanh(z + half)


def quarters(items: Sequence[T], key: Callable[[T], float]) -> list[list[T]]:
    """Four groups by ``key``, highest first; sizes differ by at most one."""
    ordered = sorted(items, key=key, reverse=True)
    n = len(ordered)
    cuts = [round(i * n / 4) for i in range(5)]
    return [ordered[cuts[i] : cuts[i + 1]] for i in range(4)]


def quantile(sorted_xs: Sequence[float], q: float) -> float:
    """Linear-interpolated quantile of an ascending sequence (numpy's default)."""
    if not sorted_xs:
        raise ValueError("no observations")
    pos = (len(sorted_xs) - 1) * q
    lo = math.floor(pos)
    hi = min(lo + 1, len(sorted_xs) - 1)
    return sorted_xs[lo] + (sorted_xs[hi] - sorted_xs[lo]) * (pos - lo)
