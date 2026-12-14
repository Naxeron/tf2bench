"""Startup and demo-loading benchmarks (wall-clock milestones + optional ``-profile``).

Unlike FPS benchmarking in :mod:`tf2bench.bench`, load-time runs do not use MangoHud or play a
long real-time demo window: each demo plays only ~20 ticks (0.3 s) after reaching tick 0 so a
full launch (cold startup + cold demo load + warm same-map reload) completes in ~22-25 s.

Console landmarks:

- ``TF2BENCH_EXEC``: Frame 1 ``Cbuf_Execute()`` (config/mastercomfig done, before menu paint).
- ``TF2BENCH_MENU``: After ``wait N`` frames (main menu painted, ``vguipreload`` settled, and
  ``w/config.cfg`` finished when ``keep_preloader=True``).
- ``TF2BENCH_LOAD_k``: Immediately before ``playdemo tf2bench_l<k>`` (and ``disconnect`` for k>1).
- ``Playing demo from tf2bench_l<k>.dem.``: End of ``Host_Disconnect`` + ``StartPlayback``.
- ``Redownloading all lightmaps``: First rendered demo frame after ``CL_FullyConnected()``.
- ``TF2BENCH_READY_k``: ``.vdm`` action at tick 1 (dispatched right after first rendered frame).
"""

from __future__ import annotations

import datetime
import json
import math
import os
import random
import re
import shutil
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable

from . import bench, demo as demo_files, guard, launch, mastercomfig, stats, steam, timelog
from .capture import markers
from .errors import ConfigError, Tf2benchError
from .optimize import mathx

LOAD_CFG = "tf2bench_load"
LOAD_TIMEOUT_PER_DEMO = 60.0
READY_TICK = 1
NEXT_TICK = 20
MIN_DEMO_TICKS = 30
DEFAULT_MENU_WAIT = 3
PRELOADER_MENU_WAIT = 20

_PLAYING_RE = re.compile(r"Playing demo from tf2bench_l(\d+)\.dem\.")
_LIGHTMAPS_RE = re.compile(r"Redownloading all lightmaps")
_STDERR_ENGINE_RE = re.compile(rb"(?:SDL video target|Using shader api|DXVK:|SteamAPI_Init)")

LOAD_METRIC_LABELS: tuple[tuple[str, str], ...] = (
    ("container_s", "Container -> engine"),
    ("startup_exec_s", "Startup -> exec"),
    ("menu_settle_s", "Menu settle (vguipreload)"),
    ("startup_total_s", "Startup -> menu ready"),
    ("cold_load_s", "Cold demo load (to tick 1)"),
    ("cold_lightmaps_s", "Cold demo (to lightmaps)"),
    ("warm_reload_s", "Warm reload (total)"),
    ("warm_disconnect_s", "Warm reload (disconnect)"),
    ("warm_lightmaps_s", "Warm reload (to lightmaps)"),
    ("cross_map_load_s", "Cross-map load (total)"),
    ("cross_map_disconnect_s", "Cross-map (disconnect)"),
    ("cross_map_lightmaps_s", "Cross-map (to lightmaps)"),
)

Progress = Callable[[str, dict], None]


@dataclass(frozen=True)
class LoadPlanItem:
    """One planned demo load inside a load-time launch."""

    index: int
    demo: Path
    map_name: str
    kind: str                        # "cold", "warm", or "cross_map"


@dataclass(frozen=True)
class LoadSpec:
    """What to measure in one startup / demo-load benchmark launch."""

    demos: tuple[Path, ...] = ()
    reloads: int = 1                 # immediate same-map reloads after demos[0]
    startup_only: bool = False
    keep_preloader: bool = False     # keep +exec w/config.cfg and do not stub cfg/w/config.cfg
    profile: bool = False            # pass -profile and parse timestamped.log
    overrides: dict[str, str] = field(default_factory=dict)
    cvars: dict[str, str] = field(default_factory=dict)
    mods: tuple[Path, ...] = ()
    mute: bool = False
    launch_args: tuple[str, ...] | None = None
    launch_env: dict[str, str] | None = None
    extra_args: tuple[str, ...] = ()
    extra_env: dict[str, str] = field(default_factory=dict)
    startup_timeout: float = 150.0
    menu_wait_frames: int | None = None
    game_dir: Path | None = None     # optional custom -game dir (e.g. instrumented client.so profiling target)


