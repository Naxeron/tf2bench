"""Benchmark configurations: start the game, play a demo in real time, measure a window.

A launch is a sequence of *segments*. Each segment is one configuration: the first is applied
on startup (via optional mastercomfig module overrides and/or cvars), and later segments are
applied in the main menu between demo playbacks. Every segment plays the demo once as a fast,
discarded warm-up and then ``passes`` times at normal speed.

Demo action files make the engine print markers at exact ticks; MangoHud logs every presented
frame between them. See ``docs/methodology.md`` for why this uses real-time playback rather
than ``timedemo``.
"""

from __future__ import annotations

import datetime
import gzip
import json
import os
import random
import shutil
import signal
import subprocess
import tempfile
import time
from bisect import bisect_left
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Sequence

from . import client_trace, demo as demo_files
from . import guard, launch, mastercomfig, stats, steam, vpk, vprof
from .capture import mangohud, markers
from .errors import ConfigError, MeasurementError, Tf2benchError

CONSOLE_LOG = "tf2bench_console.log"
RUN_CFG = "tf2bench_run"
DEFAULT_START_TICK = 200
PRE_TICKS = 100                  # frame logging starts this many ticks before the window
TAIL_TICKS = 100                 # the pass ends this many ticks after the window
SEEK_LEAD_TICKS = 300            # fast-skip to this many ticks before start when slicing mid-match windows
MIN_WINDOW_TICKS = 400
REALTIME_TOLERANCE = 0.002       # window wall time may differ from tick time by this fraction
LOAD_SECONDS = 45.0              # generous allowance for one map load
METRIC_NAMES = ("avg_fps", "low_1pct_fps", "low_0p1pct_fps", "frametime_p99_ms", "frametime_max_ms")
FORCED_MODULES: dict[str, str] = {"fpscap": "unlimited", "vsync": "off"}
FORCED_CVARS: dict[str, str] = {"fps_max": "0", "mat_vsync": "0"}
Progress = Callable[[str, dict], None]


@dataclass(frozen=True)
class Segment:
    """One configuration measured inside a launch."""

    overrides: dict[str, str] = field(default_factory=dict)   # module=level, applied after the user's modules.cfg
    cvars: dict[str, str] = field(default_factory=dict)       # raw console variables set after mastercomfig ran
    passes: int = 1                                           # measured playbacks at normal speed
    label: str = ""


@dataclass(frozen=True)
class BenchSpec:
    """What to measure in one launch."""

    demo: Path
    segments: tuple[Segment, ...] = (Segment(),)
    warmup_scale: float = 4.0        # demo_timescale of each segment's discarded first pass; 0 skips it
    start_tick: int | None = None
    end_tick: int | None = None
    mute: bool = False
    launch_args: tuple[str, ...] | None = None    # None: the user's own Steam launch options
    launch_env: dict[str, str] | None = None      # None: ctx.launch_options.env when launch_args is None, else {}
    extra_args: tuple[str, ...] = ()
    extra_env: dict[str, str] = field(default_factory=dict)
    startup_timeout: float = 150.0
    mods: tuple[Path, ...] = ()      # mod directories or .vpk files mounted ahead of tf/custom and base VPKs
    vprof: bool = False              # capture Source VPROF CPU breakdown during measured passes
    game_dir: Path | None = None     # custom -game directory (e.g. instrumented client.so profiling target)
    client_trace: bool = False       # capture per-frame/HUD/particle CSV trace from instrumented client.so
    perf: bool = False               # record user-space perf samples during measured pass windows

    @property
    def total_passes(self) -> int:
        return sum(segment.passes for segment in self.segments)

    def segment_of(self, pass_index: int) -> int:
        """1-based segment that measured pass ``pass_index`` (1-based, counted across the launch) belongs to."""
        seen = 0
        for number, segment in enumerate(self.segments, 1):
            seen += segment.passes
            if pass_index <= seen:
                return number
        raise IndexError(pass_index)


@dataclass
class PassResult:
    index: int                       # 1-based, counted across the whole launch
    segment: int                     # 1-based segment this pass measured
    metrics: dict[str, float]
    telemetry: dict[str, float | None]
    window_seconds: float            # START..END as tf2bench saw the markers
    nominal_seconds: float           # the same span in demo ticks
    engine_fps: float | None         # the engine's own figure for tick 100 to the end of the pass
    anchor_slack_ms: float | None    # upper bound on how far the frame log's clock anchor can be off
    frame_log: str | None
    vprof: dict | None = None        # parsed VPROF report when BenchSpec.vprof is enabled
    client_trace: dict | None = None # parsed client.so trace + MangoHud spike correlation
    perf: dict | None = None         # perf report top symbols when BenchSpec.perf is enabled


