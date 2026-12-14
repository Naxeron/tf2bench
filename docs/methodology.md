# Methodology

## Why real-time playback and not `timedemo`

`timedemo` renders one frame per recorded game tick as fast as it can. Every frame therefore pays for a full tick of game processing, entity interpolation is disabled, and the engine pins frame time to the tick interval. In real play at 400 FPS on a 66-tick server, only about one frame in six processes a tick. `timedemo` inflates the per-tick simulation share relative to rendering, skewing both average FPS and frame-time lows.

tf2bench plays demos with `playdemo` at normal speed and records every presented frame externally from MangoHud's Vulkan layer, the approach [demoknight](https://github.com/Kenajcrap/demoknight) introduced.

## One launch

Each launch starts one supervised TF2 process with an isolated overlay:

1. **Container.** On Linux, TF2 runs inside the Steam Linux Runtime ("sniper"). tf2bench invokes `SteamLinuxRuntime_sniper/run -- tf.sh -steam ...` directly while Steam is running. For Flatpak Steam, it launches via `steam-runtime-launch-client` against Steam's `LaunchAlongsideSteam` D-Bus service so the game shares Steam's Flatpak sandbox and PID namespace, with `taskset` preserving any restricted CPU affinity. Because the game is a direct child in tf2bench's process group, CPU affinity, environment variables, and signals reach it cleanly.
2. **Search-path overlay & mods.** `-insert_search_path` mounts a throwaway overlay directory ahead of `tf/custom` and base VPKs.
   - When mastercomfig is installed, the overlay writes `cfg/overrides/modules.cfg` (your file plus launch overrides) and appends a marker to `cfg/overrides/game_overrides.cfg`. The game prints `module_levels`, and tf2bench rejects the launch if reported levels differ from what was requested or if `run_game_overrides` did not fire for every playback.
   - Without mastercomfig, FPS benchmarks force `fps_max 0` and `mat_vsync 0` directly via the startup config (still overridable by `--cvar`).
   - Loose `--mod` directories are merged into a single staged directory (left-to-right precedence) to stay under Source's 512-byte command-line limit, and `.vpk` mods are staged with any numbered sibling `_NNN.vpk` archives. Because Source only loads VGUI HUD `.res` files from `custom_mod` (`tf/custom/*`), HUD layout files inside `--mod` are mirrored into a temporary guarded `tf/custom/!00_tf2bench_*` directory.
   - Startup map-preloading launch args (such as casual-pre-loader's `+exec w/config.cfg` or `+map`) are stripped and `cfg/w/config.cfg` is stubbed in the overlay so they cannot race `playdemo` (disabled when `loadtime --keep-preloader` is used).
3. **Custom `-game` targets (`--game-dir`).** When testing an alternate `-game` directory (such as an instrumented `client.so` build), tf2bench mirrors live `tf/` user and video configs into it inside the file guard so HUD/video cvars (`cl_hud_minmode`, `viewmodel_fov_demo`, etc.) stay identical to retail `tf/`, then restores the directory on exit.
4. **File guard.** `config.cfg`, video configs, temporary HUD folders, and (for `loadtime --profile`) `timestamped.log` are snapshotted before launch and restored atomically on exit or signal (`guard.py`). A journal under `~/.local/state/tf2bench` lets the next invocation (or `tf2bench restore`) repair files after `SIGKILL`.

## Passes, fast-seek, and frame capture

Inside an FPS launch, each segment plays the demo once at `4x` speed (`--warmup-scale`, warming shaders, models, and textures; discarded) and then `passes` times at `1x` speed.

Each playback is a hard-linked copy of the demo paired with a generated `.vdm` action file. When `--start-tick` is beyond tick 400, the `.vdm` issues `demo_gototick <start - 300> 0 0` at tick 20 so mid-match windows do not waste time replaying earlier minutes. Exact tick actions emit single-token markers into the console log:

```text
tick start-100   TF2BENCH_PRE_n      tf2bench sends :logging=1; to MangoHud
tick start       TF2BENCH_START_n    measured window opens
tick end         TF2BENCH_END_n      measured window closes; :logging=0; sent 0.3 s later
tick end+100     next playback, or TF2BENCH_DONE
```

Markers are single tokens because the engine writes each `echo` argument separately and can interleave concurrent console output.

MangoHud runs with `no_display`, `log_interval=0`, and `fps_limit=0`, recording one row per presented frame with nanoseconds elapsed since logging began. Anchoring `elapsed` to the monotonic timestamp of `:logging=1;` maps every frame onto tf2bench's clock and cuts `[START, END)`.

Built-in validation checks:
- **Real-time guard:** a pass whose `START..END` wall time differs from its nominal tick span by more than 0.2% is rejected.
- **Clock anchor check:** `LoggingFinished` confirmation bounds anchor slack; slack outside `[-5 ms, 50 ms]` raises a warning.
- **Engine frame-count cross-check:** `developer 1` is enabled after `END` so the engine prints its own `Demo playback finished ... render frames` summary; divergence over 1% from MangoHud's count raises a warning.

### FPS metrics

| Name | Meaning |
| --- | --- |
| `avg_fps` | Frame intervals in the window divided by the wall time they span |
| `low_1pct_fps` | Average frame rate over the slowest 1% of frame intervals |
| `low_0p1pct_fps` | Average frame rate over the slowest 0.1% of frame intervals |
| `frametime_p99_ms` | 99th-percentile frame interval (nearest-rank) |
| `frametime_max_ms` | Longest frame interval in the window |

MangoHud's sampled CPU/GPU load, temperatures, power, and VRAM usage are averaged across the measured window.

## Paired randomized A/B comparisons

Repeatability noise has both within-launch (pass-to-pass) and between-launch components, and long runs can experience thermal or background drift. Because passes within one launch are not independent samples, **a launch is the unit of evidence**:

- `compare` and `loadtime compare` run baseline and candidate in **adjacent pairs**, randomizing which runs first in each pair (`--seed`).
- For FPS metrics (`compare`), each pair computes `ln(candidate / baseline)` on per-launch means, reporting the geometric mean `%` change, standard error, and 95% Student-t confidence interval (`df = pairs - 1`).
- For load times (`loadtime compare`), each pair computes both seconds delta (`candidate - baseline`) and log-ratio `%` delta with 95% Student-t confidence intervals.

## CPU & frame-spike profiling

- **Source VPROF (`--vprof` / `profile`):** schedules `vprof_on`, `vprof_reset`, `vprof_generate_report`, `vprof_generate_report_hierarchy`, and `vprof_off` on separate demo ticks (required because `vprof_*` commands use Source's single-slot `DEFERRED_CON_COMMAND`). Because TF2 can call `MarkFrame()` twice per rendered frame, per-frame averages are normalized against `CEngine::Frame` (or `_Host_RunFrame`) call counts.
- **Instrumented `client.so` trace (`--client-trace`):** uses the [`tf2bench-prof` branch of `Naxeron/source-sdk-2013`](https://github.com/Naxeron/source-sdk-2013/tree/tf2bench-prof) (zero overhead when inactive — gated by a single boolean). At `START` / `END`, tf2bench invokes `tf2bench_trace_start` / `tf2bench_trace_stop` to collect 23 per-frame client stage timings (`.csv.gz`), per-HUD-panel self paint times (`.hud.csv`), per-particle-effect update/sim times (`.particles.csv`), per-model `SetupBones` (with rebuild counts and bone masks) + `DrawModel` times (`.models.csv`), and per-entity-class `ClientThink` / `Simulate` / `OnDataChanged` times (`.entities.csv`). Because both MangoHud and `client.so` use `CLOCK_MONOTONIC`, tf2bench estimates the median `View_Render -> vkQueuePresentKHR` present lag and correlates MangoHud's slowest frame-time spikes back to the exact `demo_tick` and client subsystem.
- **Linux `perf` (`--perf`):** attaches `perf record -e cycles:u -F 997 -g --call-graph fp` to the game PID between `START` and `END` and writes `perf report --stdio` hotspots.

## Startup & demo load times (`loadtime`)

`loadtime` skips MangoHud and plays each demo for only 20 ticks (~0.3 s), watching console landmarks:

- **Container -> engine:** launch start to first engine stderr banner (`SDL video target` / `Using shader api` / `DXVK:` / `SteamAPI_Init`).
- **Startup -> exec:** launch start to `TF2BENCH_EXEC` (frame 1 `Cbuf_Execute()`).
- **Menu settle:** `TF2BENCH_EXEC` to `TF2BENCH_MENU` (after `wait N` frames so main menu / `vguipreload` / preloader settle).
- **Cold / warm / cross-map demo loads:** `TF2BENCH_LOAD_k` through `"Playing demo from ..."` (disconnect + demo open), `"Redownloading all lightmaps"` (first rendered frame), and `TF2BENCH_READY_k` (tick 1).
- **`--profile` (`-profile`):** captures Source's `timestamped.log` (`COM_TimestampedLog`, 0.1 ms precision) and decomposes startup and each demo load into engine phases, per-load deltas of cumulative sound/model counters, `info.vdf` scans, VMT misses (including doubled-path misses), and — when paired with `--game-dir auto` against the [`tf2bench-prof`](https://github.com/Naxeron/source-sdk-2013/tree/tf2bench-prof) `client.so` — granular `TF2BENCH_CLIENT:` phases inside `ClientDLL_Init`, `PostInit`, `LevelInitPreEntity`, and `LevelInitPostEntity`.

Note that `-insert_search_path` adds a small constant search-path stall (~0.66 s on Linux) on every managed launch; paired A/B comparisons cancel it out.

## Limits

- A POV demo has no client prediction or live networking, and reflects one map and fight. Pass your own demos and tick windows to cover the scenarios you care about.
- Real-time playback takes the demo's real duration per pass (plus startup and warm-up).
- `--mute` uses `SDL_AUDIODRIVER=dummy` on Linux so the engine still mixes audio. On Windows (stub), fallback is `volume 0`, which may skip audio mixing work.
- MangoHud frame capture requires `-vulkan` on Linux.
