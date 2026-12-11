# Methodology

## Why real-time playback and not `timedemo`

`timedemo` renders one frame per recorded game tick as fast as it can. Every frame therefore
also pays for a full tick of game processing, entity interpolation is switched off, and the
engine pins frame time to the tick length. In play at 400 FPS on a 66-tick server only one
frame in six processes a tick. A timedemo inflates the per-tick share of every frame, so
settings that cost render time look cheaper relative to the whole frame than they are. For a
plain "is this machine faster" number that bias is tolerable; for deciding which settings are
free it is not.

tf2bench plays the demo with `playdemo` at normal speed and measures frames from outside the
engine, the approach [demoknight](https://github.com/Kenajcrap/demoknight) introduced.

## One launch

A launch is one game process started with one configuration.

1. **Container.** The Linux client only runs inside the Steam Linux Runtime ("sniper").
   tf2bench starts `SteamLinuxRuntime_sniper/run -- tf.sh -steam ...` itself while Steam is
   running (for Flatpak Steam, via `steam-runtime-launch-client` against Steam's
   `LaunchAlongsideSteam` service so the game shares Steam's Flatpak sandbox and PID
   namespace, with `taskset` preserving any restricted CPU affinity), so the game inherits
   CPU affinity and environment and can be supervised and stopped.
2. **Configuration.** `-insert_search_path` puts a temporary directory at the head of the
   game's search paths. It holds a `cfg/overrides/modules.cfg` made of your own file followed
   by the levels for this launch, so mastercomfig applies them on its normal startup path. The
   game is asked to print `module_levels` and the launch is rejected if what it reports
   differs from what was requested.
3. **Game overrides.** Parts of several modules cannot be set at startup; mastercomfig applies
   them when the local player spawns (its class configs run `run_game_overrides`). That
   happens during POV demo playback too. tf2bench adds a marker to that hook and rejects a
   launch in which it did not fire for every playback.
4. **Your files.** `config.cfg` and the video config are copied aside before the launch and
   restored after it (`guard.py`); a journal outside the results directory lets the next
   invocation repair them after a hard kill.

## Passes and the measured window

Inside a launch the demo is played once at four times normal speed as a warm-up (textures,
models and shader pipelines get loaded; the pass is discarded) and then one or more times at
normal speed.

Each playback is a hard link to the demo with its own demo action file (`.vdm`). The engine
runs `PlayCommands` actions at exact playback ticks, and tf2bench uses them to print single-token
markers into the console log:

```
tick start-100   TF2BENCH_PRE_n      tf2bench tells MangoHud to start logging
tick start       TF2BENCH_START_n    the measured window opens
tick end         TF2BENCH_END_n      the window closes; logging stops 0.3 s later
tick end+100     next playback, or TF2BENCH_DONE
```

The default window is tick 200 to shortly before the end of the demo (72 s of `sbmrk24`).
Markers are single tokens because the engine writes each `echo` argument separately and the
log does not keep them in order when other output arrives at the same moment.

Frames come from MangoHud's Vulkan layer with `log_interval=0`: one row per presented frame,
flushed as written, with nanoseconds since logging began. Logging is started and stopped over
MangoHud's control socket. Anchoring a log's clock to the moment the start command was sent
places every frame on tf2bench's monotonic clock, and the rows between the two markers are
the window.

Checked on the development machine:

- A marker reaches the log within about 2 ms of its tick: 72.0015 s measured for a 72.000 s
  window. A pass whose window differs from its tick length by more than 0.2% is rejected,
  because playback was not real-time.
- The clock anchor is good to about 6 ms.
- MangoHud's frame count agrees with the engine's own (`Demo playback finished ... render
  frames`, printed because `developer 1` is switched on after the window) to within 0.3%. A
  larger gap is reported as a warning.
- Module levels are fully in effect on the first launch after a change (8x MSAA raised GPU
  power from 79 W to 202 W on the first launch and on the second alike).

### Metrics

| Name | Meaning |
| --- | --- |
| `avg_fps` | frame intervals in the window divided by the time they span |
| `low_1pct_fps` | average frame rate over the slowest 1% of frames |
| `low_0p1pct_fps` | the same for the slowest 0.1% |
| `frametime_p99_ms` | 99th percentile frame time |
| `frametime_max_ms` | longest frame in the window |

MangoHud's sampled CPU and GPU load, temperatures and power are averaged over the window and
kept beside them.

## Noise

On the development machine (7800X3D, RX 9070 XT, desktop in use), four launches of four passes
each gave a pass-to-pass standard deviation of 0.68% in `avg_fps` and no measurable difference
between launches beyond that. The 1% low varied by 2.2% between passes. Passes later in a
launch ran slightly slower than the first.

Two consequences shape everything below. Averaging more passes helps, so precise stages use two
passes per launch. And a launch is the unit of evidence: passes inside one launch are never
counted as independent samples, and launches being compared always have the same number of
passes, so pass position cancels.

## The search

A *step* is one module raised from its base level; its *cost* is `y(without) - y(with)`, where
`y` is a launch's mean of `ln(avg_fps)` over its measured passes. For small values a cost is the
fraction of FPS lost. The *floor* is every searched module at its lowest level, the *ceiling*
every one at its top level.

**0. Calibrate.** One ceiling launch and five floor launches with three passes each. This
gives the pass and launch noise, warms shader caches for the heavy settings, and shows that
settings change FPS at all. The smallest loss the confirmation stage can certify is estimated
as `0.3% + 3.0 * sqrt(2/n) * s`, with `n` the largest number of confirmation pairs and `s` the
noise of a launch. If that is above the tolerance, a third pass per launch is added when that
is enough. If it still is not, the full search stops and says so instead of working toward a
result it could not stand behind (`--proceed` overrides this); the shorter `screen` search
only warns, because it is expected to end `BORDERLINE` on a noisy machine.

**1. Screen.** Each module alone at its top level on the floor, one single-pass launch each,
in random order, with a floor reference every eighth launch. All floor launches are pooled
with a linear time trend, which removes slow drift. A round is judged with the references that
existed when it closed, so replaying the log later reaches the same verdicts. A step is *costly* when its cost divided
by its standard error exceeds the 99% point of Student's t; a single launch below 4.5 standard
errors is repeated before that verdict stands. A costly module steps down one level and is
probed again; the costly level next to where a module settles must rest on two launches. A
level that is significantly *faster* than the lowest becomes that module's base. Everything
else is shortlisted. No claim is made here: screening only removes what is obviously
expensive, and a single launch cannot see costs below roughly 2%.

**2. Refine.** All shortlisted steps are measured together in a two-level orthogonal
(Plackett-Burman) design: 32 launches for up to 28 steps, each step switched on in exactly
half of them, plus two base launches, in random order. A regression with a time term
estimates every step's cost from 16 launches against 16, about three times more precisely than
screening for the same number of launches. Steps with a detectable cost are dropped, with the
false-discovery rate held at 10% (Benjamini-Hochberg), and retried once a level lower. If the
fit shows that costs depend on which other steps are on (lack of fit against the pooled
launch variance, p < 0.01), nothing is dropped on the strength of the fit and the combination
is tested directly instead.

**3. Confirm.** The candidate (base plus kept steps) against the base, in adjacent pairs of
launches in random order. This is the only formal claim the tool makes. It is a sequential
one-sided test with looks at 3, 4, 6, 8, 12 and 16 pairs and a per-look level of 0.0152, which
keeps the chance of passing a configuration that truly loses the full tolerance at about 5%
(checked by simulation in the test suite). `PASS` when the upper bound on the loss is within
the tolerance, `FAIL` when the lower bound is beyond it, `BORDERLINE` when eight or more pairs
leave it undecided with a small measured loss.

**4. Repair.** Only after `FAIL`. If the measured loss matches the sum of the steps' estimated
costs, the costliest steps are removed. Otherwise the cost only appears in combination,
typically because the GPU became the bottleneck: steps are ordered by priority with GPU-heavy
ones last, and a bisection with short paired tests finds the longest prefix that passes.
Confirmation then runs again on fresh pairs.

**5. Context.** One launch of your current configuration, so the report can say what you gain.

The 1% low is used as a veto only. A step or candidate that clearly lowers it is rejected; it
is never a reason to accept anything, and the veto switches itself off when that metric is too
noisy on the machine.

### What a verdict does and does not say

`PASS` says: with about 95% confidence, the recommended configuration is within the tolerance
of the base on this demo, on this machine, as measured. It does not say every kept upgrade is
individually free: costs below the resolution reported for the run can remain, which is why
the combination is what gets confirmed. It says nothing about other demos or maps.

The search prefers losing a free upgrade to keeping a costly one. About one upgrade in ten
dropped during refinement is expected to have been free.

## Limits

- A POV demo has no client prediction and no live networking, and one demo is one map and one
  fight. The default 24-player demo is a reasonable pub scenario; pass your own demo and tick
  window to match what you play.
- Runs are long because every launch plays a 77 s demo in real time. A faster, approximate
  measurement mode is not built.
- Muting uses SDL's dummy audio device, so the engine still mixes sound. On Windows the
  fallback is `volume 0`, which may skip part of that work.
- The search space is mastercomfig modules. Launch options, renderer choice and operating
  system tuning are not searched; `tf2bench run --cvar/--env/--extra-args` can still measure
  them one at a time.

The design of the search and its statistics are covered by tests against a simulated game
(`tests/sim_benchmark.py`): exact outcomes without noise, the false-pass rate of the
confirmation test, drift, disturbed launches, a GPU bottleneck that only appears in
combination, and resuming after every launch.
