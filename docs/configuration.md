# Commands and configuration

Run commands as `python3 -m tf2bench <command>` from the checkout, or as `tf2bench <command>` after `pip install .`.

## Commands

| Command | What it does |
| --- | --- |
| `doctor` | Checks Steam, TF2, the Sniper container runtime, MangoHud, optional mastercomfig, optional `tf2bench_prof`, and the default demo; repairs files left by an interrupted run. Exit status `2` when something required is missing. |
| `demo info [PATH]` | Prints a demo's map, POV/SourceTV type, protocol, tick length, and default measured window. |
| `modules` | Lists installed mastercomfig modules, your effective levels, and available levels (requires mastercomfig). |
| `run` | Benchmarks one configuration in real-time demo playback (`--mod`, `--cvar`, `--set`, `--vprof`, `--client-trace`, `--perf`, `--json`). |
| `compare` | Paired randomized A/B FPS benchmark of baseline vs candidate with 95% confidence intervals. |
| `profile` | Runs a single-pass CPU/frame profiler (VPROF, `--client-trace`, `--perf`), or diffs two saved profiles (`--diff`). |
| `loadtime run` | Measures engine startup and cold/warm/cross-map demo load times (with optional `-profile` breakdown). |
| `loadtime compare` | Paired randomized A/B test of startup and demo load times. |
| `loadtime inspect PATH` | Parses and summarizes a saved `timestamped.log`, `timelog.json`, or loadtime run directory. |
| `loadtime diff BASE CAND` | Phase-by-phase delta between two saved `timestamped.log` captures or loadtime run directories. |
| `restore` | Stops leftover benchmark game processes and restores files/temp overlays left by an interrupted run. |

---

## `run`