@dataclass
class DemoLoadResult:
    """Wall-clock timing breakdown (seconds) for one demo load."""

    index: int
    demo: str
    map_name: str
    kind: str
    disconnect_s: float | None       # TF2BENCH_LOAD_k -> "Playing demo from ..."
    load_to_lightmaps_s: float | None  # "Playing demo from ..." -> "Redownloading all lightmaps"
    total_to_lightmaps_s: float | None  # TF2BENCH_LOAD_k -> "Redownloading all lightmaps"
    total_to_ready_s: float          # TF2BENCH_LOAD_k -> TF2BENCH_READY_k (tick 0/1)

    def to_json(self) -> dict:
        return asdict(self)


@dataclass
class LoadLaunchResult:
    """Startup and demo-load measurements from one game launch."""

    ok: bool
    error: str | None
    container_s: float | None
    startup_exec_s: float | None
    menu_settle_s: float | None
    startup_total_s: float | None
    loads: list[DemoLoadResult]
    levels: dict[str, str]
    warnings: list[str]
    console_lines: int
    console_bytes: int
    started_at: str
    started_epoch: float
    duration_seconds: float
    session_dir: str
    timelog: dict | None = None

    def metric(self, name: str) -> float | None:
        if name in ("container_s", "startup_exec_s", "menu_settle_s", "startup_total_s"):
            return getattr(self, name)
        if name == "cold_load_s":
            return stats.mean_finite([x.total_to_ready_s for x in self.loads if x.kind == "cold"])
        if name == "cold_lightmaps_s":
            return stats.mean_finite([x.total_to_lightmaps_s for x in self.loads
                                      if x.kind == "cold" and x.total_to_lightmaps_s is not None])
        if name == "warm_reload_s":
            return stats.mean_finite([x.total_to_ready_s for x in self.loads if x.kind == "warm"])
        if name == "warm_disconnect_s":
            return stats.mean_finite([x.disconnect_s for x in self.loads
                                      if x.kind == "warm" and x.disconnect_s is not None])
        if name == "warm_lightmaps_s":
            return stats.mean_finite([x.total_to_lightmaps_s for x in self.loads
                                      if x.kind == "warm" and x.total_to_lightmaps_s is not None])
        if name == "cross_map_load_s":
            return stats.mean_finite([x.total_to_ready_s for x in self.loads if x.kind == "cross_map"])
        if name == "cross_map_disconnect_s":
            return stats.mean_finite([x.disconnect_s for x in self.loads
                                      if x.kind == "cross_map" and x.disconnect_s is not None])
        if name == "cross_map_lightmaps_s":
            return stats.mean_finite([x.total_to_lightmaps_s for x in self.loads
                                      if x.kind == "cross_map" and x.total_to_lightmaps_s is not None])
        return None

    def to_json(self) -> dict:
        return asdict(self)


@dataclass
class LoadBenchResult:
    """Several load-time launches of one specification."""

    spec: LoadSpec
    launches: list[LoadLaunchResult]
    out_dir: str

    @property
    def good(self) -> list[LoadLaunchResult]:
        return [lr for lr in self.launches if lr.ok]

    def launch_values(self, metric: str) -> list[float]:
        return [v for v in (lr.metric(metric) for lr in self.good) if v is not None]

    def summary(self) -> dict[str, dict]:
        out: dict[str, dict] = {}
        for metric, _label in LOAD_METRIC_LABELS:
            vals = self.launch_values(metric)
            if vals:
                out[metric] = stats.summarize(vals)
        return out


def plan_demo_loads(spec: LoadSpec) -> list[LoadPlanItem]:
    """Expand ``spec.demos`` + ``spec.reloads`` into an ordered list of demo loads."""
    if spec.startup_only or not spec.demos:
        return []
    if spec.reloads < 0:
        raise ConfigError("--reloads cannot be negative")
    headers: dict[Path, demo_files.DemoHeader] = {}
    for demo_path in spec.demos:
        resolved = Path(demo_path).expanduser().resolve()
        if not resolved.is_file():
            raise ConfigError(f"Demo file not found: {demo_path}")
        hdr = demo_files.read_header(resolved)
        if hdr.ticks < MIN_DEMO_TICKS:
            raise ConfigError(f"Demo {resolved.name} has only {hdr.ticks} ticks (need at least {MIN_DEMO_TICKS})")
        headers[resolved] = hdr

    sequence: list[Path] = []
    first = Path(spec.demos[0]).expanduser().resolve()
    sequence.append(first)
    for _ in range(spec.reloads):
        sequence.append(first)
    for extra in spec.demos[1:]:
        sequence.append(Path(extra).expanduser().resolve())

    items: list[LoadPlanItem] = []
    prev_map: str | None = None
    for idx, demo_path in enumerate(sequence, 1):
        map_name = headers[demo_path].map_name
        if idx == 1:
            kind = "cold"
        elif map_name == prev_map:
            kind = "warm"
        else:
            kind = "cross_map"
        items.append(LoadPlanItem(idx, demo_path, map_name, kind))
        prev_map = map_name
    return items


