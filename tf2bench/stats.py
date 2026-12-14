"""Numbers derived from frame timestamps, repeated-run summaries, and paired A/B statistics."""

from __future__ import annotations

import math
import statistics
from bisect import bisect_left
from typing import Sequence

from .errors import MeasurementError


def cut_window(timestamps: Sequence[float], start: float, end: float) -> Sequence[float]:
    """Frames presented in ``[start, end)``; ``timestamps`` must be ascending."""
    return timestamps[bisect_left(timestamps, start):bisect_left(timestamps, end)]


def percentile(sorted_values: Sequence[float], fraction: float) -> float:
    """Nearest-rank percentile of an ascending sequence."""
    if not sorted_values:
        raise ValueError("percentile of an empty sequence")
    rank = max(1, math.ceil(fraction * len(sorted_values)))
    return sorted_values[min(rank, len(sorted_values)) - 1]


def window_metrics(timestamps: Sequence[float]) -> dict[str, float]:
    """Frame-rate and frame-time figures for one measured window.

    ``avg_fps`` is frame intervals divided by the time they span. The "low" figures are the
    average frame rate over the slowest 1% and 0.1% of frames, which is what a player feels
    as stutter; they are far noisier than the average.
    """
    if len(timestamps) < 100:
        raise MeasurementError(f"Only {len(timestamps)} frames were captured in the measured window")
    intervals = sorted(b - a for a, b in zip(timestamps, timestamps[1:]))
    if intervals[0] < 0:
        raise MeasurementError("Frame timestamps are not in ascending order")
    span = timestamps[-1] - timestamps[0]
    if span <= 0:
        raise MeasurementError("Frame timestamps span zero time")
    count = len(intervals)

    def slowest_mean(fraction: float) -> float:
        take = max(1, round(count * fraction))
        return sum(intervals[-take:]) / take

    return {
        "frames": float(count),
        "seconds": span,
        "avg_fps": count / span,
        "low_1pct_fps": 1.0 / slowest_mean(0.01),
        "low_0p1pct_fps": 1.0 / slowest_mean(0.001),
        "frametime_p50_ms": percentile(intervals, 0.50) * 1000.0,
        "frametime_p99_ms": percentile(intervals, 0.99) * 1000.0,
        "frametime_max_ms": intervals[-1] * 1000.0,
    }


def mean_finite(values: Sequence[float]) -> float | None:
    finite = [v for v in values if isinstance(v, (int, float)) and math.isfinite(v)]
    return sum(finite) / len(finite) if finite else None


def summarize(values: Sequence[float]) -> dict[str, float | int | None]:
    """Mean, spread and range of repeated measurements of one quantity."""
    values = list(values)
    if not values:
        return {"n": 0, "mean": None, "median": None, "stdev": None, "cv_pct": None, "min": None, "max": None}
    mean = statistics.fmean(values)
    stdev = statistics.stdev(values) if len(values) > 1 else None
    return {
        "n": len(values),
        "mean": mean,
        "median": statistics.median(values),
        "stdev": stdev,
        "cv_pct": (100.0 * stdev / abs(mean)) if stdev is not None and mean else None,
        "min": min(values),
        "max": max(values),
    }


def _beta_continued_fraction(a: float, b: float, x: float) -> float:
    """Lentz's method for the continued fraction of the incomplete beta function."""
    tiny = 1e-300
    qab, qap, qam = a + b, a + 1.0, a - 1.0
    c, d = 1.0, 1.0 - qab * x / qap
    if abs(d) < tiny:
        d = tiny
    d = 1.0 / d
    h = d
    for m in range(1, 400):
        m2 = 2 * m
        for numerator in (
            m * (b - m) * x / ((qam + m2) * (a + m2)),
            -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2)),
        ):
            d = 1.0 + numerator * d
            if abs(d) < tiny:
                d = tiny
            c = 1.0 + numerator / c
            if abs(c) < tiny:
                c = tiny
            d = 1.0 / d
            delta = d * c
            h *= delta
        if abs(delta - 1.0) < 1e-15:
            break
    return h


def betainc(a: float, b: float, x: float) -> float:
    """Regularized incomplete beta function I_x(a, b)."""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    front = math.exp(math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b) + a * math.log(x) + b * math.log1p(-x))
    if x < (a + 1.0) / (a + b + 2.0):
        return front * _beta_continued_fraction(a, b, x) / a
    return 1.0 - front * _beta_continued_fraction(b, a, 1.0 - x) / b


