# tf2bench

Automated, repeatable benchmarking and profiling for Team Fortress 2:

- **Real-time FPS & frame-time benchmarks (`run`)** — plays demos at normal speed and records every presented frame externally via MangoHud (average FPS, 1% / 0.1% lows, p99 / max frame time, and CPU/GPU telemetry), rather than using `timedemo` (see [methodology](docs/methodology.md)).
- **Paired randomized A/B comparisons (`compare`)** — tests mods, HUDs, console variables, launch options, mastercomfig modules, or custom `client.so` builds in randomized adjacent launch pairs with 95% Student-t confidence intervals.
- **CPU & frame-spike profiling (`profile`)** — captures Source `vprof` breakdowns, instrumented `client.so` stage/HUD/particle/model/entity traces (`--client-trace`) correlated to MangoHud frame-time spikes, and Linux `perf` hotspots, plus `--diff` between runs.
- **Startup & map load-time benchmarks (`loadtime`)** — measures engine startup, cold/warm/cross-map demo loads, paired A/B load-time comparisons, and sub-millisecond `COM_TimestampedLog` (`-profile`) phase breakdowns.

Linux with the native TF2 client (`-vulkan`) is the tested platform, supporting both native and Flatpak Steam (`com.valvesoftware.Steam`). Windows code paths exist as untested stubs. Python 3.11+, standard library only. Needs Steam running and [MangoHud](https://github.com/flightlessmango/MangoHud) installed for FPS benchmarks (or the Flatpak Vulkan layer `org.freedesktop.Platform.VulkanLayer.MangoHud` matching Steam's runtime branch). [mastercomfig](https://comfig.app) is optional: detected automatically when installed (`--set` and `modules`), while vanilla TF2 works out of the box with `--cvar` and `--mod`.

## Start here

From this checkout (or as `tf2bench` after `pip install .`):

```sh
python3 -m tf2bench doctor             # check Steam, TF2, runtime, MangoHud, and default demo
python3 -m tf2bench run --mute         # benchmark your current settings (about 4 minutes)
```

`run` starts the game, plays the benchmark demo once quickly as a warm-up and then twice at normal speed, prints average FPS and frame-time lows per pass, and closes the game. The game takes over the screen while it runs.

The default demo is shounic's 24-player `sbmrk24.dem`, used by [mastercomfig's benchmark guide](https://docs.comfig.app/latest/benchmarks/). Put it in `demos/`, or pass any demo with `--demo` (or `TF2BENCH_DEMO`).

## Common workflows

### FPS & frame-time benchmarks

```sh
python3 -m tf2bench run --mute --launches 3 --passes 2               # repeat for launch-to-launch spread
python3 -m tf2bench run --mute --cvar mat_queue_mode=2               # test console variables
python3 -m tf2bench run --mute --mod /path/to/mod                    # test a mod directory or .vpk
python3 -m tf2bench run --mute --set shadows=ultra --set lod=low     # test mastercomfig modules (if installed)
python3 -m tf2bench run --mute --start-tick 2000 --end-tick 4000     # fast-seek to a mid-demo fight window
python3 -m tf2bench demo info demos/sbmrk24.dem                      # inspect map, length, default window
python3 -m tf2bench modules                                          # list installed mastercomfig modules
```

### Paired A/B comparisons

```sh
python3 -m tf2bench compare --pairs 3 --mute --mod /path/to/mod
python3 -m tf2bench compare --pairs 3 --mute --base-cvar r_occlusion=1 --cvar r_occlusion=0
python3 -m tf2bench compare --pairs 3 --mute --base-launch-options "-vulkan -novid" \
    --launch-options "-vulkan -novid -particles 1"
python3 -m tf2bench compare --pairs 2 --mute --vprof --mod /path/to/mod   # also diffs VPROF scopes
```

Each pair runs baseline and candidate in randomized order as separate game launches, reporting per-pair FPS and paired log-ratio deltas with 95% confidence intervals (saved to `compare.json` and `compare.md`).

### CPU & frame-spike profiling

```sh
python3 -m tf2bench profile --mute                                   # Source VPROF CPU breakdown
python3 -m tf2bench profile --mute --mod /path/to/mod                # profile a mod overlay
python3 -m tf2bench profile --mute --client-trace --no-vprof         # instrumented client.so trace + spike correlation
python3 -m tf2bench profile --mute --perf --no-vprof                 # Linux perf cycles:u hotspot capture
python3 -m tf2bench profile --diff results/base results/cand         # diff VPROF and/or client_trace runs
```

### Startup and demo load times

```sh
python3 -m tf2bench loadtime run --demo swift.dem --mute                    # startup + cold + warm reload (~25 s)
python3 -m tf2bench loadtime run --demo swift.dem --demo suijin.dem --mute  # also measures cross-map load
python3 -m tf2bench loadtime run --demo swift.dem --mute --profile          # sub-ms COM_TimestampedLog breakdown
python3 -m tf2bench loadtime run --startup-only --keep-preloader --mute     # daily startup incl. preloader
python3 -m tf2bench loadtime compare --demo swift.dem --pairs 3 --mute --cvar mod_dynamicunloadtex=0
python3 -m tf2bench loadtime inspect results/loadtime-...                   # summarize a saved timestamped.log
python3 -m tf2bench loadtime diff results/base results/cand                 # phase-by-phase timelog diff
```

`loadtime` does not require MangoHud and stops each demo at tick 20 (~0.3 s). With `--profile`, `-profile` captures Source's `timestamped.log` into the run directory and restores the game folder via the file guard.

### Instrumented `client.so` profiling (`source-sdk-2013` fork)

For deeper profiling beyond stock Source VPROF, tf2bench integrates with the [`tf2bench-prof` branch of `Naxeron/source-sdk-2013`](https://github.com/Naxeron/source-sdk-2013/tree/tf2bench-prof), an instrumented TF2 `client.so` build with zero overhead when tracing is inactive. It unlocks:

- **Per-frame client stage breakdown (`--client-trace`)** — 23 main-thread stages (`View_Render`, `OnRenderStart`, `InterpolateServerEntities`, `SimulateEntities`, `ClientThinks`, `ParticleMgr::Simulate`, `BuildWorldLists`, `BuildRenderableLists`, `DrawWorld`, `DrawOpaqueRenderables`, `VGui_DrawHud`, `NetUpdate`, `SetupBones`, `DrawModel`, etc.) on `CLOCK_MONOTONIC` tagged with exact `demo_tick`.
- **MangoHud frame-spike correlation** — matches MangoHud's slowest presented frames (1% / 0.1% lows, `max_ms`) back to the exact `demo_tick` and client subsystem that caused them, separating client CPU spikes from engine/GPU stalls.
- **Subsystem attribution** — per-HUD-panel self paint cost (`Panel::PaintTraverse`), per-particle-effect update/simulate cost, per-model `SetupBones` (including rebuild counts and bone masks) + `DrawModel` cost, and per-entity-class `ClientThink` / `Simulate` / `OnDataChanged` cost (toggleable via `--cvar tf2bench_trace_{hud,particles,models,entities}=0`).
- **Granular client startup & map-load phases (`loadtime --game-dir auto --profile`)** — emits `TF2BENCH_CLIENT:` `COM_TimestampedLog` markers inside `ClientDLL_Init`, `PostInit`, `LevelInitPreEntity`, and `LevelInitPostEntity` (`ParticleMgr`, `VGui_Startup`, `gHUD`, `IGameSystems`, `ReloadPCFs`, `MapPCFs`, `ItemSchema`), automatically parsed and diffed by `loadtime`.

To build it alongside this checkout (requires `bwrap`; downloads the SteamRT sniper SDK sysroot on first run):

```sh
git clone -b tf2bench-prof https://github.com/Naxeron/source-sdk-2013.git ../source-sdk-2013
../source-sdk-2013/src/build_tf2bench_prof.sh
```

`tf2bench` auto-discovers `../source-sdk-2013/game/tf2bench_prof/tf` (or set `TF2BENCH_PROF_GAME_DIR` / pass `--game-dir PATH`), and `tf2bench doctor` confirms when it is detected:

```sh
python3 -m tf2bench profile --client-trace --no-vprof --mute
python3 -m tf2bench compare --pairs 2 --client-trace --mute --mod /path/to/mod
python3 -m tf2bench loadtime run --demo swift.dem --game-dir auto --profile --mute
```

For steady results, close browsers, chat clients, and background CPU/GPU workloads, and leave the machine alone while benchmarks run.

## What it does to your files

- Your configs (`modules.cfg`, `autoexec.cfg`, `tf/custom/*`) are never edited. Each launch gets a throwaway search-path overlay (`-insert_search_path`) carrying that launch's settings and staged `--mod` directories/VPKs.
- VGUI HUD `.res` files from `--mod` are mirrored into a temporary `tf/custom/!00_tf2bench_*` directory and removed after the launch.
- When `--game-dir` points to an alternate `-game` directory (such as an instrumented `client.so` build), your live `tf/` user and video configs are mirrored into it inside the file guard and restored on exit.
- The game rewrites `tf/cfg/config.cfg` and video configs while running (and `timestamped.log` with `loadtime --profile`). tf2bench snapshots them beforehand and restores them afterwards, including on `Ctrl-C` / `SIGTERM`. After a hard kill (`SIGKILL`), the next invocation repairs them automatically, or run `python3 -m tf2bench restore`.
- Benchmark launches add `-insecure` (VAC off; only demos are played) on top of your Steam launch options and neutralize map-preloading launch args (such as casual-pre-loader's `+exec w/config.cfg`) so they cannot race `playdemo` (unless `--keep-preloader` is passed to `loadtime`).

## Use it from other tools

`tf2bench run --json` and `tf2bench loadtime run --json` print one JSON object on stdout in the metric protocol that [schedbench](https://github.com/Naxeron/schedbench) reads. See [docs/integration.md](docs/integration.md) for the JSON contracts, a schedbench workload example, and the Python API.

## Documentation

- [docs/configuration.md](docs/configuration.md): commands, flags, artifacts, and environment variables
- [docs/methodology.md](docs/methodology.md): measurement pipeline, A/B statistics, profiling modes, and limits
- [docs/integration.md](docs/integration.md): JSON contracts, schedbench integration, and Python API

## Development

```sh
python3 -m unittest discover -s tests -v
```

Everything in the test suite runs offline using fixtures and mocks; no test starts Team Fortress 2.