def build_load_overlay(ctx: bench.Context, spec: LoadSpec, overlay: Path,
                       items: list[LoadPlanItem]) -> None:
    """Write the throwaway search-path overlay for one load-time launch."""
    cfg_dir = overlay / "cfg"
    (cfg_dir / "overrides").mkdir(parents=True)
    (cfg_dir / "overrides" / "modules.cfg").write_text(
        mastercomfig.render_modules_cfg(ctx.user.modules_text, spec.overrides), encoding="utf-8",
    )
    if not spec.keep_preloader:
        (cfg_dir / "w").mkdir(exist_ok=True)
        (cfg_dir / "w" / "config.cfg").write_text(
            "// Disabled by tf2bench loadtime overlay.\n", encoding="utf-8",
        )

    wait_frames = spec.menu_wait_frames
    if wait_frames is None:
        wait_frames = PRELOADER_MENU_WAIT if spec.keep_preloader else DEFAULT_MENU_WAIT

    lines = [
        f"echo {markers.token('EXEC')}",
        "module_levels",
        f"echo {markers.token('LEVELS', 1)}",
        *(f"{name} {value}" for name, value in spec.cvars.items()),
    ]
    if spec.mute and steam.IS_WINDOWS:
        lines.append("volume 0")

    after_menu = (
        f"echo {markers.token('MENU')}; echo {markers.token('LOAD', 1)}; playdemo tf2bench_l1"
        if items else
        f"echo {markers.token('MENU')}; echo {markers.token('DONE')}"
    )
    lines.append(f"wait {wait_frames}; {after_menu}" if wait_frames > 0 else after_menu)
    (cfg_dir / f"{LOAD_CFG}.cfg").write_text("\n".join(lines) + "\n", encoding="utf-8")

    for item in items:
        bench._stage_demo(item.demo, overlay / f"tf2bench_l{item.index}.dem")
        if item.index < len(items):
            nxt = item.index + 1
            chain = f"echo {markers.token('LOAD', nxt)}; disconnect; playdemo tf2bench_l{nxt}"
        else:
            chain = f"disconnect; echo {markers.token('DONE')}"
        actions = [
            demo_files.Action(READY_TICK, f"echo {markers.token('READY', item.index)}"),
            demo_files.Action(NEXT_TICK, chain),
        ]
        (overlay / f"tf2bench_l{item.index}.vdm").write_text(
            demo_files.render_actions(actions), encoding="utf-8",
        )


def preflight_load(ctx: bench.Context, spec: LoadSpec) -> list[LoadPlanItem]:
    """Validate spec and machine state without requiring MangoHud."""
    items = plan_demo_loads(spec)
    for mod in spec.mods:
        resolved = Path(mod).expanduser()
        if not (resolved.is_dir() or (resolved.is_file() and resolved.suffix.lower() == ".vpk")):
            raise ConfigError(f"Mod path must be an existing directory or .vpk file: {mod}")
    bench.validate_game_dir(spec.game_dir)
    ctx.comfig.validate(spec.overrides)
    if not steam.steam_running(ctx.inst.steam_root):
        raise ConfigError("Steam is not running. Start Steam and log in, then try again.")
    if ctx.inst.is_flatpak and not steam.flatpak_launcher_bus(ctx.inst):
        raise ConfigError(
            "Flatpak Steam's Steam Runtime launcher service (LaunchAlongsideSteam) is not reachable; "
            "wait for Steam to finish starting or restart Steam."
        )
    launch.kill_stale(ctx.inst)
    if steam.game_pids(ctx.inst.game_root):
        raise ConfigError("Team Fortress 2 is already running. Close it before benchmarking.")
    return items


class LoadLogTracker:
    """Incrementally watch ``console.log`` for both ``TF2BENCH_*`` and engine load milestones."""

    def __init__(self, path: Path, clock: Callable[[], float] = time.monotonic):
        self.tail = markers.LogTail(path, clock=clock)
        self.playing: dict[int, float] = {}
        self.lightmaps: dict[int, float] = {}
        self._active_load: int | None = None
        self._engine_pos = 0

    @property
    def text(self) -> str:
        return self.tail.text

    def poll(self) -> list[markers.Marker]:
        fresh = self.tail.poll()
        if len(self.tail.text) <= self._engine_pos:
            return fresh
        seen = fresh[-1].seen if fresh else self.tail.clock()
        chunk = self.tail.text[self._engine_pos:]
        # Keep any trailing incomplete line for the next poll so regexes never miss a split line.
        last_nl = chunk.rfind("\n")
        if last_nl < 0:
            return fresh
        complete = chunk[:last_nl + 1]
        self._engine_pos += len(complete)
        for line in complete.splitlines():
            m_play = _PLAYING_RE.search(line)
            if m_play:
                idx = int(m_play.group(1))
                self.playing.setdefault(idx, seen)
                self._active_load = idx
                continue
            if self._active_load is not None and self._active_load not in self.lightmaps:
                if _LIGHTMAPS_RE.search(line):
                    self.lightmaps[self._active_load] = seen
        return fresh