@dataclass
class LaunchResult:
    ok: bool
    error: str | None
    passes: list[PassResult]
    levels: dict[str, str]           # module levels the game reported after startup
    warnings: list[str]
    started_at: str
    started_epoch: float
    startup_seconds: float | None
    duration_seconds: float
    session_dir: str

    def metric(self, name: str, segment: int | None = None) -> float | None:
        """Mean of one metric over the measured passes (of one segment, or of the launch)."""
        return stats.mean_finite([p.metrics[name] for p in self.passes
                                  if name in p.metrics and (segment is None or p.segment == segment)])

    def to_json(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class Context:
    """Facts about this machine, discovered once per invocation."""

    inst: steam.Installation
    comfig: mastercomfig.Mastercomfig | None
    user: mastercomfig.UserConfig
    launch_options: steam.LaunchOptions

    @classmethod
    def discover(cls) -> "Context":
        inst = steam.discover()
        comfig = mastercomfig.discover(inst.tf_dir)
        user = mastercomfig.read_user_config(inst.tf_dir) if comfig is not None else mastercomfig.UserConfig("", {}, None)
        return cls(inst, comfig, user, steam.user_launch_options(inst.steam_root))


def forced_overrides(comfig: mastercomfig.Mastercomfig | None) -> dict[str, str]:
    """Mastercomfig overrides always applied to FPS benchmarks when mastercomfig is installed."""
    if comfig is None:
        return {}
    return {k: v for k, v in FORCED_MODULES.items() if k in comfig.modules and v in comfig.modules[k]}


def validate_overrides(comfig: mastercomfig.Mastercomfig | None, selection: dict[str, str]) -> None:
    """Validate mastercomfig module overrides, or reject them when mastercomfig is absent."""
    if not selection:
        return
    if comfig is None:
        raise ConfigError("mastercomfig is not installed; --set requires mastercomfig (use --cvar instead).")
    comfig.validate(selection)


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def prepare_work_dir(inst: steam.Installation, session_dir: Path, control_name: str, *,
                     game_dir: Path | None = None, tmp_prefix: str = "tf2b-") -> Path:
    """Pick the scratch directory for overlay/mod staging (respecting Flatpak and Source's 512-byte cmdline cap)."""
    fp_home = inst.flatpak_home
    if fp_home is not None:
        work_dir = fp_home / ".cache" / "tf2bench" / control_name
    elif game_dir is not None and not steam.IS_WINDOWS:
        work_dir = Path(tempfile.mkdtemp(prefix=tmp_prefix))
    else:
        work_dir = session_dir
    work_dir.mkdir(parents=True, exist_ok=True)
    return work_dir


def guarded_paths(tf_dir: Path, game_dir: Path | None = None, extra: Sequence[Path] = ()) -> list[Path]:
    """Config files to protect under ``guard.Guard`` across ``tf_dir``, optional ``game_dir``, and extras."""
    paths = guard.guarded_files(tf_dir)
    if game_dir is not None and game_dir.resolve() != tf_dir.resolve():
        paths.extend(guard.guarded_files(game_dir))
    paths.extend(extra)
    return paths


def resolve_user_launch(ctx: Context, launch_args: tuple[str, ...] | None, launch_env: dict[str, str] | None, *,
                        strip_preloader: bool = True, mute: bool = False) -> tuple[list[str], list[str], dict[str, str]]:
    """Resolve user launch args/env, optional preloader stripping, and Linux dummy audio silencing."""
    raw_user_args = launch_args if launch_args is not None else ctx.launch_options.args
    if strip_preloader:
        user_args, stripped = launch.strip_conflicting_user_args(raw_user_args, ctx.inst.tf_dir)
    else:
        user_args, stripped = list(raw_user_args), []
    user_env = (launch_env if launch_env is not None
                else ({} if launch_args is not None else ctx.launch_options.env))
    # Silence through SDL's dummy audio device: the engine still mixes every sound, nothing is heard.
    silence = {"SDL_AUDIODRIVER": "dummy"} if mute and not steam.IS_WINDOWS else {}
    return user_args, stripped, {**user_env, **silence}


def validate_mods(mods: Sequence[Path]) -> None:
    for mod in mods:
        resolved = Path(mod).expanduser()
        if not (resolved.is_dir() or (resolved.is_file() and resolved.suffix.lower() == ".vpk")):
            raise ConfigError(f"Mod path must be an existing directory or .vpk file: {mod}")


def preflight_host(ctx: Context) -> None:
    """Verify Steam is running, Flatpak launcher is reachable, and no TF2 instance is active."""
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


def window_ticks(header: demo_files.DemoHeader, spec: BenchSpec) -> tuple[int, int]:
    """Resolve and validate the measured tick window for a demo."""
    start = spec.start_tick if spec.start_tick is not None else DEFAULT_START_TICK
    end = spec.end_tick if spec.end_tick is not None else ((header.ticks - 200) // 100) * 100
    if start < PRE_TICKS + 50:
        raise ConfigError(f"The window must start at tick {PRE_TICKS + 50} or later (the demo is still settling before).")
    if end - start < MIN_WINDOW_TICKS:
        raise ConfigError(f"The measured window is {end - start} ticks; it needs at least {MIN_WINDOW_TICKS}.")
    if end + TAIL_TICKS > header.ticks - 30:
        raise ConfigError(f"The window must end by tick {header.ticks - 30 - TAIL_TICKS}; the demo has {header.ticks} ticks.")
    return start, end


def _stage_file(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(source, target)
    except OSError:
        shutil.copyfile(source, target)


def stage_demo(source: Path, target: Path) -> None:
    _stage_file(source, target)


def _is_vgui_custom_mod_path(rel_posix: str) -> bool:
    """True for VGUI layout files TF2 only loads from ``custom_mod`` (tf/custom/*), not -insert_search_path."""
    low = rel_posix.lower()
    return low.startswith("resource/ui/") or low in ("scripts/hudlayout.res", "resource/gamemenu.res")


def _safe_slug(name: str) -> str:
    cleaned = "".join(ch if (ch.isalnum() or ch in "._-") else "_" for ch in name)
    return cleaned.strip("._") or "mod"


def stage_mods(mods: tuple[Path, ...], work_dir: Path, tf_dir: Path, control_name: str) -> tuple[list[Path], list[Path]]:
    """Stage mod directories/.vpks into the sandbox work_dir, and mirror HUD .res files into guarded tf/custom.

    Multiple loose mod directories are merged into a single staged directory (earlier ``--mod`` wins on
    collision, matching ``-insert_search_path`` left-to-right precedence) so Source's 512-byte command-line
    limit is never exceeded when stacking several mods.
    """
    extra_search_paths: list[Path] = []
    temp_custom_dirs: list[Path] = []
    if not mods:
        return extra_search_paths, temp_custom_dirs

    mods_root = work_dir / "mods"
    mods_root.mkdir(parents=True, exist_ok=True)
    custom_root = tf_dir / "custom"
    merged_dir: Path | None = None
    merged_seen: set[str] = set()
    hud_dir: Path | None = None
    hud_seen: set[str] = set()
    hud_info_written = False

    def ensure_hud_dir() -> Path:
        nonlocal hud_dir
        if hud_dir is None:
            hud_dir = custom_root / f"!00_tf2bench_{control_name}"
            hud_dir.mkdir(parents=True, exist_ok=True)
            temp_custom_dirs.append(hud_dir)
        return hud_dir

    for idx, raw_mod in enumerate(mods, 1):
        mod = Path(raw_mod).expanduser().resolve()
        slug = _safe_slug(mod.name)
        if mod.is_dir():
            if merged_dir is None:
                merged_dir = mods_root / "merged"
                merged_dir.mkdir(parents=True, exist_ok=True)
                extra_search_paths.append(merged_dir)
            hud_files: list[tuple[Path, Path]] = []
            info_vdf_src: Path | None = None
            for src in mod.rglob("*"):
                if not src.is_file():
                    continue
                rel = src.relative_to(mod)
                if src.name.lower() == "sound.cache":
                    continue
                rel_posix = rel.as_posix()
                rel_key = rel_posix.lower()
                if rel_key not in merged_seen:
                    _stage_file(src, merged_dir / rel)
                    merged_seen.add(rel_key)
                if rel_key == "info.vdf":
                    info_vdf_src = src
                elif _is_vgui_custom_mod_path(rel_posix) and rel_key not in hud_seen:
                    hud_files.append((src, rel))
                    hud_seen.add(rel_key)
            if hud_files:
                target_hud = ensure_hud_dir()
                if not hud_info_written:
                    if info_vdf_src is not None:
                        _stage_file(info_vdf_src, target_hud / "info.vdf")
                    else:
                        (target_hud / "info.vdf").write_text('"tf2bench_mod"\n{\n\t"ui_version"\t"3"\n}\n', encoding="utf-8")
                    hud_info_written = True
                for src, rel in hud_files:
                    _stage_file(src, target_hud / rel)
        elif mod.is_file() and mod.suffix.lower() == ".vpk":
            vpk_stage = mods_root / f"{idx:02d}_{slug}"
            vpk_stage.mkdir(parents=True, exist_ok=True)
            staged_vpk = vpk_stage / mod.name
            _stage_file(mod, staged_vpk)
            if mod.name.lower().endswith("_dir.vpk"):
                prefix = mod.name[:-len("_dir.vpk")]
                for sibling in sorted(mod.parent.glob(f"{prefix}_*.vpk")):
                    if sibling.name != mod.name and sibling.is_file():
                        _stage_file(sibling, vpk_stage / sibling.name)
            extra_search_paths.append(staged_vpk)
            try:
                archive = vpk.VpkFile(mod)
                hud_entries = [name for name in archive.names()
                               if _is_vgui_custom_mod_path(name) and name.lower() not in hud_seen]
                if hud_entries:
                    target_hud = ensure_hud_dir()
                    if not hud_info_written:
                        if "info.vdf" in archive:
                            (target_hud / "info.vdf").write_bytes(archive.read("info.vdf"))
                        else:
                            (target_hud / "info.vdf").write_text('"tf2bench_mod"\n{\n\t"ui_version"\t"3"\n}\n', encoding="utf-8")
                        hud_info_written = True
                    for entry in hud_entries:
                        hud_seen.add(entry.lower())
                        out_path = target_hud / entry
                        out_path.parent.mkdir(parents=True, exist_ok=True)
                        out_path.write_bytes(archive.read(entry))
            except (ValueError, OSError):
                pass
        else:
            raise ConfigError(f"Mod path must be an existing directory or .vpk file: {raw_mod}")

    return extra_search_paths, temp_custom_dirs


def _first_demo(spec: BenchSpec, segment: int) -> str:
    """Name of the demo a segment starts with: its warm-up, or its first measured pass."""
    if spec.warmup_scale > 0:
        return f"tf2bench_w{segment}"
    return f"tf2bench_p{sum(s.passes for s in spec.segments[:segment - 1]) + 1}"


def validate_game_dir(game_dir: Path | None) -> Path | None:
    """Validate an optional custom ``-game`` directory for profiling launches."""
    if game_dir is None:
        return None
    resolved = Path(game_dir).expanduser().resolve()
    if not resolved.is_dir():
        raise ConfigError(f"Custom game directory not found: {game_dir}")
    if not (resolved / "gameinfo.txt").is_file():
        raise ConfigError(f"Custom game directory is missing gameinfo.txt: {resolved}")
    client_rel = Path("bin/x64/client.dll") if steam.IS_WINDOWS else Path("bin/linux64/client.so")
    if not (resolved / client_rel).is_file():
        raise ConfigError(f"Custom game directory is missing {client_rel}: {resolved}")
    if resolved.name != "tf":
        raise ConfigError(
            f"Custom game directory basename must be 'tf' so retail TF2 demos pass COM_CheckGameDirectory "
            f"(got {resolved.name!r} at {resolved})."
        )
    return resolved


def build_overlay(ctx: Context, spec: BenchSpec, overlay: Path, header: demo_files.DemoHeader,
                  start: int, end: int, *, trace_dir: Path | None = None) -> None:
    """Write the throwaway search-path directory that carries this launch's configurations."""
    cfg_dir = overlay / "cfg"
    first = spec.segments[0]
    has_comfig = ctx.comfig is not None
    if has_comfig:
        (cfg_dir / "overrides").mkdir(parents=True)
        (cfg_dir / "overrides" / "modules.cfg").write_text(
            mastercomfig.render_modules_cfg(ctx.user.modules_text, first.overrides), encoding="utf-8")
        # mastercomfig runs this file whenever it applies its "game overrides" (on class spawn).
        own_overrides = ctx.inst.tf_dir / "cfg" / "overrides" / "game_overrides.cfg"
        existing = own_overrides.read_text(encoding="utf-8", errors="replace") if own_overrides.is_file() else ""
        (cfg_dir / "overrides" / "game_overrides.cfg").write_text(
            existing.rstrip("\n") + f"\necho {markers.token('GO')}\n", encoding="utf-8")
    else:
        cfg_dir.mkdir(parents=True, exist_ok=True)

    # Neutralize casual-pre-loader's cfg/w/config.cfg (map itemtest; disconnect) even if invoked via autoexec.cfg.
    (cfg_dir / "w").mkdir(exist_ok=True)
    (cfg_dir / "w" / "config.cfg").write_text("// Disabled by tf2bench overlay during demo playback.\n", encoding="utf-8")

    if has_comfig:
        lines = [f"echo {markers.token('BEGIN')}", "module_levels", f"echo {markers.token('LEVELS', 1)}"]
        first_cvars = first.cvars
    else:
        lines = [f"echo {markers.token('BEGIN')}"]
        first_cvars = {**FORCED_CVARS, **first.cvars}
    lines += [f"{name} {value}" for name, value in first_cvars.items()]
    if spec.mute and steam.IS_WINDOWS:
        lines.append("volume 0")          # no dummy audio device there; this may skip some mixing work
    lines.append(f"playdemo {_first_demo(spec, 1)}")
    (cfg_dir / f"{RUN_CFG}.cfg").write_text("\n".join(lines) + "\n", encoding="utf-8")
    for number, segment in enumerate(spec.segments[1:], 2):
        # Applied in the main menu between playbacks.
        if has_comfig:
            lines = [f"{module}={level}" for module, level in segment.overrides.items()]
            lines += ["run_modules", *(f"{name} {value}" for name, value in segment.cvars.items()),
                      f"echo {markers.token('APPLY', number)}", "module_levels", f"echo {markers.token('LEVELS', number)}",
                      f"playdemo {_first_demo(spec, number)}"]
        else:
            lines = [*(f"{name} {value}" for name, value in segment.cvars.items()),
                     f"echo {markers.token('APPLY', number)}",
                     f"playdemo {_first_demo(spec, number)}"]
        (cfg_dir / f"tf2bench_seg{number}.cfg").write_text("\n".join(lines) + "\n", encoding="utf-8")

    last = end + TAIL_TICKS
    seek_target = (start - SEEK_LEAD_TICKS) if start > SEEK_LEAD_TICKS + 100 else None
    # SourceTV demos have no local player, so no class config runs mastercomfig's overrides for us.
    settle = [demo_files.Action(10, "run_game_overrides")] if (has_comfig and not header.is_pov) else []
    pass_index = 0
    for number, segment in enumerate(spec.segments, 1):
        if spec.warmup_scale > 0:
            stage_demo(spec.demo, overlay / f"tf2bench_w{number}.dem")
            warmup_actions = list(settle)
            if seek_target is not None:
                warmup_actions.append(demo_files.Action(20, f"demo_gototick {seek_target} 0 0"))
                warmup_actions.append(demo_files.Action(seek_target + 10, f"demo_timescale {spec.warmup_scale:g}"))
            else:
                warmup_actions.append(demo_files.Action(30, f"demo_timescale {spec.warmup_scale:g}"))
            warmup_actions.append(demo_files.Action(last, f"demo_timescale 1; disconnect; playdemo tf2bench_p{pass_index + 1}"))
            (overlay / f"tf2bench_w{number}.vdm").write_text(demo_files.render_actions(warmup_actions), encoding="utf-8")
        for repeat in range(1, segment.passes + 1):
            pass_index += 1
            if repeat < segment.passes:
                chain = f"disconnect; developer 0; playdemo tf2bench_p{pass_index + 1}"
            elif number < len(spec.segments):
                chain = f"disconnect; developer 0; exec tf2bench_seg{number + 1}"
            else:
                chain = f"disconnect; developer 0; echo {markers.token('DONE')}"
            stage_demo(spec.demo, overlay / f"tf2bench_p{pass_index}.dem")
            pass_actions = [
                demo_files.Action(5, "demo_timescale 1"),
            ]
            if seek_target is not None:
                pass_actions.append(demo_files.Action(20, f"demo_gototick {seek_target} 0 0"))
            pass_actions.append(demo_files.Action(start - PRE_TICKS, f"echo {markers.token('PRE', pass_index)}"))
            start_cmds = [f"echo {markers.token('START', pass_index)}"]
            end_cmds = [f"echo {markers.token('END', pass_index)}"]
            if spec.client_trace and trace_dir is not None:
                prefix = ctx.inst.sandbox_path(trace_dir / f"client_trace_p{pass_index}")
                start_cmds.append(f"tf2bench_trace_start {prefix}")
                end_cmds.insert(0, "tf2bench_trace_stop")
            if spec.vprof:
                # Separate ticks are mandatory: vprof_* are DEFERRED_CON_COMMAND sharing one slot per frame.
                pass_actions.append(demo_files.Action(start - 40, "vprof_on"))
                start_cmds.append("vprof_reset")
                end_cmds.append("vprof_generate_report")
                pass_actions.append(demo_files.Action(start, "; ".join(start_cmds)))
                pass_actions.append(demo_files.Action(end, "; ".join(end_cmds)))
                pass_actions.append(demo_files.Action(end + 25, "vprof_generate_report_hierarchy"))
                pass_actions.append(demo_files.Action(end + 50, "vprof_off"))
                pass_actions.append(demo_files.Action(end + 70, "developer 1"))
            else:
                pass_actions.append(demo_files.Action(start, "; ".join(start_cmds)))
                pass_actions.append(demo_files.Action(end, "; ".join(end_cmds)))
                # "developer 1" makes the engine print its own frame count when playback stops.
                pass_actions.append(demo_files.Action(end + TAIL_TICKS // 2, "developer 1"))
            pass_actions.append(demo_files.Action(last, chain))
            (overlay / f"tf2bench_p{pass_index}.vdm").write_text(demo_files.render_actions(settle + pass_actions), encoding="utf-8")


def preflight(ctx: Context, spec: BenchSpec) -> None:
    """Refuse to start when the launch cannot work; raises ConfigError with what to do."""
    if not spec.demo.is_file():
        raise ConfigError(f"Demo file not found: {spec.demo}")
    validate_mods(spec.mods)
    validate_game_dir(spec.game_dir)
    if spec.client_trace and spec.game_dir is None:
        raise ConfigError("--client-trace requires --game-dir pointing to the instrumented client.so mod directory.")
    if spec.perf:
        if steam.IS_WINDOWS:
            raise ConfigError("--perf is only supported on Linux.")
        if shutil.which("perf") is None:
            raise ConfigError("perf is not installed in PATH.")
        if hasattr(os, "geteuid") and os.geteuid() != 0:
            try:
                paranoid = int(Path("/proc/sys/kernel/perf_event_paranoid").read_text(encoding="utf-8").strip())
            except (OSError, ValueError):
                paranoid = None
            if paranoid is not None and paranoid >= 2:
                raise ConfigError(
                    f"kernel.perf_event_paranoid is {paranoid}, which blocks unprivileged perf record; "
                    "run 'sudo sysctl kernel.perf_event_paranoid=1' (or grant CAP_PERFMON) to use --perf."
                )
    if not spec.segments or any(segment.passes < 1 for segment in spec.segments):
        raise ConfigError("Every segment needs at least one measured pass")
    first = spec.segments[0]
    for segment in spec.segments:
        validate_overrides(ctx.comfig, segment.overrides)
        if set(segment.overrides) != set(first.overrides) or set(segment.cvars) != set(first.cvars):
            raise ConfigError("Every segment of a launch must set the same modules and console variables, "
                              "otherwise a value from an earlier segment would silently carry over")
    if steam.IS_WINDOWS:
        raise ConfigError("Benchmark launches are not supported on Windows yet: frame capture through PresentMon "
                          "is not wired up (see tf2bench/capture/presentmon.py).")
    runtime_branch = steam.flatpak_runtime_branch() if ctx.inst.is_flatpak else None
    if not mangohud.installed(flatpak=ctx.inst.is_flatpak, runtime_branch=runtime_branch):
        if ctx.inst.is_flatpak:
            suffix = f"//{runtime_branch[1]}" if runtime_branch else ""
            raise ConfigError(
                f"MangoHud Flatpak Vulkan layer is not installed; install {mangohud.FLATPAK_MANGOHUD_EXT}{suffix}."
            )
        raise ConfigError("MangoHud is not installed; tf2bench needs it to record frame times.")
    preflight_host(ctx)
    if ctx.inst.is_flatpak:
        bus = steam.flatpak_launcher_bus(ctx.inst)
        if bus and ctx.inst.launch_client is not None and not mangohud.flatpak_mounted(ctx.inst.launch_client, bus):
            raise ConfigError(
                "MangoHud Flatpak Vulkan layer is installed on disk, but not loaded in the running Steam instance; "
                "restart Steam so Flatpak mounts it."
            )


def estimate_seconds(spec: BenchSpec, header: demo_files.DemoHeader, startup: float = 26.0) -> float:
    """Roughly how long a launch takes: startup, then per segment a warm-up and its passes."""
    _start, end = window_ticks(header, spec)
    tick = round(header.tick_interval, 6) or 0.015
    play = (end + TAIL_TICKS) * tick
    total = startup
    for segment in spec.segments:
        if spec.warmup_scale > 0:
            total += play / spec.warmup_scale + 5.0
        total += segment.passes * (play + 5.0)
    return total


def run_launch(ctx: Context, spec: BenchSpec, session_dir: Path, progress: Progress | None = None) -> LaunchResult:
    """Run one launch and return what it measured. Never leaves the game running.

    Problems with the request raise ConfigError before anything starts. A launch that starts
    but cannot be trusted comes back with ``ok=False`` and the reason in ``error``.
    """
    notify = progress or (lambda _event, _data: None)
    session_dir = Path(session_dir).resolve()      # the container and the game need absolute paths
    header = demo_files.read_header(spec.demo)
    start, end = window_ticks(header, spec)
    tick = round(header.tick_interval, 6) or 0.015
    nominal = (end - start) * tick
    preflight(ctx, spec)

    game_dir = validate_game_dir(spec.game_dir)
    session_dir.mkdir(parents=True, exist_ok=True)
    control_name = f"tf2bench-{os.getpid()}-{int(time.time() * 1000) % 100000000}"
    work_dir = prepare_work_dir(ctx.inst, session_dir, control_name, game_dir=game_dir, tmp_prefix="tf2b-")
    overlay = work_dir / launch.OVERLAY_MARK
    if overlay.exists():
        shutil.rmtree(overlay)
    trace_dir = (work_dir / "trace") if spec.client_trace else None
    if trace_dir is not None:
        if trace_dir.exists():
            shutil.rmtree(trace_dir)
        trace_dir.mkdir(parents=True, exist_ok=True)
    build_overlay(ctx, spec, overlay, header, start, end, trace_dir=trace_dir)
    extra_search_paths, temp_custom_dirs = stage_mods(spec.mods, work_dir, ctx.inst.tf_dir, control_name)
    try:
        frames_dir = work_dir / "mangohud"
        if frames_dir.exists():
            shutil.rmtree(frames_dir)
        frames_dir.mkdir()
        config_text = mangohud.config_text(ctx.inst.sandbox_path(frames_dir), control_name)
        config_path = work_dir / "mangohud.conf"
        config_path.write_text(config_text, encoding="utf-8")
        if work_dir != session_dir:
            (session_dir / "mangohud.conf").write_text(config_text, encoding="utf-8")
        user_args, stripped_preload_args, base_env = resolve_user_launch(
            ctx, spec.launch_args, spec.launch_env, strip_preloader=True, mute=spec.mute,
        )
        plan = launch.plan_launch(
            ctx.inst, overlay=overlay, session_dir=work_dir, user_args=user_args, console_log=CONSOLE_LOG,
            exec_cfg=RUN_CFG, extra_args=spec.extra_args,
            extra_env={**base_env, **mangohud.environment(ctx.inst.sandbox_path(config_path)),
                       **spec.extra_env},
            extra_search_paths=extra_search_paths, game_dir=game_dir)
    except BaseException:
        for temp_dir in temp_custom_dirs:
            shutil.rmtree(temp_dir, ignore_errors=True)
        if work_dir != session_dir:
            shutil.rmtree(work_dir, ignore_errors=True)
        raise
    console_root = game_dir if game_dir is not None else ctx.inst.tf_dir
    console_path = console_root / CONSOLE_LOG
    console_path.unlink(missing_ok=True)

    started_at, started_epoch = utc_now(), time.time()
    began = time.monotonic()
    warnings: list[str] = []
    if stripped_preload_args:
        warnings.append(
            f"ignored map-preload launch option(s) during benchmark: {', '.join(stripped_preload_args)}"
        )
    if not steam.IS_WINDOWS and "-vulkan" not in (*user_args, *spec.extra_args):
        warnings.append("launch options do not include -vulkan; MangoHud's Vulkan layer only captures frames with -vulkan")
    error: str | None = None
    startup_seconds: float | None = None
    levels: dict[str, str] = {}
    command_sent: dict[int, float] = {}
    confirmed: dict[int, float | None] = {}
    total = spec.total_passes
    tail = markers.LogTail(console_path)
    control = mangohud.Control(control_name)
    pass_seconds = (end + TAIL_TICKS) * tick
    overall_deadline = began + spec.startup_timeout + estimate_seconds(spec, header) + LOAD_SECONDS * (total + len(spec.segments))
    quiet_limit = max(spec.startup_timeout, pass_seconds + 2 * LOAD_SECONDS)

    guarded = guarded_paths(ctx.inst.tf_dir, game_dir)

    active_perf: tuple[int, subprocess.Popen] | None = None

    def stop_perf() -> None:
        nonlocal active_perf
        if active_perf is None:
            return
        _idx, proc = active_perf
        active_perf = None
        if proc.poll() is None:
            try:
                proc.send_signal(signal.SIGINT)
                proc.wait(timeout=10.0)
            except (OSError, subprocess.TimeoutExpired):
                proc.kill()
                proc.wait(timeout=3.0)

    with launch.CleanupShield() as shield, guard.Guard(guarded, temp_dirs=temp_custom_dirs):
        guard.sync_game_dir_configs(ctx.inst.tf_dir, game_dir)
        game = launch.GameProcess(plan, ctx.inst, session_dir / "game.stdout", session_dir / "game.stderr")
        notify("launched", {"session": str(session_dir)})
        try:
            last_activity = time.monotonic()
            pending_stop: tuple[int, float] | None = None
            finished = False
            checked_length = 0
            while error is None:
                now = time.monotonic()
                if pending_stop and now >= pending_stop[1]:
                    confirmed[pending_stop[0]] = control.stop_logging()
                    pending_stop = None
                    if finished:
                        break
                for marker in tail.poll():
                    last_activity = marker.seen
                    if marker.kind == "BEGIN":
                        startup_seconds = marker.seen - began
                        notify("started", {"seconds": startup_seconds})
                    elif marker.kind == "APPLY" and marker.index is not None and ctx.comfig is None:
                        notify("segment", {"index": marker.index, "of": len(spec.segments)})
                    elif marker.kind == "LEVELS" and marker.index is not None and ctx.comfig is not None:
                        opening = ("BEGIN", None) if marker.index == 1 else ("APPLY", marker.index)
                        echoed = mastercomfig.parse_level_echo(
                            (tail.between(opening, ("LEVELS", marker.index)) or "").split(), ctx.comfig)
                        if marker.index == 1:
                            levels = echoed
                        wanted = spec.segments[marker.index - 1].overrides
                        wrong = {m: echoed.get(m) for m, lv in wanted.items() if echoed.get(m) != lv}
                        if wrong:
                            error = f"The game did not apply the module levels of segment {marker.index}: {wrong}"
                        elif marker.index > 1:
                            notify("segment", {"index": marker.index, "of": len(spec.segments)})
                    elif marker.kind == "PRE" and marker.index is not None:
                        try:
                            command_sent[marker.index] = control.start_logging()
                        except (MeasurementError, OSError) as exc:
                            error = f"Could not start frame logging: {exc}"
                    elif marker.kind == "START" and marker.index is not None:
                        if spec.perf:
                            stop_perf()
                            pids = steam.game_pids(ctx.inst.game_root)
                            if pids:
                                perf_out = session_dir / f"perf_p{marker.index}.data"
                                perf_err = session_dir / f"perf_p{marker.index}.stderr"
                                try:
                                    with perf_err.open("wb") as err_fp:
                                        proc = subprocess.Popen(
                                            ["perf", "record", "-e", "cycles:u", "-F", "997",
                                             "-g", "--call-graph", "fp", "-p", str(pids[0]), "-o", str(perf_out)],
                                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err_fp,
                                        )
                                    active_perf = (marker.index, proc)
                                except OSError as exc:
                                    warnings.append(f"pass {marker.index}: failed to start perf: {exc}")
                            else:
                                warnings.append(f"pass {marker.index}: could not find game PID for perf")
                    elif marker.kind == "END" and marker.index is not None:
                        stop_perf()
                        pending_stop = (marker.index, marker.seen + 0.3)
                        notify("pass", {"index": marker.index, "of": total})
                    elif marker.kind == "DONE":
                        finished = True
                if finished and pending_stop is None:
                    break
                if error is None:
                    if game.poll() is not None:
                        error = f"The game exited on its own (status {game.poll()}) before the run finished"
                    elif len(tail.text) != checked_length and tail.fatal():
                        error = f"The game could not play the demo: {tail.fatal()}"
                    elif now > overall_deadline or now - last_activity > quiet_limit:
                        waiting = "the game to start" if startup_seconds is None else "the next demo marker"
                        error = f"Timed out waiting for {waiting}"
                checked_length = len(tail.text)
                time.sleep(0.002)
        except KeyboardInterrupt:
            notify("interrupted", {})
            raise
        finally:
            shield.engage()             # from here until the files are restored, nothing interrupts
            stop_perf()
            control.close()
            stop_seconds = game.stop()
            tail.poll()
            if console_path.exists():
                shutil.copyfile(console_path, session_dir / "console.log")
                console_path.unlink(missing_ok=True)
            shutil.rmtree(overlay, ignore_errors=True)
            notify("stopped", {"seconds": stop_seconds})

    passes: list[PassResult] = []
    try:
        if error is None:
            try:
                passes = _analyze(tail, frames_dir, session_dir, spec, command_sent, confirmed, nominal, warnings,
                                  start=start, trace_dir=trace_dir)
            except Tf2benchError as exc:
                error = str(exc)
    finally:
        if work_dir != session_dir:
            shutil.rmtree(work_dir, ignore_errors=True)
    plays = total + (len(spec.segments) if spec.warmup_scale > 0 else 0)
    if error is None and ctx.comfig is not None and tail.count("GO") < plays:
        error = "mastercomfig's game overrides did not run in every playback, so module levels were only partly applied"
    result = LaunchResult(error is None, error, passes, levels, warnings, started_at, started_epoch, startup_seconds,
                          time.monotonic() - began, str(session_dir))
    (session_dir / "launch.json").write_text(json.dumps(
        {"spec": {**asdict(spec), "demo": str(spec.demo)}, "window_ticks": [start, end], "result": result.to_json()},
        indent=1, default=str), encoding="utf-8")
    return result


def _analyze(tail: markers.LogTail, frames_dir: Path, out_dir: Path, spec: BenchSpec, command_sent: dict[int, float],
             confirmed: dict[int, float | None], nominal: float, warnings: list[str],
             start: int = DEFAULT_START_TICK, trace_dir: Path | None = None) -> list[PassResult]:
    """Turn markers and frame logs into per-pass results, rejecting anything inconsistent."""
    files = mangohud.frame_log_files(frames_dir)
    engine = markers.engine_playback_reports(tail.text)
    vprof_reports = vprof.parse_console(tail.text) if spec.vprof else []
    total = spec.total_passes
    if len(files) != total:
        raise MeasurementError(f"Expected {total} frame logs from MangoHud, found {len(files)}")
    results = []
    for index in range(1, total + 1):
        begin, finish = tail.first("START", index), tail.first("END", index)
        if begin is None or finish is None or index not in command_sent:
            raise MeasurementError(f"Pass {index} did not print all of its markers")
        window_seconds = finish.seen - begin.seen
        if abs(window_seconds - nominal) > REALTIME_TOLERANCE * nominal:
            raise MeasurementError(
                f"Pass {index} took {window_seconds:.3f} s for a {nominal:.3f} s window: playback was not real-time")
        log = mangohud.parse_log(files[index - 1])
        anchor = command_sent[index]
        lower, upper = begin.seen - anchor, finish.seen - anchor
        if not log.elapsed or log.elapsed[0] > lower or log.elapsed[-1] < upper - 0.05:
            raise MeasurementError(f"Pass {index}: the frame log does not cover the measured window")
        frames = stats.cut_window(log.elapsed, lower, upper)
        metrics = stats.window_metrics(frames)
        first = bisect_left(log.elapsed, lower)
        step = log.telemetry_step
        telemetry = {}
        for name, samples in log.telemetry.items():
            inside = [v for i, v in enumerate(samples) if first <= i * step < first + len(frames)]
            telemetry[name] = stats.mean_finite(inside)
        slack = None
        if confirmed.get(index) is not None:
            slack = (confirmed[index] - log.elapsed[-1] - anchor) * 1000.0
            if not -5.0 <= slack <= 50.0:
                warnings.append(f"pass {index}: frame-log clock anchor is uncertain by {slack:.0f} ms")
        engine_fps = engine[index - 1][2] if len(engine) == total else None
        whole = (len(log.elapsed) - 1) / (log.elapsed[-1] - log.elapsed[0])
        # Engine reports count from tick 100, which only matches MangoHud's span when PRE is at tick 100.
        if engine_fps and start - PRE_TICKS == 100 and abs(engine_fps - whole) > 0.01 * whole:
            warnings.append(f"pass {index}: engine counted {engine_fps:.1f} fps but MangoHud logged {whole:.1f} fps")
        packed = out_dir / f"frames_p{index}.csv.gz"
        with open(files[index - 1], "rb") as source, gzip.open(packed, "wb", compresslevel=6) as target:
            shutil.copyfileobj(source, target)
        pass_vprof: dict | None = None
        if spec.vprof:
            if index - 1 < len(vprof_reports):
                rep = vprof_reports[index - 1]
                pass_vprof = rep.to_json()
                (out_dir / f"vprof_p{index}.txt").write_text(rep.raw + "\n", encoding="utf-8")
                (out_dir / f"vprof_p{index}.json").write_text(json.dumps(pass_vprof, indent=1), encoding="utf-8")
            else:
                warnings.append(f"pass {index}: VPROF was requested but no report was found in console.log")
        pass_client_trace: dict | None = None
        if spec.client_trace and trace_dir is not None:
            raw_frames = trace_dir / f"client_trace_p{index}.csv"
            raw_hud = trace_dir / f"client_trace_p{index}.hud.csv"
            raw_part = trace_dir / f"client_trace_p{index}.particles.csv"
            raw_models = trace_dir / f"client_trace_p{index}.models.csv"
            raw_ents = trace_dir / f"client_trace_p{index}.entities.csv"
            if raw_frames.is_file():
                try:
                    ct_rep = client_trace.build_report(
                        raw_frames,
                        raw_hud if raw_hud.is_file() else None,
                        raw_part if raw_part.is_file() else None,
                        models_path=raw_models if raw_models.is_file() else None,
                        entities_path=raw_ents if raw_ents.is_file() else None,
                        mangohud_elapsed=log.elapsed,
                        anchor_s=anchor,
                    )
                    pass_client_trace = ct_rep.to_json()
                    packed_trace = out_dir / f"client_trace_p{index}.csv.gz"
                    with raw_frames.open("rb") as src_fp, gzip.open(packed_trace, "wb", compresslevel=6) as dst_fp:
                        shutil.copyfileobj(src_fp, dst_fp)
                    for aux in (raw_hud, raw_part, raw_models, raw_ents):
                        if aux.is_file():
                            shutil.copyfile(aux, out_dir / aux.name)
                    (out_dir / f"client_trace_p{index}.json").write_text(
                        json.dumps(pass_client_trace, indent=1), encoding="utf-8",
                    )
                except Tf2benchError as exc:
                    warnings.append(f"pass {index}: client trace parse failed: {exc}")
            else:
                warnings.append(
                    f"pass {index}: --client-trace was requested but {raw_frames.name} was not created "
                    "(is --game-dir using the instrumented client.so?)"
                )
        pass_perf: dict | None = None
        if spec.perf:
            perf_data = out_dir / f"perf_p{index}.data"
            pass_perf = client_trace.summarize_perf(perf_data, out_dir / f"perf_p{index}.txt")
            if pass_perf is None:
                warnings.append(f"pass {index}: --perf was requested but perf report produced no output")
        results.append(PassResult(index, spec.segment_of(index), metrics, telemetry, window_seconds, nominal,
                                  engine_fps, slack, packed.name, pass_vprof, pass_client_trace, pass_perf))
    shutil.rmtree(frames_dir, ignore_errors=True)
    if trace_dir is not None:
        shutil.rmtree(trace_dir, ignore_errors=True)
    return results


@dataclass
class BenchResult:
    """Several launches of the same specification."""

    spec: BenchSpec
    launches: list[LaunchResult]
    out_dir: str

    @property
    def good(self) -> list[LaunchResult]:
        return [launch_result for launch_result in self.launches if launch_result.ok]

    def launch_means(self, metric: str, segment: int | None = None) -> list[float]:
        """One value per successful launch: that launch's mean over its measured passes."""
        return [value for value in (lr.metric(metric, segment) for lr in self.good) if value is not None]

    def summary(self, segment: int | None = None) -> dict[str, dict]:
        return {metric: stats.summarize(self.launch_means(metric, segment)) for metric in METRIC_NAMES}

    def telemetry(self) -> dict[str, float | None]:
        names = sorted({name for lr in self.good for p in lr.passes for name in p.telemetry})
        return {name: stats.mean_finite([p.telemetry.get(name) for lr in self.good for p in lr.passes
                                         if p.telemetry.get(name) is not None]) for name in names}


def run_benchmark(ctx: Context, spec: BenchSpec, out_dir: Path, launches: int = 1,
                  progress: Progress | None = None) -> BenchResult:
    """Measure one specification over ``launches`` separate game launches."""
    if launches < 1:
        raise ConfigError("At least one launch is required")
    out_dir = Path(out_dir)
    results = []
    for number in range(1, launches + 1):
        if progress:
            progress("launch", {"number": number, "of": launches})
        results.append(run_launch(ctx, spec, out_dir / "launches" / f"{number:04d}", progress))
    return BenchResult(spec, results, str(out_dir))


COMPARE_METRIC_LABELS: tuple[tuple[str, str], ...] = (
    ("avg_fps", "avg FPS"),
    ("low_1pct_fps", "1% low FPS"),
    ("low_0p1pct_fps", "0.1% low FPS"),
    ("frametime_p99_ms", "p99 ms"),
    ("frametime_max_ms", "max ms"),
)


def compare_benchmarks(ctx: Context, base_spec: BenchSpec, cand_spec: BenchSpec, out_dir: Path, *,
                       pairs: int = 2, seed: int = 1, progress: Progress | None = None) -> dict:
    """Randomized paired A/B FPS benchmark of baseline vs candidate configurations."""
    if pairs < 1:
        raise ConfigError("--pairs must be at least 1")
    preflight(ctx, base_spec)
    preflight(ctx, cand_spec)

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    rng = random.Random(seed)
    base_launches: list[LaunchResult] = []
    cand_launches: list[LaunchResult] = []
    pair_records: list[dict] = []

    for pair_idx in range(1, pairs + 1):
        order = [("baseline", base_spec), ("candidate", cand_spec)]
        if rng.random() < 0.5:
            order.reverse()
        pair_res: dict[str, LaunchResult] = {}
        for side, spec in order:
            if progress:
                progress("pair_launch", {"pair": pair_idx, "of": pairs, "side": side})
            lr = run_launch(ctx, spec, out_dir / "launches" / f"pair{pair_idx:02d}_{side}", progress)
            if progress:
                progress("pair_result", {"pair": pair_idx, "of": pairs, "side": side, "result": lr})
            if not lr.ok:
                raise Tf2benchError(f"pair {pair_idx} [{side}] failed: {lr.error}")
            pair_res[side] = lr
        b_lr, c_lr = pair_res["baseline"], pair_res["candidate"]
        base_launches.append(b_lr)
        cand_launches.append(c_lr)
        b_fps, c_fps = b_lr.metric("avg_fps"), c_lr.metric("avg_fps")
        pair_records.append({
            "pair": pair_idx,
            "order": [side for side, _ in order],
            "baseline_avg_fps": b_fps,
            "candidate_avg_fps": c_fps,
            "delta_pct": ((c_fps / b_fps) - 1.0) * 100.0 if b_fps and c_fps else None,
            "baseline_1pct_fps": b_lr.metric("low_1pct_fps"),
            "candidate_1pct_fps": c_lr.metric("low_1pct_fps"),
            "baseline_0p1pct_fps": b_lr.metric("low_0p1pct_fps"),
            "candidate_0p1pct_fps": c_lr.metric("low_0p1pct_fps"),
            "baseline_p99_ms": b_lr.metric("frametime_p99_ms"),
            "candidate_p99_ms": c_lr.metric("frametime_p99_ms"),
        })

    base_res = BenchResult(base_spec, base_launches, str(out_dir))
    cand_res = BenchResult(cand_spec, cand_launches, str(out_dir))
    deltas = {
        metric: stats.paired_ratio(base_res.launch_means(metric), cand_res.launch_means(metric))
        for metric in METRIC_NAMES
    }

    def first_attr(launches: list[LaunchResult], attr: str):
        return next((getattr(p, attr) for lr in launches for p in lr.passes if getattr(p, attr)), None)

    payload: dict = {
        "demo": base_spec.demo.name,
        "pairs": pairs,
        "passes_per_launch": base_spec.total_passes,
        "vprof": base_spec.vprof or cand_spec.vprof,
        "client_trace": base_spec.client_trace or cand_spec.client_trace,
        "perf": base_spec.perf or cand_spec.perf,
        "game_dir": str(base_spec.game_dir) if base_spec.game_dir is not None else None,
        "baseline": {
            "overrides": dict(base_spec.segments[0].overrides),
            "cvars": dict(base_spec.segments[0].cvars),
            "mods": [str(m) for m in base_spec.mods],
            "extra_args": list(base_spec.extra_args),
            "summary": base_res.summary(),
            "telemetry": base_res.telemetry(),
        },
        "candidate": {
            "overrides": dict(cand_spec.segments[0].overrides),
            "cvars": dict(cand_spec.segments[0].cvars),
            "mods": [str(m) for m in cand_spec.mods],
            "extra_args": list(cand_spec.extra_args),
            "summary": cand_res.summary(),
            "telemetry": cand_res.telemetry(),
        },
        "paired_delta": deltas,
        "pair_records": pair_records,
    }
    if payload["vprof"]:
        payload["base_vprof"] = first_attr(base_launches, "vprof")
        payload["cand_vprof"] = first_attr(cand_launches, "vprof")
    if payload["client_trace"]:
        payload["base_client_trace"] = first_attr(base_launches, "client_trace")
        payload["cand_client_trace"] = first_attr(cand_launches, "client_trace")
    (out_dir / "compare.json").write_text(json.dumps(payload, indent=1), encoding="utf-8")
    return payload


def format_compare_table(payload: dict) -> str:
    """Human-readable summary table for ``tf2bench compare``."""
    lines = [
        f"Compare ({payload['pairs']} paired launch(es), {payload['passes_per_launch']} pass(es) each) on {payload['demo']}",
        f"  {'pair':>4} {'order':<21} {'base fps':>9} {'cand fps':>9} {'delta':>8} {'base 1%':>8} {'cand 1%':>8}",
    ]
    for rec in payload["pair_records"]:
        order_str = "->".join(s[:4] for s in rec["order"])
        delta_str = f"{rec['delta_pct']:>+7.2f}%" if rec["delta_pct"] is not None else f"{'-':>8}"
        lines.append(
            f"  {rec['pair']:>4} {order_str:<21} {rec['baseline_avg_fps']:>9.2f} {rec['candidate_avg_fps']:>9.2f} "
            f"{delta_str} {rec['baseline_1pct_fps']:>8.1f} {rec['candidate_1pct_fps']:>8.1f}"
        )
    lines.append("")
    b_sum = payload["baseline"]["summary"]
    c_sum = payload["candidate"]["summary"]
    deltas = payload["paired_delta"]
    for metric, label in COMPARE_METRIC_LABELS:
        b_mean = b_sum[metric]["mean"]
        c_mean = c_sum[metric]["mean"]
        d = deltas[metric]
        if b_mean is None or c_mean is None or d["pct"] is None:
            continue
        ci = (f" (± {d['se_pct']:.2f}%, 95% CI [{d['ci95_low_pct']:+.2f}%, {d['ci95_high_pct']:+.2f}%])"
              if d["se_pct"] is not None else "")
        lines.append(f"  {label:<14}: {b_mean:>8.2f} -> {c_mean:>8.2f} ({d['pct']:+.2f}%{ci})")
    b_gpu = payload["baseline"]["telemetry"].get("gpu_load")
    c_gpu = payload["candidate"]["telemetry"].get("gpu_load")
    if b_gpu is not None and c_gpu is not None:
        lines.append(f"  {'GPU load %':<14}: {b_gpu:>8.1f} -> {c_gpu:>8.1f}")

    if payload.get("base_vprof") and payload.get("cand_vprof"):
        lines.append("")
        lines.append(vprof.format_diff(
            vprof.VprofReport.from_json(payload["base_vprof"]),
            vprof.VprofReport.from_json(payload["cand_vprof"]),
            by="self", limit=20,
        ))
    if payload.get("base_client_trace") and payload.get("cand_client_trace"):
        lines.append("")
        lines.append(client_trace.format_diff(
            client_trace.ClientTraceReport.from_json(payload["base_client_trace"]),
            client_trace.ClientTraceReport.from_json(payload["cand_client_trace"]),
            top=15,
        ))
    return "\n".join(lines)
