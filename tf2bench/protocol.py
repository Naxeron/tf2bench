"""Machine-readable results in the metric protocol schedbench's ``json`` parser reads.

One JSON object on stdout::

    {"metrics": {"avg_fps": {"value": 398.4, "unit": "fps", "direction": "higher"}, ...},
     "details": {...}}

Values are finite numbers; a metric that could not be measured is left out, never zeroed.
The names and meanings below are a stable contract: change a meaning, change the name.
"""

from __future__ import annotations

import math

from . import __version__
from .bench import BenchResult, Context

# name -> (unit, direction)
METRICS = {
    "avg_fps": ("fps", "higher"),
    "low_1pct_fps": ("fps", "higher"),
    "low_0p1pct_fps": ("fps", "higher"),
    "frametime_p99_ms": ("ms", "lower"),
    "frametime_max_ms": ("ms", "lower"),
}


def metric_object(result: BenchResult, ctx: Context | None = None) -> dict:
    """Build the protocol object: each metric is the mean of per-launch means."""
    metrics = {}
    for name, (unit, direction) in METRICS.items():
        values = result.launch_means(name)
        if values:
            value = sum(values) / len(values)
            if math.isfinite(value):
                metrics[name] = {"value": value, "unit": unit, "direction": direction}
    good = result.good
    details: dict = {
        "tool": f"tf2bench {__version__}",
        "method": "real-time demo playback, MangoHud frame log",
        "demo": result.spec.demo.name,
        "launches": len(result.launches),
        "launches_ok": len(good),
        "passes_per_launch": result.spec.total_passes,
        "overrides": dict(result.spec.segments[0].overrides),
        "cvars": dict(result.spec.segments[0].cvars),
        "mods": [str(m) for m in result.spec.mods],
        "vprof": result.spec.vprof,
        "game_dir": str(result.spec.game_dir) if result.spec.game_dir is not None else None,
        "client_trace": result.spec.client_trace,
        "perf": result.spec.perf,
        "per_launch_avg_fps": result.launch_means("avg_fps"),
        "telemetry": {k: v for k, v in result.telemetry().items() if v is not None},
        "warnings": [w for lr in result.launches for w in lr.warnings],
        "errors": [lr.error for lr in result.launches if lr.error],
        "out_dir": result.out_dir,
    }
    if ctx is not None:
        details.update(game_build=ctx.inst.build_id, mastercomfig=ctx.comfig.version if ctx.comfig else None)
    return {"metrics": metrics, "details": details}