def _utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def run_load_launch(ctx: bench.Context, spec: LoadSpec, session_dir: Path,
                    progress: Progress | None = None) -> LoadLaunchResult:
    """Run one load-time launch and return wall-clock (and optional ``-profile``) results."""
    notify = progress or (lambda _event, _data: None)
    session_dir = Path(session_dir).resolve()
    items = preflight_load(ctx, spec)

    game_dir = bench.validate_game_dir(spec.game_dir)
    session_dir.mkdir(parents=True, exist_ok=True)
    control_name = f"tf2bench-load-{os.getpid()}-{int(time.time() * 1000) % 100000000}"
    fp_home = ctx.inst.flatpak_home
    if fp_home is not None:
        work_dir = fp_home / ".cache" / "tf2bench" / control_name
    elif game_dir is not None and not steam.IS_WINDOWS:
        work_dir = Path(tempfile.mkdtemp(prefix="tf2bl-"))
    else:
        work_dir = session_dir
    work_dir.mkdir(parents=True, exist_ok=True)
    overlay = work_dir / launch.OVERLAY_MARK
    if overlay.exists():
        shutil.rmtree(overlay)
    build_load_overlay(ctx, spec, overlay, items)
    extra_search_paths, temp_custom_dirs = bench.stage_mods(spec.mods, work_dir, ctx.inst.tf_dir, control_name)

    try:
        raw_user_args = spec.launch_args if spec.launch_args is not None else ctx.launch_options.args
        if spec.keep_preloader:
            user_args, stripped_preload = list(raw_user_args), []
        else:
            user_args, stripped_preload = launch.strip_conflicting_user_args(raw_user_args, ctx.inst.tf_dir)
        user_env = (spec.launch_env if spec.launch_env is not None
                    else ({} if spec.launch_args is not None else ctx.launch_options.env))
        silence = {"SDL_AUDIODRIVER": "dummy"} if spec.mute and not steam.IS_WINDOWS else {}
        extra_args = list(spec.extra_args)
        if spec.profile and "-profile" not in extra_args and "-profile" not in user_args:
            extra_args.append("-profile")
        plan = launch.plan_launch(
            ctx.inst, overlay=overlay, session_dir=work_dir, user_args=user_args,
            console_log=bench.CONSOLE_LOG, exec_cfg=LOAD_CFG, extra_args=extra_args,
            extra_env={**user_env, **silence, **spec.extra_env},
            extra_search_paths=extra_search_paths, game_dir=game_dir,
        )
    except BaseException:
        for temp_dir in temp_custom_dirs:
            shutil.rmtree(temp_dir, ignore_errors=True)
        if work_dir != session_dir:
            shutil.rmtree(work_dir, ignore_errors=True)
        raise

    console_root = game_dir if game_dir is not None else ctx.inst.tf_dir
    console_path = console_root / bench.CONSOLE_LOG
    console_path.unlink(missing_ok=True)
    timelog_path = ctx.inst.game_root / "timestamped.log"
    guarded = guard.guarded_files(ctx.inst.tf_dir)
    if game_dir is not None and game_dir.resolve() != ctx.inst.tf_dir.resolve():
        guarded.extend(guard.guarded_files(game_dir))
    if spec.profile:
        guarded.append(timelog_path)

    started_at, started_epoch = _utc_now(), time.time()
    began = time.monotonic()
    warnings: list[str] = []
    if stripped_preload:
        warnings.append(
            f"ignored map-preload launch option(s) (pass --keep-preloader to include): {', '.join(stripped_preload)}"
        )

    error: str | None = None
    container_s: float | None = None
    exec_seen: float | None = None
    menu_seen: float | None = None
    load_seen: dict[int, float] = {}
    ready_seen: dict[int, float] = {}
    levels: dict[str, str] = {}
    timelog_dict: dict | None = None

    stderr_path = session_dir / "game.stderr"
    tracker = LoadLogTracker(console_path)
    overall_deadline = began + spec.startup_timeout + max(30.0, LOAD_TIMEOUT_PER_DEMO * max(1, len(items)))
    quiet_limit = max(spec.startup_timeout, LOAD_TIMEOUT_PER_DEMO)

    with bench._CleanupShield() as shield, guard.Guard(guarded, temp_dirs=temp_custom_dirs):
        guard.sync_game_dir_configs(ctx.inst.tf_dir, game_dir)
        if spec.profile:
            timelog_path.unlink(missing_ok=True)
        game = launch.GameProcess(plan, ctx.inst, session_dir / "game.stdout", stderr_path)
        notify("launched", {"session": str(session_dir)})
        try:
            last_activity = time.monotonic()
            finished = False
            checked_length = 0
            while error is None:
                now = time.monotonic()
                if container_s is None:
                    try:
                        raw_err = stderr_path.read_bytes()
                    except OSError:
                        raw_err = b""
                    if raw_err and _STDERR_ENGINE_RE.search(raw_err):
                        container_s = now - began
                for marker in tracker.poll():
                    last_activity = marker.seen
                    if marker.kind == "EXEC" and exec_seen is None:
                        exec_seen = marker.seen
                        notify("exec", {"seconds": exec_seen - began})
                    elif marker.kind == "LEVELS" and marker.index == 1:
                        between = tracker.tail.between(("EXEC", None), ("LEVELS", 1)) or ""
                        levels = mastercomfig.parse_level_echo(between.split(), ctx.comfig)
                        wrong = {m: levels.get(m) for m, lv in spec.overrides.items() if levels.get(m) != lv}
                        if wrong:
                            error = f"The game did not apply requested module levels: {wrong}"
                    elif marker.kind == "MENU" and menu_seen is None:
                        menu_seen = marker.seen
                        notify("menu", {"seconds": menu_seen - began})
                    elif marker.kind == "LOAD" and marker.index is not None:
                        load_seen.setdefault(marker.index, marker.seen)
                    elif marker.kind == "READY" and marker.index is not None:
                        ready_seen.setdefault(marker.index, marker.seen)
                        item = items[marker.index - 1] if 1 <= marker.index <= len(items) else None
                        t0 = load_seen.get(marker.index)
                        notify("demo_loaded", {
                            "index": marker.index,
                            "of": len(items),
                            "kind": item.kind if item else "",
                            "seconds": (marker.seen - t0) if t0 is not None else None,
                        })
                    elif marker.kind == "DONE":
                        finished = True
                if finished:
                    break
                if error is None:
                    if game.poll() is not None:
                        error = f"The game exited on its own (status {game.poll()}) before the run finished"
                    elif len(tracker.text) != checked_length and tracker.tail.fatal():
                        error = f"The game could not play the demo: {tracker.tail.fatal()}"
                    elif now > overall_deadline or now - last_activity > quiet_limit:
                        waiting = "the game to start" if exec_seen is None else "the next load marker"
                        error = f"Timed out waiting for {waiting}"
                checked_length = len(tracker.text)
                time.sleep(0.002)
        except KeyboardInterrupt:
            notify("interrupted", {})
            raise
        finally:
            shield.engage()
            stop_seconds = game.stop()
            tracker.poll()
            if console_path.exists():
                shutil.copyfile(console_path, session_dir / "console.log")
                console_path.unlink(missing_ok=True)
            if spec.profile and timelog_path.is_file():
                saved_tl = session_dir / "timestamped.log"
                shutil.copyfile(timelog_path, saved_tl)
                rep = timelog.parse_timelog(saved_tl.read_text(encoding="utf-8", errors="replace"))
                timelog_dict = rep.to_json()
                (session_dir / "timelog.json").write_text(json.dumps(timelog_dict, indent=1), encoding="utf-8")
                (session_dir / "timelog.txt").write_text(timelog.format_report(rep) + "\n", encoding="utf-8")
            elif spec.profile:
                warnings.append("-profile was requested but timestamped.log was not created")
            shutil.rmtree(overlay, ignore_errors=True)
            notify("stopped", {"seconds": stop_seconds})

    if work_dir != session_dir:
        shutil.rmtree(work_dir, ignore_errors=True)

    startup_exec_s = (exec_seen - began) if exec_seen is not None else None
    menu_settle_s = (menu_seen - exec_seen) if (menu_seen is not None and exec_seen is not None) else None
    startup_total_s = (menu_seen - began) if menu_seen is not None else None

    loads: list[DemoLoadResult] = []
    if error is None:
        for item in items:
            t_load = load_seen.get(item.index)
            t_ready = ready_seen.get(item.index)
            if t_load is None or t_ready is None:
                error = f"Demo load #{item.index} ({item.demo.name}) did not emit all markers"
                break
            t_play = tracker.playing.get(item.index)
            t_lm = tracker.lightmaps.get(item.index)
            disconnect_s = max(0.0, t_play - t_load) if t_play is not None else None
            load_to_lm = max(0.0, t_lm - t_play) if (t_lm is not None and t_play is not None) else None
            total_to_lm = max(0.0, t_lm - t_load) if t_lm is not None else None
            loads.append(DemoLoadResult(
                index=item.index,
                demo=item.demo.name,
                map_name=item.map_name,
                kind=item.kind,
                disconnect_s=disconnect_s,
                load_to_lightmaps_s=load_to_lm,
                total_to_lightmaps_s=total_to_lm,
                total_to_ready_s=max(0.0, t_ready - t_load),
            ))

    console_text = tracker.text
    result = LoadLaunchResult(
        ok=error is None,
        error=error,
        container_s=container_s,
        startup_exec_s=startup_exec_s,
        menu_settle_s=menu_settle_s,
        startup_total_s=startup_total_s,
        loads=loads,
        levels=levels,
        warnings=warnings,
        console_lines=console_text.count("\n"),
        console_bytes=len(console_text.encode("utf-8", errors="replace")),
        started_at=started_at,
        started_epoch=started_epoch,
        duration_seconds=time.monotonic() - began,
        session_dir=str(session_dir),
        timelog=timelog_dict,
    )
    (session_dir / "loadtime.json").write_text(
        json.dumps({"spec": {**asdict(spec), "demos": [str(d) for d in spec.demos],
                             "mods": [str(m) for m in spec.mods]},
                    "result": result.to_json()}, indent=1, default=str),
        encoding="utf-8",
    )
    return result


