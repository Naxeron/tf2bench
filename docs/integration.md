# Using tf2bench from other tools

## CLI JSON contract

```sh
tf2bench run --json [options]
tf2bench loadtime run --json [options]
```

- **stdout** carries exactly one JSON object and nothing else.
- **stderr** carries progress and diagnostics.
- **Exit status:** `0` every launch produced data, `1` a launch failed or produced untrustworthy data, `2` invalid request or machine not ready (nothing ran), `130` interrupted (`SIGINT` / `SIGTERM`).
- **Processes:** the game runs as a child in tf2bench's process group, so CPU affinity, environment variables, and resource limits set by the caller reach it, and signaling the process group stops the game too. On `SIGINT`/`SIGTERM`, tf2bench stops the game and restores guarded files before exiting.
- **Crash cleanup:** after `SIGKILL`, the next tf2bench invocation kills any leftover benchmark game and restores guarded files (`tf2bench restore` does only that).

`tf2bench compare --json` and `tf2bench loadtime compare --json` follow the same stdout/stderr and exit-code contract, printing their `compare.json` payload on stdout.

## `run --json` output

```json
{
  "metrics": {
    "avg_fps":          {"value": 392.6, "unit": "fps", "direction": "higher"},
    "low_1pct_fps":     {"value": 185.9, "unit": "fps", "direction": "higher"},
    "low_0p1pct_fps":   {"value": 141.2, "unit": "fps", "direction": "higher"},
    "frametime_p99_ms": {"value": 4.71,  "unit": "ms",  "direction": "lower"},
    "frametime_max_ms": {"value": 12.9,  "unit": "ms",  "direction": "lower"}
  },
  "details": {
    "tool": "tf2bench 0.1.0",
    "method": "real-time demo playback, MangoHud frame log",
    "demo": "sbmrk24.dem",
    "launches": 1, "launches_ok": 1, "passes_per_launch": 2,
    "overrides": {"fpscap": "unlimited", "vsync": "off"},
    "cvars": {},
    "mods": [],
    "vprof": false,
    "game_dir": null,
    "client_trace": false,
    "perf": false,
    "per_launch_avg_fps": [392.6],
    "telemetry": {"cpu_load": 18.5, "gpu_load": 77.0, "gpu_power": 79.0},
    "warnings": [], "errors": [],
    "out_dir": "/path/to/results/run-...",
    "game_build": "12345678",
    "mastercomfig": "9.100.1"
  }
}
```

Each metric is the mean over launches of that launch's mean over measured passes. Values are always finite numbers; an unmeasured metric is omitted, never zeroed. `mastercomfig` is `null` when running vanilla TF2 without mastercomfig. Definitions are in [methodology.md](methodology.md#fps-metrics).

`loadtime run --json` uses the same `{metrics, details}` envelope with `"unit": "s"` and `"direction": "lower"` for startup and load-time metrics (`container_s`, `startup_exec_s`, `menu_settle_s`, `startup_total_s`, `cold_load_s`, `warm_reload_s`, `cross_map_load_s`, etc.).

## schedbench

The `run --json` and `loadtime run --json` objects match [schedbench](https://github.com/Naxeron/schedbench)'s `json` metric protocol directly:

```toml
[[workloads]]
name = "tf2-sbmrk24"
kind = "command"
command = ["/absolute/path/to/python3", "-m", "tf2bench", "run", "--json", "--mute",
           "--passes", "2", "--demo", "/absolute/path/to/sbmrk24.dem", "--out", "{work_dir}/tf2bench"]
parser = "json"
timeout = 900.0
optional = true
```

Notes for scheduler comparisons:

- One invocation is one game launch (~20 s startup, ~20 s warm-up, and ~82 s per measured pass for `sbmrk24.dem`). Keep `timeout` well above that.
- schedbench sets CPU affinity before running the command; tf2bench preserves it (including inside Flatpak Steam's Sniper subsandbox via `taskset`). Steam itself is unaffected.
- Frame-time lows (`low_1pct_fps`, `frametime_p99_ms`) are most sensitive to scheduling and noisier than `avg_fps`; use enough repetitions.
- Steam must already be running under the same user, and TF2 must not be running.

## Python API

### Single benchmark

```python
from pathlib import Path
from tf2bench import bench, protocol

ctx = bench.Context.discover()   # Steam, TF2, optional mastercomfig, launch options
spec = bench.BenchSpec(
    demo=Path("demos/sbmrk24.dem"),
    segments=(bench.Segment(cvars={"r_occlusion": "0"}, passes=2),),
    mods=(Path("/path/to/mod"),),
    mute=True,
)
result = bench.run_benchmark(ctx, spec, Path("results/my-run"), launches=1)
for launch in result.launches:
    for measured in launch.passes:
        print(measured.metrics["avg_fps"], measured.metrics["low_1pct_fps"])
print(protocol.metric_object(result, ctx)["metrics"])
```

### Paired A/B comparison

```python
from pathlib import Path
from tf2bench import bench

ctx = bench.Context.discover()
base = bench.BenchSpec(demo=Path("demos/sbmrk24.dem"), segments=(bench.Segment(passes=2),), mute=True)
cand = bench.BenchSpec(
    demo=Path("demos/sbmrk24.dem"),
    segments=(bench.Segment(cvars={"r_occlusion": "0"}, passes=2),),
    mute=True,
)
payload = bench.compare_benchmarks(ctx, base, cand, Path("results/my-compare"), pairs=3)
print(bench.format_compare_table(payload))
```

`run_launch` raises `tf2bench.errors.ConfigError` before starting anything when the request or machine state is invalid. A launch that started but produced untrustworthy data returns `LaunchResult(ok=False, error=...)`.

A launch can also hold multiple `Segment`s: the first applies at startup and later segments apply in the main menu between demo playbacks, each with its own warm-up. Prefer separate launches (as `compare_benchmarks` does) whenever a setting requires a full restart to take effect cleanly.
