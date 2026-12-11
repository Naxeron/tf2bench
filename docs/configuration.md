# Commands and configuration

Run everything as `python3 -m tf2bench <command>` from the checkout, or as `tf2bench <command>`
after `pip install .`.

## Commands

| Command | What it does |
| --- | --- |
| `doctor` | Checks Steam, the game, the container runtime, MangoHud, mastercomfig and the default demo; repairs files left by an interrupted run. Exit status 2 when something is missing. |
| `modules [--all]` | Lists mastercomfig modules with their levels, your current values and whether they are searched. |
| `demo info [PATH]` | Map, length and default measured window of a demo. |
| `run` | Benchmarks one configuration (supports `--mod` overlays and `--vprof` CPU capture). |
| `profile` | Runs a VPROF-instrumented pass and prints the top CPU scopes, or diffs two saved profiles (`--diff`). |
| `compare` | Paired randomized A/B comparison of baseline vs candidate mods/cvars/settings with 95% CI. |
| `plan` | Shows what `optimize` would search and a time estimate. Takes the same search options. |
| `optimize` | Runs or resumes the search. |
| `report [DIR]` | Rebuilds the report of a run (default: the latest under `results/`). |
| `apply [DIR]` | Installs a run's `recommended-modules.cfg` as `tf/cfg/overrides/modules.cfg`, keeping a dated backup. |
| `restore` | Stops a leftover benchmark game and puts back files an interrupted run left modified. |

## `run`

| Option | Default | Meaning |
| --- | --- | --- |
| `--demo PATH` | `demos/sbmrk24.dem` | Demo to play. `TF2BENCH_DEMO` in the environment also sets it. |
| `--start-tick N`, `--end-tick N` | 200, near the end | Measured window in demo ticks. The demo always plays from its start. |
| `--set MODULE=LEVEL` | | mastercomfig module level for this run; repeatable. Others stay at your values. |
| `--cvar NAME=VALUE` | | Console variable set after mastercomfig has run; repeatable. |
| `--env NAME=VALUE` | | Environment variable for the game process; repeatable. |
| `--passes K` | 2 | Measured playbacks per launch. |
| `--launches N` | 1 | Separate game launches. |
| `--warmup-scale X` | 4 | Speed of the discarded warm-up playback; 0 skips it. |
| `--mute` | off | Silence the game through a dummy audio device. |
| `--launch-options "..."` | from Steam | Replace your Steam launch options (including `VAR=VAL %command% ...`) for this run. |
| `--extra-args "..."` | | Extra game arguments. |
| `--mod PATH` | | Mod directory or `.vpk` mounted ahead of `tf/custom` and base VPKs; repeatable. HUD `.res` files are mirrored into a guarded temporary `tf/custom/!00_tf2bench_*` folder. |
| `--vprof` | off | Capture Source engine `vprof` CPU breakdown (`vprof_pN.txt` / `vprof_pN.json`). Adds slight profiler overhead; keep off for clean FPS runs. |
| `--json` | off | Print only the metric object ([integration.md](integration.md)). |
| `--out DIR` | `results/run-<time>` | Where artifacts go. |

`fpscap=unlimited` and `vsync=off` are always applied. Your launch options are read from
Steam's `localconfig.vdf` for the most recently used account; a wrapper before `%command%`
(such as `gamemoderun`) is not run, environment assignments before it are.

Artifacts per launch: `launch.json` (everything measured), `frames_pN.csv.gz` (MangoHud's raw
frame log for each pass), `console.log`, the game's stdout and stderr.

## `optimize` and `plan`

| Option | Meaning |
| --- | --- |
| `-c, --profile NAME` | `optimize` (default), `screen`, or a path to a TOML file. |
| `--groups A,B` | Module groups to search: `visual`, `visibility`, `hud`, `sound`. |
| `--only M1,M2` | Search only these modules. |
| `--pin MODULE=LEVEL` | Fix a module at a level for the run; repeatable. |
| `--tolerance X` | FPS fraction the result may lose against the fastest configuration (0.01 = 1%). |
| `--demo PATH` | Demo to tune against. |
| `--seed N` | Seed for the random order of launches. |
| `--budget-hours H` | Once this much game time is spent, optional work is skipped and confirmation is not extended. |
| `--proceed` | Run the full search even when the noise is too high to certify the tolerance. |
| `--sound` | Do not mute the game. |
| `--out DIR` | Run directory (default `results/optimize-<time>`). |
| `--resume DIR` | Continue an interrupted run. Its settings come from the run itself. |
| `--force` | Resume although the game, mastercomfig, the demo or your own settings changed. |

A run directory holds `run.json` (what was asked), `launches.jsonl` (every launch, appended as
it finishes), `decisions.jsonl`, `report.md`, `recommended-modules.cfg` and a `launches/`
folder of per-launch artifacts. Every decision is recomputed from `launches.jsonl`, so
`report` and `--resume` are a replay.

A launch that fails (the game exits, a marker is missing, playback was not real-time) is
recorded, never used as data, and repeated. After three failures in a row the command stops
with the last error; nothing is lost, and `--resume` carries on once the cause is fixed.

### Profiles

```toml
[search]
mode = "optimize"          # "optimize" or "screen"
tolerance = 0.01
groups = ["visual", "visibility", "hud", "sound"]
# only = ["lod", "shadows"]
# seed = 1
# budget_hours = 6.0
# [search.pin]
# ragdolls = "off"

[benchmark]
mute = true
warmup_scale = 4.0
# demo = "/path/to/demo.dem"
# start_tick = 200
# end_tick = 5000

[noise]
cal_floor = 5              # floor launches used to measure noise
cal_passes = 3             # passes in calibration launches
probe_passes = 1           # passes of a screening probe
main_passes = 2            # passes of references and of refine and confirm launches
```

Unknown sections and options are errors. Command-line options override the profile.

## The search space

Levels are read from the installed mastercomfig VPK, so they follow whatever version you
have. `tf2bench/data/modules.toml` adds what the VPK cannot say: which modules belong to which
group and in what priority, the few ladders whose order in the VPK is not lowest to highest
quality, and which modules are never searched (network settings and personal preferences).
A module that tf2bench does not know is left at your value and mentioned by `doctor`, `plan`
and the report.

## Environment variables

| Variable | Meaning |
| --- | --- |
| `TF2BENCH_STEAM_ROOT` | Steam folder (the one containing `steamapps/`) when it is not found automatically. |
| `TF2BENCH_DEMO` | Default demo. |
| `TF2BENCH_STATE_DIR` | Where the file-guard journal is kept (default `~/.local/state/tf2bench`). |