def run_load_benchmark(ctx: bench.Context, spec: LoadSpec, out_dir: Path, launches: int = 1,
                       progress: Progress | None = None) -> LoadBenchResult:
    """Run ``launches`` load-time launches for one configuration."""
    if launches < 1:
        raise ConfigError("At least one launch is required")
    out_dir = Path(out_dir)
    results: list[LoadLaunchResult] = []
    for number in range(1, launches + 1):
        if progress:
            progress("launch", {"number": number, "of": launches})
        results.append(run_load_launch(ctx, spec, out_dir / "launches" / f"{number:04d}", progress))
    return LoadBenchResult(spec, results, str(out_dir))


def paired_delta(base_vals: list[float], cand_vals: list[float]) -> dict:
    """Paired seconds delta (cand - base) and log-ratio % delta (negative = faster)."""
    pairs = [(b, c) for b, c in zip(base_vals, cand_vals) if math.isfinite(b) and math.isfinite(c)]
    n = len(pairs)
    if n == 0:
        return {"n": 0, "delta_s": None, "se_s": None, "ci95_low_s": None, "ci95_high_s": None,
                "pct": None, "ci95_low_pct": None, "ci95_high_pct": None}
    diffs = [c - b for b, c in pairs]
    mean_s = mathx.mean(diffs)
    pos_ratios = [math.log(c / b) for b, c in pairs if b > 0 and c > 0]
    pct = (math.exp(mathx.mean(pos_ratios)) - 1.0) * 100.0 if len(pos_ratios) == n else None
    if n < 2:
        return {"n": n, "delta_s": mean_s, "se_s": None, "ci95_low_s": None, "ci95_high_s": None,
                "pct": pct, "ci95_low_pct": None, "ci95_high_pct": None}
    se_s = math.sqrt(mathx.variance(diffs) / n)
    t_crit = mathx.t_ppf(0.975, n - 1)
    ci_low_pct = ci_high_pct = None
    if len(pos_ratios) == n:
        mean_log = mathx.mean(pos_ratios)
        se_log = math.sqrt(mathx.variance(pos_ratios) / n)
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


