"""Numbers derived from frame timestamps, and small summaries of repeated measurements."""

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