| Option | Default | Meaning |
| --- | --- | --- |
| `--demo PATH` | `demos/sbmrk24.dem` | Demo to play. `TF2BENCH_DEMO` also sets the default. |
| `--start-tick N`, `--end-tick N` | 200, near the end | Measured window in demo ticks. When `--start-tick` is beyond tick 400, `demo_gototick` fast-seeks to 300 ticks before the window. |
| `--warmup-scale X` | `4` | `demo_timescale` of the discarded warm-up playback; `0` skips warm-up. |
| `--passes K` | `2` | Measured real-time playbacks per launch. |
| `--launches N` | `1` | Separate game launches. |
| `--set MODULE=LEVEL` | | mastercomfig module override (requires mastercomfig); repeatable. |
| `--cvar NAME=VALUE` | | Console variable applied at startup (after mastercomfig if installed); repeatable. |
| `--mod PATH` | | Mod directory or `.vpk` mounted ahead of `tf/custom` and base VPKs; repeatable. VGUI HUD `.res` files are mirrored into a guarded `tf/custom/!00_tf2bench_*` folder. |
| `--mute` | off | Silence the game via `SDL_AUDIODRIVER=dummy` (engine still mixes audio). |
| `--launch-options "..."` | from Steam | Replace your Steam launch options (supports `VAR=VAL %command% ...`) for this run. |
| `--extra-args "..."` | | Extra game arguments appended to the command line (use `--extra-args=-flag` for leading dashes). |
| `--env NAME=VALUE` | | Environment variable for the game process; repeatable. |
| `--vprof` | off | Capture Source engine `vprof` CPU breakdown (`vprof_pN.txt` / `vprof_pN.json`). Adds slight overhead; leave off for clean FPS runs. |
| `--game-dir PATH` | | Alternate `-game` directory (must be named `tf` with `gameinfo.txt` and `bin/linux64/client.so`), or `auto` to locate a built [`tf2bench-prof`](https://github.com/Naxeron/source-sdk-2013/tree/tf2bench-prof) target. Live `tf/` configs are mirrored into it inside the file guard. |
| `--client-trace` | off | Capture per-frame stage, HUD, particle, model, and entity CSV traces from the instrumented [`source-sdk-2013` (`tf2bench-prof`)](https://github.com/Naxeron/source-sdk-2013/tree/tf2bench-prof) `client.so` and correlate MangoHud spikes (implies `--game-dir auto`). Individual breakdown CSVs can be toggled with `--cvar tf2bench_trace_{hud,particles,models,entities}=0`. |
| `--perf` | off | Record Linux `perf record -e cycles:u -F 997 -g` samples during each measured pass window. |
| `--json` | off | Print only the schedbench-compatible metric object on stdout ([integration.md](integration.md)). |
| `--out DIR` | `results/run-<time>` | Output directory for run artifacts. |

For FPS benchmarks (`run`, `profile`, `compare`), FPS caps and VSync are forced off (`fpscap=unlimited` / `vsync=off` when mastercomfig is installed; `fps_max 0` / `mat_vsync 0` on vanilla TF2, overridable via `--cvar`). Steam launch options are read from `localconfig.vdf` for the most recently used account; wrappers before `%command%` (such as `gamemoderun`) are not run, while `VAR=VAL` assignments before `%command%` are applied.

**Artifacts (`results/run-<time>/`):**
- `result.json` — metric summary object
- `launches/0001/launch.json` — full per-pass measurements, warnings, and spec
- `launches/0001/frames_pN.csv.gz` — MangoHud raw per-frame timestamps and telemetry
- `launches/0001/console.log`, `game.stdout`, `game.stderr`, `mangohud.conf`
- When `--vprof`: `vprof_pN.txt`, `vprof_pN.json`
- When `--client-trace`: `client_trace_pN.csv.gz`, `.hud.csv`, `.particles.csv`, `.models.csv`, `.entities.csv`, `client_trace_pN.json`
- When `--perf`: `perf_pN.data`, `perf_pN.txt`, `perf_pN.stderr`

---

## `compare`

Runs randomized paired A/B launches comparing a baseline configuration against a candidate configuration. Candidate options (`--set`, `--cvar`, `--mod`, `--extra-args`, `--env`) layer on top of baseline options (`--base-set`, `--base-cvar`, `--base-mod`, `--base-extra-args`, `--base-env`).

| Option | Default | Meaning |
| --- | --- | --- |
| `--pairs N` | `2` | Number of randomized baseline/candidate launch pairs. |
| `--passes K` | `2` | Measured passes per launch. |
| `--seed N` | `1` | RNG seed for pair ordering. |
| `--base-launch-options "..."` | from Steam | Replace baseline Steam launch options. |
| `--launch-options "..."` | from Steam | Replace launch options for both sides, or for candidate only when `--base-launch-options` is also set. |
| `--base-set`, `--base-cvar`, `--base-mod`, `--base-extra-args`, `--base-env` | | Baseline overrides (repeatable where applicable). |
| `--set`, `--cvar`, `--mod`, `--extra-args`, `--env` | | Candidate overrides layered onto baseline. |
| `--vprof`, `--game-dir`, `--client-trace`, `--perf` | off | Optional profiling on both sides; `--vprof` and `--client-trace` automatically append diffs to the comparison report. |
| `--demo`, `--start-tick`, `--end-tick`, `--warmup-scale`, `--mute`, `--json`, `--out` | | Same as `run` (`--out` defaults to `results/compare-<time>`). |

**Artifacts:** `compare.json`, `compare.md`, and `launches/pairNN_{baseline,candidate}/`.

---

## `profile`

Captures a single-pass profiling launch (defaulting to Source VPROF), or diffs two existing profile directories/files without launching the game.

| Option | Default | Meaning |
| --- | --- | --- |
| `--no-vprof` | off | Skip Source VPROF capture (useful with `--client-trace` or `--perf` to avoid VPROF overhead). |
| `--client-trace` | off | Capture instrumented `client.so` trace + MangoHud spike correlation (or limit `--diff` to client traces). |
| `--perf` | off | Capture Linux `perf record` hotspots during the measured pass. |
| `--game-dir PATH` | | Custom `-game` directory or `auto`. |
| `--top N` | `25` | Number of top scopes/panels/effects/models/entities/symbols to print. |
| `--diff BASE CAND` | | Diff two saved profile runs or report files without launching TF2. Automatically diffs VPROF and/or `client_trace` reports found under each path. |
| `--by self\|inclusive` | `self` | Sort column for VPROF `--diff`. |
| `--demo`, `--start-tick`, `--end-tick`, `--warmup-scale`, `--set`, `--cvar`, `--mod`, `--mute`, `--launch-options`, `--extra-args`, `--env`, `--out` | | Same as `run` (`--out` defaults to `results/profile-<time>`). |

---

## `loadtime`

Measures wall-clock startup milestones (container spawn -> engine init -> config exec -> menu ready) and cold/warm/cross-map demo loads. Does not require MangoHud; each demo stops at tick 20.

### `loadtime run`

| Option | Default | Meaning |
| --- | --- | --- |
| `--demo PATH` | `demos/sbmrk24.dem` | Demo to load; repeatable to measure cross-map loads after the first demo's warm reloads. |
| `--reloads N` | `1` | Immediate warm same-map reloads after the first demo (`0` skips). |
| `--startup-only` | off | Measure startup to interactive main menu only (no demos loaded). |
| `--keep-preloader` | off | Keep `+exec w/config.cfg` and do not stub `cfg/w/config.cfg` (measures real daily startup with casual-pre-loader). |
| `--profile` | off | Pass `-profile`, capture `timestamped.log` into the run directory, and parse sub-ms phase timings. |
| `--launches N` | `1` | Separate game launches. |
| `--menu-wait N` | `3` (`20` with `--keep-preloader`) | Frames to wait after exec before marking the main menu ready. |
| `--top N` | `10` | Top single-step startup gaps to print with `--profile`. |
| `--set`, `--cvar`, `--mod`, `--mute`, `--launch-options`, `--extra-args`, `--env`, `--game-dir`, `--json`, `--out` | | Same as `run` (`--out` defaults to `results/loadtime-<time>`). |

### `loadtime compare`

Accepts the same load options as `loadtime run` plus `--pairs`, `--seed`, `--base-launch-options`, `--base-set`, `--base-cvar`, `--base-mod`, `--base-extra-args`, `--base-env`, `--json`, and `--out` (`results/loadtime-compare-<time>`). When `--profile` is enabled, appends a phase-by-phase `timestamped.log` diff.

### `loadtime inspect` and `loadtime diff`

- `loadtime inspect PATH [--top N] [--json]` — summarizes a `timestamped.log`, `timelog.json`, or loadtime run directory.
- `loadtime diff BASE CAND` — compares startup and per-demo-load phases between two captures.

---

## Environment variables

| Variable | Meaning |
| --- | --- |
| `TF2BENCH_STEAM_ROOT` | Steam folder (the one containing `steamapps/`) when auto-detection does not pick the desired install. |
| `TF2BENCH_DEMO` | Default demo path when `--demo` is omitted. |
| `TF2BENCH_STATE_DIR` | Directory for the file-guard journal (default `$XDG_STATE_HOME/tf2bench` or `~/.local/state/tf2bench`). |
| `TF2BENCH_PROF_GAME_DIR` | Path to the instrumented `tf2bench_prof/tf` directory built from [`Naxeron/source-sdk-2013` (`tf2bench-prof`)](https://github.com/Naxeron/source-sdk-2013/tree/tf2bench-prof), used by `--game-dir auto` and `--client-trace`. |