def compare_loadtimes(ctx: bench.Context, base_spec: LoadSpec, cand_spec: LoadSpec, out_dir: Path, *,
                      pairs: int = 2, seed: int = 1, progress: Progress | None = None) -> dict:
    """Randomized paired A/B load-time comparison."""
    if pairs < 1:
        raise ConfigError("--pairs must be at least 1")
    preflight_load(ctx, base_spec)
    preflight_load(ctx, cand_spec)

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    rng = random.Random(seed)
    base_launches: list[LoadLaunchResult] = []
    cand_launches: list[LoadLaunchResult] = []
    pair_records: list[dict] = []

    for pair_idx in range(1, pairs + 1):
        order = [("baseline", base_spec), ("candidate", cand_spec)]
        if rng.random() < 0.5:
            order.reverse()
        pair_res: dict[str, LoadLaunchResult] = {}
        for side, spec in order:
            if progress:
                progress("pair_launch", {"pair": pair_idx, "of": pairs, "side": side})
            lr = run_load_launch(ctx, spec, out_dir / "launches" / f"pair{pair_idx:02d}_{side}", progress)
            if not lr.ok:
                raise Tf2benchError(f"pair {pair_idx} [{side}] failed: {lr.error}")
            pair_res[side] = lr
        b_lr, c_lr = pair_res["baseline"], pair_res["candidate"]
        base_launches.append(b_lr)
        cand_launches.append(c_lr)
        pair_records.append({
            "pair": pair_idx,
            "order": [side for side, _ in order],
            "baseline_startup_total_s": b_lr.startup_total_s,
            "candidate_startup_total_s": c_lr.startup_total_s,
            "baseline_cold_load_s": b_lr.metric("cold_load_s"),
            "candidate_cold_load_s": c_lr.metric("cold_load_s"),
            "baseline_warm_reload_s": b_lr.metric("warm_reload_s"),
            "candidate_warm_reload_s": c_lr.metric("warm_reload_s"),
            "baseline_cross_map_load_s": b_lr.metric("cross_map_load_s"),
            "candidate_cross_map_load_s": c_lr.metric("cross_map_load_s"),
        })

    base_res = LoadBenchResult(base_spec, base_launches, str(out_dir))
    cand_res = LoadBenchResult(cand_spec, cand_launches, str(out_dir))
    deltas: dict[str, dict] = {}
    for metric, _label in LOAD_METRIC_LABELS:
        b_vals = base_res.launch_values(metric)
        c_vals = cand_res.launch_values(metric)
        if b_vals and c_vals:
            deltas[metric] = paired_delta(b_vals, c_vals)

    payload = {
        "pairs": pairs,
        "demos": [d.name for d in base_spec.demos],
        "reloads": base_spec.reloads,
        "keep_preloader": base_spec.keep_preloader,
        "profile": base_spec.profile,
        "baseline": {
            "overrides": dict(base_spec.overrides), "cvars": dict(base_spec.cvars),
            "mods": [str(m) for m in base_spec.mods], "extra_args": list(base_spec.extra_args),
            "summary": base_res.summary(),
        },
        "candidate": {
            "overrides": dict(cand_spec.overrides), "cvars": dict(cand_spec.cvars),
            "mods": [str(m) for m in cand_spec.mods], "extra_args": list(cand_spec.extra_args),
            "summary": cand_res.summary(),
        },
        "paired_delta": deltas,
        "pair_records": pair_records,
        "base_timelog": base_launches[0].timelog if base_launches else None,
        "cand_timelog": cand_launches[0].timelog if cand_launches else None,
    }
    (out_dir / "compare.json").write_text(json.dumps(payload, indent=1), encoding="utf-8")
    return payload


