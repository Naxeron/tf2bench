# Using tf2bench from other tools

## The contract

```sh
tf2bench run --json [options]
```

- **stdout** carries exactly one JSON object and nothing else.
- **stderr** carries progress and diagnostics.
- **Exit status:** `0` every launch produced data, `1` a launch failed or produced data that
  could not be trusted, `2` the request or the machine was not ready and nothing ran, `130`
  interrupted.
- **Processes:** the game runs as a child in tf2bench's own process group, so CPU affinity,
  environment and resource limits set by the caller reach it, and a supervisor that signals
  the group reaches it too. tf2bench stops the game and waits for it before it returns; on
  `SIGINT` or `SIGTERM` it does the same and restores your files, normally within two seconds.
- **Cleanup:** if tf2bench itself is killed with `SIGKILL`, the next invocation stops any
  leftover benchmark game and restores the files (`tf2bench restore` does only that).

## Output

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
    "per_launch_avg_fps": [392.6],
    "telemetry": {"cpu_load": 18.5, "gpu_load": 77.0, "gpu_power": 79.0},
    "warnings": [], "errors": []
  }
}
```

Each metric is the mean over launches of that launch's mean over its measured passes. Values
are always finite numbers; a metric that could not be measured is absent, never zero. The
names and meanings are stable: if a definition ever changes, the name changes with it.
Definitions are in [methodology.md](methodology.md#metrics).

## schedbench

The object above is schedbench's JSON metric protocol, so a command workload needs no parser
configuration:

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

- One invocation is one game launch: about 20 s of startup, a 20 s warm-up and 82 s per
  measured pass with the default demo. Keep `timeout` well above that.
- schedbench sets CPU affinity before it runs the command; the game inherits it. The Steam
  client itself is not affected.
- Run schedbench from a directory where `python3 -m tf2bench` resolves (this checkout, or an
  environment where tf2bench is installed).
- The frame-time lows (`low_1pct_fps`, `frametime_p99_ms`) are the metrics most sensitive to
  scheduling; they are also several times noisier than `avg_fps`, so use enough repetitions.
- Steam must already be running under the same user, and Team Fortress 2 must not be.

## Python

```python
from pathlib import Path
from tf2bench import bench, protocol

ctx = bench.Context.discover()                     # Steam, the game, mastercomfig, your settings
spec = bench.BenchSpec(
    demo=Path("demos/sbmrk24.dem"),
    segments=(bench.Segment(overrides={"shadows": "ultra", "fpscap": "unlimited", "vsync": "off"}, passes=2),),
    mute=True,
)
result = bench.run_benchmark(ctx, spec, Path("results/my-run"), launches=1)
for launch in result.launches:
    for measured in launch.passes:
        print(measured.metrics["avg_fps"], measured.metrics["low_1pct_fps"])
print(protocol.metric_object(result, ctx)["metrics"])
```

`run_launch` raises `tf2bench.errors.ConfigError` before starting anything when the machine is
not ready. A launch that ran but cannot be trusted comes back with `ok=False` and the reason in
`error`; its data is not used.

A launch can hold several `Segment`s. The first is applied at startup, later ones in the main
menu between playbacks, each with its own warm-up. The optimizer does not use this (it starts
a new game for every configuration), and settings that only take effect at startup would not
be measured correctly by it.