def t_sf(t: float, df: float) -> float:
    """P(T > t) for Student's t with ``df`` degrees of freedom."""
    if df <= 0:
        raise ValueError("degrees of freedom must be positive")
    tail = 0.5 * betainc(df / 2.0, 0.5, df / (df + t * t))
    return tail if t >= 0 else 1.0 - tail


def t_cdf(t: float, df: float) -> float:
    return 1.0 - t_sf(t, df)


def t_ppf(p: float, df: float) -> float:
    """Quantile of Student's t: the value with ``p`` of the distribution below it."""
    if not 0.0 < p < 1.0:
        raise ValueError("p must be strictly between 0 and 1")
    if p < 0.5:
        return -t_ppf(1.0 - p, df)
    low, high = 0.0, 1.0
    while t_cdf(high, df) < p:
        high *= 2.0
        if high > 1e12:
            return high
    for _ in range(200):
        mid = 0.5 * (low + high)
        if t_cdf(mid, df) < p:
            low = mid
        else:
            high = mid
        if high - low < 1e-12 * max(1.0, high):
            break
    return 0.5 * (low + high)


def paired_ratio(base_vals: Sequence[float], cand_vals: Sequence[float]) -> dict[str, float | int | None]:
    """Paired log-ratio summary: positive ``pct`` means candidate is higher than baseline."""
    ratios = [
        math.log(c / b)
        for b, c in zip(base_vals, cand_vals)
        if math.isfinite(b) and math.isfinite(c) and b > 0 and c > 0
    ]
    n = len(ratios)
    if n == 0:
        return {"n": 0, "pct": None, "se_pct": None, "ci95_low_pct": None, "ci95_high_pct": None}
    mean_log = statistics.fmean(ratios)
    pct = (math.exp(mean_log) - 1.0) * 100.0
    if n < 2:
        return {"n": n, "pct": pct, "se_pct": None, "ci95_low_pct": None, "ci95_high_pct": None}
    se_log = math.sqrt(statistics.variance(ratios) / n)
    t_crit = t_ppf(0.975, n - 1)
    return {
        "n": n,
        "pct": pct,
        "se_pct": se_log * 100.0,
        "ci95_low_pct": (math.exp(mean_log - t_crit * se_log) - 1.0) * 100.0,
        "ci95_high_pct": (math.exp(mean_log + t_crit * se_log) - 1.0) * 100.0,
    }


def paired_delta(base_vals: Sequence[float], cand_vals: Sequence[float]) -> dict[str, float | int | None]:
    """Paired seconds delta (cand - base) and log-ratio % delta (negative = candidate faster)."""
    pairs = [(b, c) for b, c in zip(base_vals, cand_vals) if math.isfinite(b) and math.isfinite(c)]
    n = len(pairs)
    if n == 0:
        return {
            "n": 0, "delta_s": None, "se_s": None, "ci95_low_s": None, "ci95_high_s": None,
            "pct": None, "ci95_low_pct": None, "ci95_high_pct": None,
        }
    diffs = [c - b for b, c in pairs]
    mean_s = statistics.fmean(diffs)
    pos_ratios = [math.log(c / b) for b, c in pairs if b > 0 and c > 0]
    pct = (math.exp(statistics.fmean(pos_ratios)) - 1.0) * 100.0 if len(pos_ratios) == n else None
    if n < 2:
        return {
            "n": n, "delta_s": mean_s, "se_s": None, "ci95_low_s": None, "ci95_high_s": None,
            "pct": pct, "ci95_low_pct": None, "ci95_high_pct": None,
        }
    se_s = math.sqrt(statistics.variance(diffs) / n)
    t_crit = t_ppf(0.975, n - 1)
    ci_low_pct = ci_high_pct = None
    if len(pos_ratios) == n:
        mean_log = statistics.fmean(pos_ratios)
        se_log = math.sqrt(statistics.variance(pos_ratios) / n)
        ci_low_pct = (math.exp(mean_log - t_crit * se_log) - 1.0) * 100.0
        ci_high_pct = (math.exp(mean_log + t_crit * se_log) - 1.0) * 100.0
    return {
        "n": n,
        "delta_s": mean_s,
        "se_s": se_s,
        "ci95_low_s": mean_s - t_crit * se_s,
        "ci95_high_s": mean_s + t_crit * se_s,
        "pct": pct,
        "ci95_low_pct": ci_low_pct,
        "ci95_high_pct": ci_high_pct,
    }