def format_run_table(result: LoadBenchResult) -> str:
    """Human-readable summary table for ``tf2bench loadtime run``."""
    lines: list[str] = []
    spec = result.spec
    mode = "startup only" if spec.startup_only else (
        f"{', '.join(d.name for d in spec.demos)} (+{spec.reloads} warm reload(s))"
    )
    flags = []
    if spec.keep_preloader:
        flags.append("keep-preloader")
    if spec.profile:
        flags.append("-profile")
    suffix = f" [{', '.join(flags)}]" if flags else ""
    lines.append(f"Loadtime benchmark: {mode}{suffix}")
    lines.append(
        f"\n{'launch':>6} {'container':>9} {'->exec':>8} {'settle':>8} {'startup':>8} "
        f"{'cold':>8} {'warm':>8} {'xmap':>8} {'con_lines':>9}"
    )
    def fmt(val: float | None) -> str:
        return f"{val:>7.3f}s" if val is not None else f"{'-':>8}"

    for num, lr in enumerate(result.launches, 1):
        lines.append(
            f"{num:>6} {fmt(lr.container_s):>9} {fmt(lr.startup_exec_s)} {fmt(lr.menu_settle_s)} "
            f"{fmt(lr.startup_total_s)} {fmt(lr.metric('cold_load_s'))} {fmt(lr.metric('warm_reload_s'))} "
            f"{fmt(lr.metric('cross_map_load_s'))} {lr.console_lines:>9}"
        )

    summary = result.summary()
    if summary:
        lines.append(f"\nSummary over {len(result.good)} launch(es):")
        for metric, label in LOAD_METRIC_LABELS:
            if metric not in summary:
                continue
            row = summary[metric]
            spread = f" (sd {row['sd']:.3f}s)" if row.get("sd") is not None else ""
            lines.append(f"  {label:<28}: {row['mean']:>7.3f}s{spread}")

    lines.append(
        "\nnote: tf2bench adds -insecure and -insert_search_path (~0.66s constant overhead on Linux "
        "due to Source's 110 ms CJobThread::Wait search-path stall); A/B deltas cancel this."
    )
    return "\n".join(lines)


def format_compare_table(payload: dict) -> str:
    """Human-readable table for ``tf2bench loadtime compare``."""
    lines = [
        f"Loadtime compare ({payload['pairs']} paired launch(es)) "
        f"demos={payload['demos'] or ['startup-only']} reloads={payload['reloads']}"
    ]
    lines.append(
        f"  {'pair':>4} {'order':<11} {'base start':>10} {'cand start':>10} "
        f"{'base cold':>10} {'cand cold':>10} {'base warm':>10} {'cand warm':>10}"
    )
    def fmt(val: float | None) -> str:
        return f"{val:>9.3f}s" if val is not None else f"{'-':>10}"

    for rec in payload["pair_records"]:
        order_str = "->".join(s[:4] for s in rec["order"])
        lines.append(
            f"  {rec['pair']:>4} {order_str:<11} {fmt(rec['baseline_startup_total_s'])} "
            f"{fmt(rec['candidate_startup_total_s'])} {fmt(rec['baseline_cold_load_s'])} "
            f"{fmt(rec['candidate_cold_load_s'])} {fmt(rec['baseline_warm_reload_s'])} "
            f"{fmt(rec['candidate_warm_reload_s'])}"
        )

    lines.append("\nPaired deltas (negative = candidate faster):")
    b_sum = payload["baseline"]["summary"]
    c_sum = payload["candidate"]["summary"]
    deltas = payload["paired_delta"]
    for metric, label in LOAD_METRIC_LABELS:
        if metric not in deltas:
            continue
        d = deltas[metric]
        b_mean = b_sum[metric]["mean"]
        c_mean = c_sum[metric]["mean"]
        pct_str = f", {d['pct']:+.1f}%" if d["pct"] is not None else ""
        ci = (
            f" (95% CI [{d['ci95_low_s']:+.3f}s, {d['ci95_high_s']:+.3f}s])"
            if d["ci95_low_s"] is not None else ""
        )
        lines.append(f"  {label:<28}: {b_mean:>7.3f}s -> {c_mean:>7.3f}s ({d['delta_s']:+.3f}s{pct_str}){ci}")

    if payload.get("base_timelog") and payload.get("cand_timelog"):
        lines.append("")
        lines.append(timelog.format_diff(
            timelog.TimelogReport.from_json(payload["base_timelog"]),
            timelog.TimelogReport.from_json(payload["cand_timelog"]),
        ))
    return "\n".join(lines)


def metric_object(result: LoadBenchResult, ctx: bench.Context | None = None) -> dict:
    """Build a schedbench-compatible JSON metric object for a load-time benchmark."""
    from . import __version__

    metrics: dict[str, dict] = {}
    summary = result.summary()
    for key, _label in LOAD_METRIC_LABELS:
        if key in summary and math.isfinite(summary[key]["mean"]):
            metrics[key] = {"value": summary[key]["mean"], "unit": "s", "direction": "lower"}
    good = result.good
    details: dict = {
        "tool": f"tf2bench {__version__}",
        "method": "startup and demo load wall-clock milestones"
                  + (" + COM_TimestampedLog (-profile)" if result.spec.profile else ""),
        "demos": [d.name for d in result.spec.demos],
        "reloads": result.spec.reloads,
        "startup_only": result.spec.startup_only,
        "keep_preloader": result.spec.keep_preloader,
        "profile": result.spec.profile,
        "launches": len(result.launches),
        "launches_ok": len(good),
        "overrides": dict(result.spec.overrides),
        "cvars": dict(result.spec.cvars),
        "mods": [str(m) for m in result.spec.mods],
        "summary": summary,
        "per_launch_startup_total_s": result.launch_values("startup_total_s"),
        "per_launch_cold_load_s": result.launch_values("cold_load_s"),
        "per_launch_warm_reload_s": result.launch_values("warm_reload_s"),
        "warnings": [w for lr in result.launches for w in lr.warnings],
        "errors": [lr.error for lr in result.launches if lr.error],
        "out_dir": result.out_dir,
    }
    if ctx is not None:
        details.update(game_build=ctx.inst.build_id, mastercomfig=ctx.comfig.version)
    return {"metrics": metrics, "details": details}
