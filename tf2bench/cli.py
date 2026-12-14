"""Command-line interface. Progress and diagnostics go to stderr; results go to stdout."""

from __future__ import annotations

import argparse
import datetime
import json
import math
import os
import random
import shlex
import shutil
import signal
import sys
from pathlib import Path

import tomllib
from importlib import resources

from . import (__version__, bench, client_trace, demo as demo_files, guard, launch, loadtime,
               protocol, report, space, stats, steam, timelog, vprof)
from .capture import mangohud
from .errors import ConfigError, Tf2benchError
from .optimize import mathx, runner, strategy
from .optimize.runlog import RunLog

DEFAULT_DEMO_NAME = "sbmrk24.dem"


def log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def default_demo() -> Path | None:
    candidates = [os.environ.get("TF2BENCH_DEMO"), Path.cwd() / "demos" / DEFAULT_DEMO_NAME,
                  Path(__file__).resolve().parent.parent / "demos" / DEFAULT_DEMO_NAME]
    return next((Path(c) for c in candidates if c and Path(c).is_file()), None)


def resolve_demo(value: str | None) -> Path:
    if value:
        path = Path(value).expanduser()
        if not path.is_file() and not path.suffix:
            path = path.with_suffix(".dem")
        if not path.is_file():
            raise ConfigError(f"Demo file not found: {value}")
        return path.resolve()
    found = default_demo()
    if found is None:
        raise ConfigError(f"No demo given and demos/{DEFAULT_DEMO_NAME} is missing. Pass --demo PATH.")
    return found.resolve()


def resolve_game_dir(raw: str | None, *, require_prof: bool = False) -> Path | None:
    if raw:
        if raw.lower() == "auto":
            found = client_trace.default_prof_game_dir()
            if found is None:
                raise ConfigError(
                    "Could not auto-locate instrumented profiling mod dir (tf2bench_prof/tf). "
                    "Build it with source-sdk-2013/src/build_tf2bench_prof.sh or pass --game-dir PATH."
                )
            return found
        return Path(raw).expanduser().resolve()
    if require_prof:
        found = client_trace.default_prof_game_dir()
        if found is None:
            raise ConfigError(
                "--client-trace needs the instrumented client.so profiling mod dir. "
                "Build it with source-sdk-2013/src/build_tf2bench_prof.sh or pass --game-dir PATH."
            )
        return found
    return None


def parse_pairs(items: list[str] | None, what: str) -> dict[str, str]:
    pairs: dict[str, str] = {}
    for item in items or []:
        name, separator, value = item.partition("=")
        if not separator or not name or not value:
            raise ConfigError(f"Expected {what} as NAME=VALUE, got {item!r}")
        pairs[name.strip()] = value.strip()
    return pairs


def new_out_dir(kind: str, requested: str | None) -> Path:
    if requested:
        return Path(requested).expanduser().resolve()
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    return (Path.cwd() / "results" / f"{kind}-{stamp}").resolve()


def progress_printer(event: str, data: dict) -> None:
    if event == "launch":
        log(f"launch {data['number']}/{data['of']}: starting the game")
    elif event == "started":
        log(f"  game is up after {data['seconds']:.0f} s, warming up")
    elif event == "pass":
        log(f"  pass {data['index']}/{data['of']} measured")
    elif event == "stopped":
        log(f"  game stopped in {data['seconds']:.1f} s")
    elif event == "interrupted":
        log("  interrupted, stopping the game and restoring your files")


# ---------------------------------------------------------------- doctor


def cmd_doctor(_args: argparse.Namespace) -> int:
    problems = 0

    def check(ok: bool, good: str, bad: str) -> None:
        nonlocal problems
        if ok:
            print(f"  ok    {good}")
        else:
            problems += 1
            print(f"  FAIL  {bad}")

    print(f"tf2bench {__version__}")
    recovered = guard.recover()
    if recovered == "busy":
        print("  note  another tf2bench run is active right now")
    elif recovered:
        print(f"  note  restored files left modified by an interrupted run: {', '.join(recovered)}")
    try:
        ctx = bench.Context.discover()
    except ConfigError as exc:
        print(f"  FAIL  {exc}")
        return 2
    inst = ctx.inst
    print(f"  ok    Team Fortress 2 build {inst.build_id} at {inst.game_root}"
          + (" (Flatpak Steam)" if inst.is_flatpak else ""))
    running = steam.steam_running(inst.steam_root)
    check(running, "Steam is running", "Steam is not running; start it and log in")
    if steam.IS_WINDOWS:
        problems += 1
        print("  FAIL  Windows: the game and Steam are found, but frame capture (PresentMon) is not wired up yet")
    else:
        check(inst.sniper_dir is not None, f"Steam Linux Runtime (sniper) at {inst.sniper_dir}",
              "Steam Linux Runtime 3.0 (sniper) is not installed")
        runtime_branch = steam.flatpak_runtime_branch() if inst.is_flatpak else None
        mh_bad = (
            f"MangoHud Flatpak Vulkan layer is not installed; run: flatpak install flathub "
            f"{mangohud.FLATPAK_MANGOHUD_EXT}{'//' + runtime_branch[1] if runtime_branch else ''}"
            if inst.is_flatpak else "MangoHud is not installed; install it to record frame times"
        )
        mh_installed = mangohud.installed(flatpak=inst.is_flatpak, runtime_branch=runtime_branch)
        check(mh_installed,
              "MangoHud is installed (frame-time capture" + (", Flatpak layer)" if inst.is_flatpak else ")"),
              mh_bad)
        if inst.is_flatpak and running and inst.sniper_dir is not None:
            bus = steam.flatpak_launcher_bus(inst)
            check(bus is not None, f"Flatpak Steam launcher service is reachable ({bus})",
                  "Flatpak Steam launcher service (LaunchAlongsideSteam) is not reachable; wait for Steam to finish starting or restart Steam")
            if bus and mh_installed and inst.launch_client is not None:
                check(mangohud.flatpak_mounted(inst.launch_client, bus),
                      "MangoHud Flatpak layer is mounted in the running Steam instance",
                      "MangoHud Flatpak layer is not mounted in the running Steam instance; restart Steam so Flatpak loads it")
    check(not steam.game_pids(inst.game_root), "Team Fortress 2 is not running",
          "Team Fortress 2 is running; close it before benchmarking")
    print(f"  ok    mastercomfig {ctx.comfig.version} ({ctx.comfig.vpk_path.name}), preset "
          f"{ctx.user.preset or 'custom'}, {len(ctx.user.modules)} modules set in your modules.cfg")
    search = space.build(ctx.comfig, effective=ctx.user.effective(ctx.comfig))
    print(f"  ok    {len(search.modules)} modules can be searched; the rest stay at your values")
    for note in search.notes:
        print(f"  note  {note}")
    options = ctx.launch_options
    env_text = " ".join(f"{k}={v}" for k, v in options.env.items())
    args_text = " ".join(options.args)
    shown = f"{env_text} %command% {args_text}".strip() if env_text else (args_text or "(none)")
    print(f"  ok    your launch options: {shown}")
    if options.wrapper:
        print(f"  note  launch wrapper '{' '.join(options.wrapper)}' is not used for benchmark launches")
    if not steam.IS_WINDOWS and "-vulkan" not in options.args:
        print("  note  -vulkan is not in your Steam launch options; MangoHud's Vulkan layer only captures frames with -vulkan")
    found = default_demo()
    if found:
        header = demo_files.read_header(found)
        print(f"  ok    default demo {found.name}: {header.map_name}, {header.ticks} ticks, {header.playback_seconds:.0f} s")
        map_file = f"{header.map_name}.bsp"
        places = [inst.tf_dir / "maps", inst.tf_dir / "download" / "maps", *inst.tf_dir.glob("custom/*/maps")]
        if not any((place / map_file).is_file() for place in places):
            print(f"  note  {map_file} was not found as a loose file; the demo only plays if the game has that map")
    else:
        problems += 1
        print(f"  FAIL  demos/{DEFAULT_DEMO_NAME} not found; pass --demo to run")
    try:
        load = os.getloadavg()[0]
        print(f"  {'ok  ' if load < 1.5 else 'note'}  1-minute load average {load:.2f}"
              + ("" if load < 1.5 else "; close other programs for steadier results"))
    except (OSError, AttributeError):
        pass
    print()
    print("Next: python3 -m tf2bench run --mute" if problems == 0 else f"{problems} problem(s) to fix before benchmarking")
    return 0 if problems == 0 else 2


# ---------------------------------------------------------------- modules, demo


def cmd_modules(args: argparse.Namespace) -> int:
    ctx = bench.Context.discover()
    effective = ctx.user.effective(ctx.comfig)
    search = space.build(ctx.comfig, effective=effective)
    searched = {m.name: m for m in search.modules}
    print(f"mastercomfig {ctx.comfig.version}, preset {ctx.user.preset or 'custom'}")
    print(f"{'module':<20} {'group':<11} {'yours':<12} levels (fastest first where searched)")
    for name, levels in ctx.comfig.modules.items():
        if name in searched:
            group, shown = searched[name].group, searched[name].ladder
        elif args.all:
            group, shown = "pinned", levels
        else:
            continue
        print(f"{name:<20} {group:<11} {effective.get(name, '-'):<12} {', '.join(shown)}")
    for note in search.notes:
        print(f"note: {note}")
    if not args.all:
        print(f"({len(ctx.comfig.modules) - len(searched)} pinned modules hidden; use --all)")
    return 0


def cmd_demo_info(args: argparse.Namespace) -> int:
    path = resolve_demo(args.path)
    header = demo_files.read_header(path)
    start, end = bench.window_ticks(header, bench.BenchSpec(path))
    print(f"{path}")
    print(f"  map {header.map_name}, {'POV' if header.is_pov else 'SourceTV'} demo, protocol {header.network_protocol}")
    print(f"  {header.ticks} ticks, {header.playback_seconds:.1f} s, tick interval {header.tick_interval * 1000:.2f} ms")
    print(f"  default measured window: ticks {start}-{end} ({(end - start) * header.tick_interval:.1f} s)")
    return 0


# ---------------------------------------------------------------- run


def cmd_run(args: argparse.Namespace) -> int:
    ctx = bench.Context.discover()
    recovered = guard.recover()
    if recovered and recovered != "busy":
        log(f"restored files left modified by an interrupted run: {', '.join(recovered)}")
    search = space.build(ctx.comfig)
    selection = parse_pairs(args.set, "--set")
    ctx.comfig.validate(selection)
    overrides = {**selection, **search.forced}
    if args.launch_options is not None:
        parsed_opts = steam.parse_launch_options(args.launch_options)
        if parsed_opts.wrapper:
            log(f"note: launch wrapper '{' '.join(parsed_opts.wrapper)}' in --launch-options is not used")
        launch_args, launch_env = parsed_opts.args, parsed_opts.env
    else:
        launch_args, launch_env = None, None
    segment = bench.Segment(overrides, parse_pairs(args.cvar, "--cvar"), args.passes)
    mods = tuple(Path(p).expanduser().resolve() for p in (args.mod or []))
    want_trace = bool(args.client_trace)
    game_dir = resolve_game_dir(args.game_dir, require_prof=want_trace)
    spec = bench.BenchSpec(
        demo=resolve_demo(args.demo), segments=(segment,), warmup_scale=args.warmup_scale,
        start_tick=args.start_tick, end_tick=args.end_tick, mute=args.mute, launch_args=launch_args,
        launch_env=launch_env, extra_args=tuple(shlex.split(args.extra_args or "")),
        extra_env=parse_pairs(args.env, "--env"), mods=mods, vprof=bool(args.vprof),
        game_dir=game_dir, client_trace=want_trace, perf=bool(args.perf))
    out_dir = new_out_dir("run", args.out)
    result = bench.run_benchmark(ctx, spec, out_dir, launches=args.launches, progress=progress_printer)
    payload = protocol.metric_object(result, ctx)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "result.json").write_text(json.dumps(payload, indent=1), encoding="utf-8")
    failed = [lr for lr in result.launches if not lr.ok]
    for lr in failed:
        log(f"launch failed: {lr.error}")
    for lr in result.launches:
        for warning in lr.warnings:
            log(f"warning: {warning}")
    if not result.good:
        return 1
    if args.json:
        print(json.dumps(payload))
    else:
        print_run_table(result, ctx)
        if args.vprof:
            first_vprof = next((p.vprof for lr in result.good for p in lr.passes if p.vprof), None)
            if first_vprof:
                rep = _vprof_from_json(first_vprof)
                print("\n" + vprof.format_report(rep, top=20))
        if want_trace:
            first_ct = next((p.client_trace for lr in result.good for p in lr.passes if p.client_trace), None)
            if first_ct:
                print("\n" + client_trace.format_report(client_trace.ClientTraceReport.from_json(first_ct), top=15))
        if args.perf:
            first_perf = next((p.perf for lr in result.good for p in lr.passes if p.perf), None)
            if first_perf:
                print("\n" + client_trace.format_perf_summary(first_perf, top=20))
        print(f"\nartifacts: {out_dir}")
    return 1 if failed else 0


def _vprof_from_json(data: dict) -> vprof.VprofReport:
    scopes = [vprof.VprofScope(**row) for row in data.get("scopes", [])]
    return vprof.VprofReport(
        frames=data.get("frames"),
        total_ms=data.get("total_ms"),
        avg_frame_ms=data.get("avg_frame_ms"),
        scopes=scopes,
    )


def _load_vprof_path(path: Path) -> vprof.VprofReport:
    target = Path(path).expanduser().resolve()
    if target.is_dir():
        candidates = sorted(target.glob("**/vprof_p*.json"))
        if candidates:
            return _vprof_from_json(json.loads(candidates[0].read_text(encoding="utf-8")))
        txt_candidates = sorted(target.glob("**/vprof_p*.txt")) + sorted(target.glob("**/console.log"))
        for cand in txt_candidates:
            reports = vprof.parse_console(cand.read_text(encoding="utf-8", errors="replace"))
            if reports:
                return reports[0]
        raise ConfigError(f"No VPROF report found under {target}")
    if target.suffix.lower() == ".json":
        return _vprof_from_json(json.loads(target.read_text(encoding="utf-8")))
    reports = vprof.parse_console(target.read_text(encoding="utf-8", errors="replace"))
    if not reports:
        raise ConfigError(f"No VPROF report found in {target}")
    return reports[0]


def cmd_profile(args: argparse.Namespace) -> int:
    if args.diff:
        printed = False
        if args.client_trace:
            base_ct = client_trace.load_path(Path(args.diff[0]))
            cand_ct = client_trace.load_path(Path(args.diff[1]))
            print(client_trace.format_diff(base_ct, cand_ct, top=args.top))
            return 0
        try:
            base_rep = _load_vprof_path(Path(args.diff[0]))
            cand_rep = _load_vprof_path(Path(args.diff[1]))
            print(vprof.format_diff(base_rep, cand_rep, by=args.by, limit=args.top))
            printed = True
        except ConfigError:
            pass
        try:
            base_ct = client_trace.load_path(Path(args.diff[0]))
            cand_ct = client_trace.load_path(Path(args.diff[1]))
            if printed:
                print()
            print(client_trace.format_diff(base_ct, cand_ct, top=args.top))
            printed = True
        except ConfigError:
            pass
        if not printed:
            raise ConfigError(f"No VPROF or client_trace reports found in {args.diff[0]} and {args.diff[1]}")
        return 0
    ctx = bench.Context.discover()
    recovered = guard.recover()
    if recovered and recovered != "busy":
        log(f"restored files left modified by an interrupted run: {', '.join(recovered)}")
    search = space.build(ctx.comfig)
    selection = parse_pairs(args.set, "--set")
    ctx.comfig.validate(selection)
    overrides = {**selection, **search.forced}
    if args.launch_options is not None:
        parsed_opts = steam.parse_launch_options(args.launch_options)
        launch_args, launch_env = parsed_opts.args, parsed_opts.env
    else:
        launch_args, launch_env = None, None
    mods = tuple(Path(p).expanduser().resolve() for p in (args.mod or []))
    want_trace = bool(args.client_trace)
    want_perf = bool(args.perf)
    want_vprof = not bool(args.no_vprof)
    if not (want_vprof or want_trace or want_perf):
        raise ConfigError("Nothing to profile: enable VPROF (default), --client-trace, or --perf.")
    game_dir = resolve_game_dir(args.game_dir, require_prof=want_trace)
    segment = bench.Segment(overrides, parse_pairs(args.cvar, "--cvar"), passes=1)
    spec = bench.BenchSpec(
        demo=resolve_demo(args.demo), segments=(segment,), warmup_scale=args.warmup_scale,
        start_tick=args.start_tick, end_tick=args.end_tick, mute=args.mute, launch_args=launch_args,
        launch_env=launch_env, extra_args=tuple(shlex.split(args.extra_args or "")),
        extra_env=parse_pairs(args.env, "--env"), mods=mods, vprof=want_vprof,
        game_dir=game_dir, client_trace=want_trace, perf=want_perf)
    out_dir = new_out_dir("profile", args.out)
    result = bench.run_benchmark(ctx, spec, out_dir, launches=1, progress=progress_printer)
    for lr in result.launches:
        for warning in lr.warnings:
            log(f"warning: {warning}")
        if not lr.ok:
            log(f"launch failed: {lr.error}")
            return 1
    first_pass = result.good[0].passes[0] if result.good and result.good[0].passes else None
    if first_pass is None:
        log("error: profile launch returned no measured passes")
        return 1
    if want_vprof and not first_pass.vprof:
        log("error: VPROF report was not captured")
        return 1
    print_run_table(result, ctx)
    if first_pass.vprof:
        rep = _vprof_from_json(first_pass.vprof)
        print("\n" + vprof.format_report(rep, top=args.top))
    if first_pass.client_trace:
        ct = client_trace.ClientTraceReport.from_json(first_pass.client_trace)
        print("\n" + client_trace.format_report(ct, top=args.top))
    if first_pass.perf:
        print("\n" + client_trace.format_perf_summary(first_pass.perf, top=args.top))
    print(f"\nartifacts: {out_dir}")
    return 0


def _paired_summary(base_vals: list[float], cand_vals: list[float]) -> dict:
    """Paired log-ratio summary: positive pct means candidate is higher than baseline."""
    ratios = [math.log(c / b) for b, c in zip(base_vals, cand_vals) if b > 0 and c > 0]
    n = len(ratios)
    if n == 0:
        return {"n": 0, "pct": None, "se_pct": None, "ci95_low_pct": None, "ci95_high_pct": None}
    mean_log = mathx.mean(ratios)
    pct = (math.exp(mean_log) - 1.0) * 100.0
    if n < 2:
        return {"n": n, "pct": pct, "se_pct": None, "ci95_low_pct": None, "ci95_high_pct": None}
    se_log = math.sqrt(mathx.variance(ratios) / n)
    t_crit = mathx.t_ppf(0.975, n - 1)
    return {
        "n": n,
        "pct": pct,
        "se_pct": se_log * 100.0,
        "ci95_low_pct": (math.exp(mean_log - t_crit * se_log) - 1.0) * 100.0,
        "ci95_high_pct": (math.exp(mean_log + t_crit * se_log) - 1.0) * 100.0,
    }


def cmd_compare(args: argparse.Namespace) -> int:
    ctx = bench.Context.discover()
    recovered = guard.recover()
    if recovered and recovered != "busy":
        log(f"restored files left modified by an interrupted run: {', '.join(recovered)}")
    if args.pairs < 1:
        raise ConfigError("--pairs must be at least 1")
    search = space.build(ctx.comfig)
    base_set = parse_pairs(args.base_set, "--base-set")
    cand_set = {**base_set, **parse_pairs(args.set, "--set")}
    ctx.comfig.validate(base_set)
    ctx.comfig.validate(cand_set)
    base_cvars = parse_pairs(args.base_cvar, "--base-cvar")
    cand_cvars = {**base_cvars, **parse_pairs(args.cvar, "--cvar")}
    base_mods = tuple(Path(p).expanduser().resolve() for p in (args.base_mod or []))
    cand_mods = base_mods + tuple(Path(p).expanduser().resolve() for p in (args.mod or []))
    base_extra = tuple(shlex.split(args.base_extra_args or ""))
    cand_extra = base_extra + tuple(shlex.split(args.extra_args or ""))
    base_env = parse_pairs(args.base_env, "--base-env")
    cand_env = {**base_env, **parse_pairs(args.env, "--env")}

    if args.launch_options is not None:
        parsed_opts = steam.parse_launch_options(args.launch_options)
        launch_args, launch_env = parsed_opts.args, parsed_opts.env
    else:
        launch_args, launch_env = None, None

    demo_path = resolve_demo(args.demo)
    base_spec = bench.BenchSpec(
        demo=demo_path, segments=(bench.Segment({**base_set, **search.forced}, base_cvars, args.passes, "baseline"),),
        warmup_scale=args.warmup_scale, start_tick=args.start_tick, end_tick=args.end_tick, mute=args.mute,
        launch_args=launch_args, launch_env=launch_env, extra_args=base_extra, extra_env=base_env,
        mods=base_mods, vprof=bool(args.vprof))
    cand_spec = bench.BenchSpec(
        demo=demo_path, segments=(bench.Segment({**cand_set, **search.forced}, cand_cvars, args.passes, "candidate"),),
        warmup_scale=args.warmup_scale, start_tick=args.start_tick, end_tick=args.end_tick, mute=args.mute,
        launch_args=launch_args, launch_env=launch_env, extra_args=cand_extra, extra_env=cand_env,
        mods=cand_mods, vprof=bool(args.vprof))

    bench.preflight(ctx, base_spec)
    bench.preflight(ctx, cand_spec)

    out_dir = new_out_dir("compare", args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    rng = random.Random(args.seed)
    base_launches: list[bench.LaunchResult] = []
    cand_launches: list[bench.LaunchResult] = []
    pair_records: list[dict] = []

    for pair_idx in range(1, args.pairs + 1):
        order = [("baseline", base_spec), ("candidate", cand_spec)]
        if rng.random() < 0.5:
            order.reverse()
        pair_res: dict[str, bench.LaunchResult] = {}
        for side, spec in order:
            log(f"pair {pair_idx}/{args.pairs} [{side}]: starting the game")
            lr = bench.run_launch(ctx, spec, out_dir / "launches" / f"pair{pair_idx:02d}_{side}", progress_printer)
            for warning in lr.warnings:
                log(f"  warning: {warning}")
            if not lr.ok:
                log(f"  launch failed: {lr.error}")
                return 1
            pair_res[side] = lr
            fps_text = ", ".join(f"{p.metrics['avg_fps']:.1f}" for p in lr.passes)
            log(f"  {side}: {fps_text} fps")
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

    base_res = bench.BenchResult(base_spec, base_launches, str(out_dir))
    cand_res = bench.BenchResult(cand_spec, cand_launches, str(out_dir))
    deltas = {
        metric: _paired_summary(base_res.launch_means(metric), cand_res.launch_means(metric))
        for metric in bench.METRIC_NAMES
    }
    payload = {
        "demo": demo_path.name,
        "pairs": args.pairs,
        "passes_per_launch": args.passes,
        "baseline": {
            "overrides": base_set, "cvars": base_cvars, "mods": [str(m) for m in base_mods],
            "extra_args": list(base_extra), "summary": base_res.summary(), "telemetry": base_res.telemetry(),
        },
        "candidate": {
            "overrides": cand_set, "cvars": cand_cvars, "mods": [str(m) for m in cand_mods],
            "extra_args": list(cand_extra), "summary": cand_res.summary(), "telemetry": cand_res.telemetry(),
        },
        "paired_delta": deltas,
        "pair_records": pair_records,
    }
    (out_dir / "compare.json").write_text(json.dumps(payload, indent=1), encoding="utf-8")

    lines = [
        f"Compare ({args.pairs} paired launch(es), {args.passes} pass(es) each) on {demo_path.name}",
        f"  {'pair':>4} {'order':<21} {'base fps':>9} {'cand fps':>9} {'delta':>8} {'base 1%':>8} {'cand 1%':>8}",
    ]
    for rec in pair_records:
        order_str = "->".join(s[:4] for s in rec["order"])
        lines.append(
            f"  {rec['pair']:>4} {order_str:<21} {rec['baseline_avg_fps']:>9.2f} {rec['candidate_avg_fps']:>9.2f} "
            f"{rec['delta_pct']:>+7.2f}% {rec['baseline_1pct_fps']:>8.1f} {rec['candidate_1pct_fps']:>8.1f}"
        )
    lines.append("")
    for metric, label in (
        ("avg_fps", "avg FPS"),
        ("low_1pct_fps", "1% low FPS"),
        ("low_0p1pct_fps", "0.1% low FPS"),
        ("frametime_p99_ms", "p99 ms"),
        ("frametime_max_ms", "max ms"),
    ):
        b_mean = base_res.summary()[metric]["mean"]
        c_mean = cand_res.summary()[metric]["mean"]
        d = deltas[metric]
        ci = (f" (± {d['se_pct']:.2f}%, 95% CI [{d['ci95_low_pct']:+.2f}%, {d['ci95_high_pct']:+.2f}%])"
              if d["se_pct"] is not None else "")
        lines.append(f"  {label:<14}: {b_mean:>8.2f} -> {c_mean:>8.2f} ({d['pct']:+.2f}%{ci})")
    b_gpu, c_gpu = base_res.telemetry().get("gpu_load"), cand_res.telemetry().get("gpu_load")
    if b_gpu is not None and c_gpu is not None:
        lines.append(f"  {'GPU load %':<14}: {b_gpu:>8.1f} -> {c_gpu:>8.1f}")

    if args.vprof and base_launches[0].passes[0].vprof and cand_launches[0].passes[0].vprof:
        lines.append("")
        lines.append(vprof.format_diff(
            _vprof_from_json(base_launches[0].passes[0].vprof),
            _vprof_from_json(cand_launches[0].passes[0].vprof),
            by="self", limit=20,
        ))
    summary_text = "\n".join(lines)
    (out_dir / "compare.md").write_text(summary_text + "\n", encoding="utf-8")
    if args.json:
        print(json.dumps(payload))
    else:
        print(summary_text)
        print(f"\nartifacts: {out_dir}")
    return 0


def print_run_table(result: bench.BenchResult, ctx: bench.Context) -> None:
    header = demo_files.read_header(result.spec.demo)
    start, end = bench.window_ticks(header, result.spec)
    chosen = result.spec.segments[0].overrides
    print(f"demo {result.spec.demo.name} ({header.map_name}), ticks {start}-{end}, "
          f"{(end - start) * header.tick_interval:.0f} s window, mastercomfig {ctx.comfig.version}")
    print("overrides: " + (", ".join(f"{k}={v}" for k, v in chosen.items()) or "(none)"))
    print(f"\n{'launch':>6} {'pass':>4} {'avg fps':>9} {'1% low':>8} {'0.1% low':>9} {'p99 ms':>7} {'max ms':>7} {'GPU %':>6}")
    for number, lr in enumerate(result.launches, 1):
        for p in lr.passes:
            m = p.metrics
            gpu = p.telemetry.get("gpu_load")
            print(f"{number:>6} {p.index:>4} {m['avg_fps']:>9.2f} {m['low_1pct_fps']:>8.1f} {m['low_0p1pct_fps']:>9.1f} "
                  f"{m['frametime_p99_ms']:>7.2f} {m['frametime_max_ms']:>7.2f} {(f'{gpu:.0f}' if gpu is not None else '-'):>6}")
    summary = result.summary()
    avg = summary["avg_fps"]
    if avg["n"]:
        spread = f" (launch-to-launch sd {avg['cv_pct']:.2f}%)" if avg["cv_pct"] is not None else ""
        print(f"\nmean of {avg['n']} launch(es): {avg['mean']:.2f} fps{spread}, "
              f"1% low {summary['low_1pct_fps']['mean']:.1f}, 0.1% low {summary['low_0p1pct_fps']['mean']:.1f}")


# ---------------------------------------------------------------- optimize

PROFILE_KEYS = {
    "search": {"mode", "tolerance", "groups", "only", "pin", "seed", "budget_hours"},
    "benchmark": {"demo", "start_tick", "end_tick", "mute", "warmup_scale"},
    "noise": {"cal_floor", "cal_passes", "probe_passes", "main_passes"},
}


def load_profile(name: str) -> dict:
    """A built-in profile by name, or a TOML file by path."""
    path = Path(name).expanduser()
    if path.is_file():
        text = path.read_text(encoding="utf-8")
    else:
        builtin = resources.files("tf2bench").joinpath(f"profiles/{name}.toml")
        if not builtin.is_file():
            raise ConfigError(f"No profile named {name!r}; use 'optimize', 'screen' or a path to a TOML file")
        text = builtin.read_text(encoding="utf-8")
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"Profile {name} is not valid TOML: {exc}") from exc
    for section, values in data.items():
        if section not in PROFILE_KEYS:
            raise ConfigError(f"Profile {name}: unknown section [{section}]; expected {', '.join(PROFILE_KEYS)}")
        unknown = set(values) - PROFILE_KEYS[section]
        if unknown:
            raise ConfigError(f"Profile {name}: unknown option(s) in [{section}]: {', '.join(sorted(unknown))}")
    return data


def _optimize_setup(args: argparse.Namespace, ctx: bench.Context):
    """Resolve a profile and command-line options into (search space, strategy parameters, benchmark template)."""
    profile = load_profile(args.profile)
    search_options, bench_options, noise = profile.get("search", {}), profile.get("benchmark", {}), profile.get("noise", {})
    pins = {**search_options.get("pin", {}), **parse_pairs(args.pin, "--pin")}
    only = args.only.split(",") if args.only else search_options.get("only")
    groups = args.groups.split(",") if args.groups else search_options.get("groups")
    search = space.build(ctx.comfig, groups=groups, only=only, pins=pins, effective=ctx.user.effective(ctx.comfig))
    if not search.modules:
        raise ConfigError("Nothing to search: every selected module is pinned or unavailable")
    params = {"mode": search_options.get("mode", "optimize"),
              "tolerance": args.tolerance if args.tolerance is not None else search_options.get("tolerance", 0.01),
              "seed": args.seed if args.seed is not None else search_options.get("seed", 1),
              "budget_hours": args.budget_hours if args.budget_hours is not None else search_options.get("budget_hours"),
              "proceed_anyway": bool(args.proceed), **noise}
    if not 0.001 <= params["tolerance"] <= 0.2:
        raise ConfigError("--tolerance is a fraction of FPS, for example 0.01 for 1%")
    mute = bench_options.get("mute", True) and not args.sound
    template = bench.BenchSpec(demo=resolve_demo(args.demo or bench_options.get("demo")),
                               warmup_scale=bench_options.get("warmup_scale", 4.0),
                               start_tick=bench_options.get("start_tick"), end_tick=bench_options.get("end_tick"), mute=mute)
    return search, params, template


def _describe_plan(search: space.SearchSpace, params: dict, template: bench.BenchSpec) -> list[str]:
    forecast = runner.estimate(search, params, template)
    by_group: dict[str, list[str]] = {}
    for module in search.modules:
        by_group.setdefault(module.group, []).append(module.name)
    lines = [f"mode {params['mode']}, tolerance {100 * params['tolerance']:.1f}%, demo {template.demo.name}"]
    lines += [f"  {group}: {', '.join(names)}" for group, names in by_group.items()]
    if search.pins:
        lines.append("  pinned: " + ", ".join(f"{m}={lv}" for m, lv in search.pins.items()))
    lines += [f"  note: {note}" for note in search.notes]
    lines.append(f"about {forecast['launches']} launches, roughly {forecast['hours']:.1f} hours "
                 f"({forecast['launch_seconds']['probe'] / 60:.1f} min per screening launch, "
                 f"{forecast['launch_seconds']['main'] / 60:.1f} min per other launch); the first six measure the noise "
                 "and refine this estimate")
    return lines


def cmd_plan(args: argparse.Namespace) -> int:
    ctx = bench.Context.discover()
    search, params, template = _optimize_setup(args, ctx)
    print("\n".join(_describe_plan(search, params, template)))
    return 0


def _report_event(kind: str, data: dict) -> None:
    if kind == "launch":
        elapsed = data["seconds"] / 60.0
        log(f"[launch {data['number']}, {data['stage']}, {elapsed:.0f} min in] {data['note']}")
    elif kind == "measured":
        if data["ok"]:
            log("    " + ", ".join(f"{fps:.1f}" for fps in data["fps"]) + f" fps ({data['duration']:.0f} s)")
        else:
            log(f"    failed, will repeat: {data['error']}")
    elif kind == "decision":
        if data["type"] == "calibration":
            log(f"  noise: {data['pass_sd_pct']:.2f}% between passes, {data['launch_sd_pct']:.2f}% between launches; "
                f"floor {data['floor_fps']:.1f} fps, ceiling {data['ceiling_fps']:.1f} fps; "
                f"can certify about {data['certifiable_pct']:.1f}%")
        elif data["type"] in ("screen", "refine"):
            log(f"  {data['type']}: {data['module']}={data['level']} is {data['verdict']} "
                f"({data['cost_pct']:+.2f}% ± {data['se_pct']:.2f})")
        elif data["type"] == "confirm":
            log(f"  confirm: {data['verdict']}, loss {data['loss_pct']:+.2f}% "
                f"({data['lower_pct']:+.2f}% to {data['upper_pct']:+.2f}%) over {data['pairs']} pairs")
        elif data["type"] == "repair":
            log(f"  repair ({data['mode']}): " + (", ".join(data.get("removed", [])) or f"stopping before {data.get('tipping')}"))
        elif data["type"] in ("warning", "fallback"):
            log(f"  warning: {data['message']}")


def cmd_optimize(args: argparse.Namespace) -> int:
    ctx = bench.Context.discover()
    recovered = guard.recover()
    if recovered and recovered != "busy":
        log(f"restored files left modified by an interrupted run: {', '.join(recovered)}")
    if args.resume:
        run_log = RunLog.open(Path(args.resume).expanduser().resolve())
        template = runner.template_from_header(run_log.header)
        for difference in runner.check_resumable(ctx, run_log.header, template, args.force):
            log(f"warning: resuming although {difference}")
        log(f"resuming {run_log.directory} after {len(run_log.launches)} launches")
    else:
        search, params, template = _optimize_setup(args, ctx)
        out_dir = new_out_dir("optimize", args.out)
        run_log = RunLog.create(out_dir, runner.build_header(ctx, search, params, template))
        for line in _describe_plan(search, params, template):
            log(line)
        log(f"results in {out_dir}; interrupt any time and continue with --resume")
    try:
        evaluation = runner.run(ctx, run_log, template, _report_event)
    except KeyboardInterrupt:
        log(f"interrupted; continue with: python3 -m tf2bench optimize --resume {run_log.directory}")
        raise
    except strategy.StrategyError as exc:
        raise Tf2benchError(str(exc)) from exc
    written = report.write(run_log, evaluation, ctx.user.modules_text)
    print("\n".join(report.summary_lines(run_log, evaluation)))
    print("\n" + "\n".join(str(path) for path in written))
    return 1 if evaluation.result["verdict"] == "NOT_CERTIFIABLE" else 0


def _latest_run() -> Path:
    runs = sorted((Path.cwd() / "results").glob("optimize-*/run.json"))
    if not runs:
        raise ConfigError("No optimization run found under results/; pass the run directory")
    return runs[-1].parent


def cmd_report(args: argparse.Namespace) -> int:
    run_log = RunLog.open(Path(args.directory).expanduser() if args.directory else _latest_run())
    try:
        evaluation = strategy.evaluate(run_log.header, run_log.launches)
    except strategy.StrategyError as exc:
        raise Tf2benchError(str(exc)) from exc
    try:
        user_text = bench.Context.discover().user.modules_text
    except ConfigError:
        user_text = ""
    written = report.write(run_log, evaluation, user_text)
    print("\n".join(report.summary_lines(run_log, evaluation)))
    print("\n" + "\n".join(str(path) for path in written))
    return 0


def cmd_apply(args: argparse.Namespace) -> int:
    directory = Path(args.directory).expanduser() if args.directory else _latest_run()
    ctx = bench.Context.discover()
    target, backup = report.apply(directory, ctx.inst.tf_dir)
    print(f"installed {target}")
    if backup:
        print(f"your previous file is at {backup}")
    return 0


def cmd_restore(_args: argparse.Namespace) -> int:
    ctx = bench.Context.discover()
    killed = launch.kill_stale(ctx.inst)
    if killed:
        print(f"stopped {killed} leftover benchmark game process(es)")
    recovered = guard.recover()
    if recovered == "busy":
        print("another tf2bench run is active; nothing was touched")
        return 1
    leftover = ctx.inst.tf_dir / bench.CONSOLE_LOG
    if leftover.exists():
        leftover.unlink()
        print(f"removed {leftover.name} from the game folder")
    leftover_tl = ctx.inst.game_root / "timestamped.log"
    if leftover_tl.exists():
        leftover_tl.unlink()
        print(f"removed {leftover_tl.name} from the game root")
    if ctx.inst.flatpak_home is not None:
        scratch = ctx.inst.flatpak_home / ".cache" / "tf2bench"
        if scratch.exists():
            shutil.rmtree(scratch, ignore_errors=True)
            print(f"removed leftover Flatpak scratch directory {scratch}")
    custom_dir = ctx.inst.tf_dir / "custom"
    if custom_dir.is_dir():
        for leftover_hud in sorted(custom_dir.glob("!00_tf2bench_*")):
            shutil.rmtree(leftover_hud, ignore_errors=True)
            print(f"removed leftover temporary HUD overlay {leftover_hud.name}")
    print("restored: " + ", ".join(recovered) if recovered else "nothing to restore; your files are as you left them")
    return 0



# ---------------------------------------------------------------- loadtime


def _loadtime_progress(event: str, data: dict) -> None:
    if event == "launch":
        log(f"launch {data['number']}/{data['of']}: starting the game")
    elif event == "pair_launch":
        log(f"pair {data['pair']}/{data['of']} [{data['side']}]: starting the game")
    elif event == "exec":
        log(f"  exec reached after {data['seconds']:.2f} s")
    elif event == "menu":
        log(f"  menu ready after {data['seconds']:.2f} s")
    elif event == "demo_loaded":
        sec = f"{data['seconds']:.2f} s" if data.get("seconds") is not None else "?"
        kind = f" ({data['kind']})" if data.get("kind") else ""
        log(f"  demo {data['index']}/{data['of']}{kind} loaded in {sec}")
    elif event == "stopped":
        log(f"  game stopped in {data['seconds']:.1f} s")
    elif event == "interrupted":
        log("  interrupted, stopping the game and restoring your files")


def _resolve_load_demos(raw_demos: list[str] | None, startup_only: bool) -> tuple[Path, ...]:
    if startup_only:
        return ()
    if raw_demos:
        return tuple(resolve_demo(d) for d in raw_demos)
    return (resolve_demo(None),)


def cmd_loadtime_run(args: argparse.Namespace) -> int:
    ctx = bench.Context.discover()
    recovered = guard.recover()
    if recovered and recovered != "busy":
        log(f"restored files left modified by an interrupted run: {', '.join(recovered)}")
    overrides = parse_pairs(args.set, "--set")
    ctx.comfig.validate(overrides)
    if args.launch_options is not None:
        parsed_opts = steam.parse_launch_options(args.launch_options)
        if parsed_opts.wrapper:
            log(f"note: launch wrapper '{' '.join(parsed_opts.wrapper)}' in --launch-options is not used")
        launch_args, launch_env = parsed_opts.args, parsed_opts.env
    else:
        launch_args, launch_env = None, None
    mods = tuple(Path(p).expanduser().resolve() for p in (args.mod or []))
    game_dir = resolve_game_dir(args.game_dir)
    spec = loadtime.LoadSpec(
        demos=_resolve_load_demos(args.demo, bool(args.startup_only)),
        reloads=args.reloads,
        startup_only=bool(args.startup_only),
        keep_preloader=bool(args.keep_preloader),
        profile=bool(args.profile),
        overrides=overrides,
        cvars=parse_pairs(args.cvar, "--cvar"),
        mods=mods,
        mute=bool(args.mute),
        launch_args=launch_args,
        launch_env=launch_env,
        extra_args=tuple(shlex.split(args.extra_args or "")),
        extra_env=parse_pairs(args.env, "--env"),
        menu_wait_frames=args.menu_wait,
        game_dir=game_dir,
    )
    out_dir = new_out_dir("loadtime", args.out)
    result = loadtime.run_load_benchmark(ctx, spec, out_dir, launches=args.launches, progress=_loadtime_progress)
    payload = loadtime.metric_object(result, ctx)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "result.json").write_text(json.dumps(payload, indent=1), encoding="utf-8")
    failed = [lr for lr in result.launches if not lr.ok]
    for lr in failed:
        log(f"launch failed: {lr.error}")
    for lr in result.launches:
        for warning in lr.warnings:
            log(f"warning: {warning}")
    if not result.good:
        return 1
    if args.json:
        print(json.dumps(payload))
    else:
        print(loadtime.format_run_table(result))
        if spec.profile:
            first_tl = next((lr.timelog for lr in result.good if lr.timelog), None)
            if first_tl:
                print("\n" + timelog.format_report(timelog.TimelogReport.from_json(first_tl), top_steps=args.top))
        print(f"\nartifacts: {out_dir}")
    return 1 if failed else 0


def cmd_loadtime_compare(args: argparse.Namespace) -> int:
    ctx = bench.Context.discover()
    recovered = guard.recover()
    if recovered and recovered != "busy":
        log(f"restored files left modified by an interrupted run: {', '.join(recovered)}")
    base_set = parse_pairs(args.base_set, "--base-set")
    cand_set = {**base_set, **parse_pairs(args.set, "--set")}
    ctx.comfig.validate(base_set)
    ctx.comfig.validate(cand_set)
    base_cvars = parse_pairs(args.base_cvar, "--base-cvar")
    cand_cvars = {**base_cvars, **parse_pairs(args.cvar, "--cvar")}
    base_mods = tuple(Path(p).expanduser().resolve() for p in (args.base_mod or []))
    cand_mods = base_mods + tuple(Path(p).expanduser().resolve() for p in (args.mod or []))
    base_extra = tuple(shlex.split(args.base_extra_args or ""))
    cand_extra = base_extra + tuple(shlex.split(args.extra_args or ""))
    base_env = parse_pairs(args.base_env, "--base-env")
    cand_env = {**base_env, **parse_pairs(args.env, "--env")}

    if args.base_launch_options is not None:
        b_opts = steam.parse_launch_options(args.base_launch_options)
        base_launch_args, base_launch_env = b_opts.args, b_opts.env
        c_opts = steam.parse_launch_options(args.launch_options) if args.launch_options is not None else b_opts
        cand_launch_args, cand_launch_env = c_opts.args, c_opts.env
    elif args.launch_options is not None:
        opts = steam.parse_launch_options(args.launch_options)
        base_launch_args = cand_launch_args = opts.args
        base_launch_env = cand_launch_env = opts.env
    else:
        base_launch_args = cand_launch_args = None
        base_launch_env = cand_launch_env = None

    demos = _resolve_load_demos(args.demo, bool(args.startup_only))
    game_dir = resolve_game_dir(args.game_dir)
    base_spec = loadtime.LoadSpec(
        demos=demos, reloads=args.reloads, startup_only=bool(args.startup_only),
        keep_preloader=bool(args.keep_preloader), profile=bool(args.profile),
        overrides=base_set, cvars=base_cvars, mods=base_mods, mute=bool(args.mute),
        launch_args=base_launch_args, launch_env=base_launch_env,
        extra_args=base_extra, extra_env=base_env, menu_wait_frames=args.menu_wait,
        game_dir=game_dir,
    )
    cand_spec = loadtime.LoadSpec(
        demos=demos, reloads=args.reloads, startup_only=bool(args.startup_only),
        keep_preloader=bool(args.keep_preloader), profile=bool(args.profile),
        overrides=cand_set, cvars=cand_cvars, mods=cand_mods, mute=bool(args.mute),
        launch_args=cand_launch_args, launch_env=cand_launch_env,
        extra_args=cand_extra, extra_env=cand_env, menu_wait_frames=args.menu_wait,
        game_dir=game_dir,
    )
    out_dir = new_out_dir("loadtime-compare", args.out)
    payload = loadtime.compare_loadtimes(
        ctx, base_spec, cand_spec, out_dir, pairs=args.pairs, seed=args.seed, progress=_loadtime_progress,
    )
    summary_text = loadtime.format_compare_table(payload)
    (out_dir / "compare.md").write_text(summary_text + "\n", encoding="utf-8")
    if args.json:
        print(json.dumps(payload))
    else:
        print(summary_text)
        print(f"\nartifacts: {out_dir}")
    return 0


def cmd_loadtime_inspect(args: argparse.Namespace) -> int:
    rep = timelog.load_path(Path(args.path))
    if args.json:
        print(json.dumps(rep.to_json(), indent=1))
    else:
        print(timelog.format_report(rep, top_steps=args.top))
    return 0


def cmd_loadtime_diff(args: argparse.Namespace) -> int:
    base_rep = timelog.load_path(Path(args.base))
    cand_rep = timelog.load_path(Path(args.cand))
    print(timelog.format_diff(base_rep, cand_rep))
    return 0


# ---------------------------------------------------------------- entry point


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="tf2bench", description=__doc__)
    parser.add_argument("--version", action="version", version=f"tf2bench {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)

    commands.add_parser("doctor", help="check that this machine can run benchmarks").set_defaults(func=cmd_doctor)

    modules = commands.add_parser("modules", help="list mastercomfig modules and what may be searched")
    modules.add_argument("--all", action="store_true", help="include modules that are never searched")
    modules.set_defaults(func=cmd_modules)

    demo = commands.add_parser("demo", help="inspect a demo file")
    demo_commands = demo.add_subparsers(dest="demo_command", required=True)
    info = demo_commands.add_parser("info", help="print a demo's map, length and default window")
    info.add_argument("path", nargs="?")
    info.set_defaults(func=cmd_demo_info)

    run = commands.add_parser("run", help="benchmark one configuration")
    run.add_argument("--demo", help=f"demo file (default: demos/{DEFAULT_DEMO_NAME})")
    run.add_argument("--start-tick", type=int, help="first tick of the measured window (default 200)")
    run.add_argument("--end-tick", type=int, help="last tick of the measured window (default: near the end)")
    run.add_argument("--set", action="append", metavar="MODULE=LEVEL",
                     help="mastercomfig module level for this run; repeatable")
    run.add_argument("--cvar", action="append", metavar="NAME=VALUE",
                     help="console variable set after mastercomfig has run; repeatable")
    run.add_argument("--passes", type=int, default=2, help="measured playbacks per launch (default 2)")
    run.add_argument("--launches", type=int, default=1, help="separate game launches (default 1)")
    run.add_argument("--warmup-scale", type=float, default=4.0,
                     help="playback speed of the discarded warm-up pass; 0 skips it (default 4)")
    run.add_argument("--mute", action="store_true",
                     help="silence the game through a dummy audio device; the engine still mixes sound")
    run.add_argument("--launch-options", help="use these launch options instead of the ones set in Steam")
    run.add_argument("--extra-args", help="extra game arguments appended to the command line")
    run.add_argument("--env", action="append", metavar="NAME=VALUE",
                     help="environment variable for the game process; repeatable")
    run.add_argument("--mod", action="append", metavar="PATH",
                     help="mod directory or .vpk file mounted ahead of tf/custom and base VPKs; repeatable")
    run.add_argument("--vprof", action="store_true",
                     help="capture Source VPROF CPU breakdown during measured passes (adds slight overhead)")
    run.add_argument("--game-dir", metavar="PATH",
                     help="custom -game directory (e.g. instrumented client.so profiling target, or 'auto')")
    run.add_argument("--client-trace", action="store_true",
                     help="capture per-frame/HUD/particle trace from instrumented client.so (implies --game-dir auto)")
    run.add_argument("--perf", action="store_true",
                     help="record user-space perf samples during measured pass windows (Linux)")
    run.add_argument("--json", action="store_true", help="print only the metric object on stdout")
    run.add_argument("--out", help="directory for artifacts (default: results/run-<time>)")
    run.set_defaults(func=cmd_run)

    prof = commands.add_parser("profile", help="capture a Source VPROF CPU breakdown, or diff two saved profiles")
    prof.add_argument("--demo", help=f"demo file (default: demos/{DEFAULT_DEMO_NAME})")
    prof.add_argument("--start-tick", type=int, help="first tick of the measured window (default 200)")
    prof.add_argument("--end-tick", type=int, help="last tick of the measured window (default: near the end)")
    prof.add_argument("--set", action="append", metavar="MODULE=LEVEL", help="mastercomfig module level; repeatable")
    prof.add_argument("--cvar", action="append", metavar="NAME=VALUE", help="console variable; repeatable")
    prof.add_argument("--mod", action="append", metavar="PATH", help="mod directory or .vpk file; repeatable")
    prof.add_argument("--warmup-scale", type=float, default=4.0, help="warm-up demo_timescale; 0 skips it (default 4)")
    prof.add_argument("--mute", action="store_true", help="silence the game via dummy audio device")
    prof.add_argument("--launch-options", help="replace Steam launch options for this run")
    prof.add_argument("--extra-args", help="extra game arguments")
    prof.add_argument("--env", action="append", metavar="NAME=VALUE", help="environment variable; repeatable")
    prof.add_argument("--game-dir", metavar="PATH",
                      help="custom -game directory (e.g. instrumented client.so profiling target, or 'auto')")
    prof.add_argument("--client-trace", action="store_true",
                      help="capture per-frame/HUD/particle trace from instrumented client.so (implies --game-dir auto)")
    prof.add_argument("--perf", action="store_true",
                      help="record user-space perf cycles:u profile during the measured window (Linux)")
    prof.add_argument("--no-vprof", action="store_true",
                      help="skip Source VPROF capture (useful with --client-trace or --perf for minimal overhead)")
    prof.add_argument("--top", type=int, default=25, help="number of top scopes to display (default 25)")
    prof.add_argument("--diff", nargs=2, metavar=("BASE", "CAND"),
                      help="diff two existing profile dirs/files instead of running the game")
    prof.add_argument("--by", choices=("self", "inclusive"), default="self",
                      help="sort --diff output by exclusive (self) or inclusive time (default self)")
    prof.add_argument("--out", help="directory for artifacts (default: results/profile-<time>)")
    prof.set_defaults(func=cmd_profile)

    cmp = commands.add_parser("compare", help="paired A/B benchmark of baseline vs candidate mods/cvars/settings")
    cmp.add_argument("--demo", help=f"demo file (default: demos/{DEFAULT_DEMO_NAME})")
    cmp.add_argument("--start-tick", type=int, help="first tick of the measured window")
    cmp.add_argument("--end-tick", type=int, help="last tick of the measured window")
    cmp.add_argument("--pairs", type=int, default=2, help="randomized A/B launch pairs (default 2)")
    cmp.add_argument("--passes", type=int, default=2, help="measured passes per launch (default 2)")
    cmp.add_argument("--warmup-scale", type=float, default=4.0, help="warm-up demo_timescale (default 4)")
    cmp.add_argument("--seed", type=int, default=1, help="RNG seed for pair ordering (default 1)")
    cmp.add_argument("--mute", action="store_true", help="silence the game via dummy audio device")
    cmp.add_argument("--launch-options", help="replace Steam launch options")
    cmp.add_argument("--base-set", action="append", metavar="MODULE=LEVEL", help="baseline module level; repeatable")
    cmp.add_argument("--base-cvar", action="append", metavar="NAME=VALUE", help="baseline cvar; repeatable")
    cmp.add_argument("--base-mod", action="append", metavar="PATH", help="baseline mod dir/.vpk; repeatable")
    cmp.add_argument("--base-extra-args", help="baseline extra args")
    cmp.add_argument("--base-env", action="append", metavar="NAME=VALUE", help="baseline env var; repeatable")
    cmp.add_argument("--set", action="append", metavar="MODULE=LEVEL", help="candidate module level; repeatable")
    cmp.add_argument("--cvar", action="append", metavar="NAME=VALUE", help="candidate cvar; repeatable")
    cmp.add_argument("--mod", action="append", metavar="PATH", help="candidate mod dir/.vpk; repeatable")
    cmp.add_argument("--extra-args", help="candidate extra args (appended to baseline)")
    cmp.add_argument("--env", action="append", metavar="NAME=VALUE", help="candidate env var; repeatable")
    cmp.add_argument("--vprof", action="store_true", help="also capture and diff VPROF reports")
    cmp.add_argument("--json", action="store_true", help="print comparison JSON on stdout")
    cmp.add_argument("--out", help="directory for artifacts (default: results/compare-<time>)")
    cmp.set_defaults(func=cmd_compare)

    def search_options(sub: argparse.ArgumentParser) -> None:
        sub.add_argument("-c", "--profile", default="optimize",
                         help="'optimize' (full search), 'screen' (top level or fastest only) or a TOML file")
        sub.add_argument("--demo", help=f"demo file (default: demos/{DEFAULT_DEMO_NAME})")
        sub.add_argument("--groups", help="comma-separated module groups to search: visual,visibility,hud,sound")
        sub.add_argument("--only", help="comma-separated modules to search, nothing else")
        sub.add_argument("--pin", action="append", metavar="MODULE=LEVEL", help="fix a module at a level; repeatable")
        sub.add_argument("--tolerance", type=float, help="FPS fraction the result may lose (default 0.01)")
        sub.add_argument("--seed", type=int, help="seed for the order of launches")
        sub.add_argument("--budget-hours", type=float, help="skip optional work once this much game time is spent")
        sub.add_argument("--proceed", action="store_true", help="search even if the tolerance cannot be certified")
        sub.add_argument("--sound", action="store_true", help="let the game play sound instead of muting it")

    plan = commands.add_parser("plan", help="show what an optimization would search and how long it takes")
    search_options(plan)
    plan.set_defaults(func=cmd_plan)

    optimize = commands.add_parser("optimize", help="search for the highest quality that costs no FPS")
    search_options(optimize)
    optimize.add_argument("--out", help="directory for the run (default: results/optimize-<time>)")
    optimize.add_argument("--resume", metavar="DIR", help="continue an interrupted run")
    optimize.add_argument("--force", action="store_true", help="resume even though the game or config changed")
    optimize.set_defaults(func=cmd_optimize)

    report_parser = commands.add_parser("report", help="summarize an optimization run (default: the latest)")
    report_parser.add_argument("directory", nargs="?")
    report_parser.set_defaults(func=cmd_report)

    apply_parser = commands.add_parser("apply", help="install a run's recommended modules.cfg, keeping a backup")
    apply_parser.add_argument("directory", nargs="?")
    apply_parser.set_defaults(func=cmd_apply)

    lt = commands.add_parser("loadtime", help="benchmark and profile startup and demo loading times")
    lt_sub = lt.add_subparsers(dest="loadtime_command", required=True)

    lt_run = lt_sub.add_parser("run", help="measure startup and cold/warm/cross-map demo load times")
    lt_run.add_argument("--demo", action="append", metavar="PATH",
                        help=f"demo file (repeatable for cross-map loads; default: demos/{DEFAULT_DEMO_NAME})")
    lt_run.add_argument("--reloads", type=int, default=1,
                        help="warm same-map reloads after the first demo (default 1; 0 skips)")
    lt_run.add_argument("--startup-only", action="store_true",
                        help="measure startup to interactive main menu only (no demo loads)")
    lt_run.add_argument("--keep-preloader", action="store_true",
                        help="keep +exec w/config.cfg (measure real daily startup with casual-pre-loader)")
    lt_run.add_argument("--profile", action="store_true",
                        help="pass -profile and parse timestamped.log into phase timings")
    lt_run.add_argument("--launches", type=int, default=1, help="separate game launches (default 1)")
    lt_run.add_argument("--menu-wait", type=int, help="frames to wait after exec before MENU marker")
    lt_run.add_argument("--set", action="append", metavar="MODULE=LEVEL", help="mastercomfig module level; repeatable")
    lt_run.add_argument("--cvar", action="append", metavar="NAME=VALUE", help="console variable; repeatable")
    lt_run.add_argument("--mod", action="append", metavar="PATH", help="mod directory or .vpk file; repeatable")
    lt_run.add_argument("--mute", action="store_true", help="silence the game via dummy audio device")
    lt_run.add_argument("--launch-options", help="replace Steam launch options for this run")
    lt_run.add_argument("--extra-args", help="extra game arguments (use --extra-args=-flag for leading dash)")
    lt_run.add_argument("--env", action="append", metavar="NAME=VALUE", help="environment variable; repeatable")
    lt_run.add_argument("--game-dir", metavar="PATH",
                        help="custom -game directory (e.g. instrumented client.so profiling target, or 'auto')")
    lt_run.add_argument("--top", type=int, default=10, help="top single-step startup gaps to print with --profile")
    lt_run.add_argument("--json", action="store_true", help="print schedbench-compatible JSON on stdout")
    lt_run.add_argument("--out", help="directory for artifacts (default: results/loadtime-<time>)")
    lt_run.set_defaults(func=cmd_loadtime_run)

    lt_cmp = lt_sub.add_parser("compare", help="paired randomized A/B test of startup and demo load times")
    lt_cmp.add_argument("--demo", action="append", metavar="PATH", help="demo file (repeatable)")
    lt_cmp.add_argument("--reloads", type=int, default=1, help="warm same-map reloads after first demo (default 1)")
    lt_cmp.add_argument("--startup-only", action="store_true", help="compare startup to menu only")
    lt_cmp.add_argument("--keep-preloader", action="store_true", help="keep +exec w/config.cfg on both sides")
    lt_cmp.add_argument("--profile", action="store_true", help="pass -profile and diff timestamped.log phases")
    lt_cmp.add_argument("--pairs", type=int, default=2, help="randomized A/B launch pairs (default 2)")
    lt_cmp.add_argument("--seed", type=int, default=1, help="RNG seed for pair ordering (default 1)")
    lt_cmp.add_argument("--menu-wait", type=int, help="frames to wait after exec before MENU marker")
    lt_cmp.add_argument("--mute", action="store_true", help="silence the game via dummy audio device")
    lt_cmp.add_argument("--base-launch-options", help="baseline Steam launch options replacement")
    lt_cmp.add_argument("--launch-options", help="Steam launch options replacement (candidate if --base-launch-options set)")
    lt_cmp.add_argument("--base-set", action="append", metavar="MODULE=LEVEL", help="baseline module level; repeatable")
    lt_cmp.add_argument("--base-cvar", action="append", metavar="NAME=VALUE", help="baseline cvar; repeatable")
    lt_cmp.add_argument("--base-mod", action="append", metavar="PATH", help="baseline mod dir/.vpk; repeatable")
    lt_cmp.add_argument("--base-extra-args", help="baseline extra args")
    lt_cmp.add_argument("--base-env", action="append", metavar="NAME=VALUE", help="baseline env var; repeatable")
    lt_cmp.add_argument("--set", action="append", metavar="MODULE=LEVEL", help="candidate module level; repeatable")
    lt_cmp.add_argument("--cvar", action="append", metavar="NAME=VALUE", help="candidate cvar; repeatable")
    lt_cmp.add_argument("--mod", action="append", metavar="PATH", help="candidate mod dir/.vpk; repeatable")
    lt_cmp.add_argument("--extra-args", help="candidate extra args (appended to baseline)")
    lt_cmp.add_argument("--env", action="append", metavar="NAME=VALUE", help="candidate env var; repeatable")
    lt_cmp.add_argument("--game-dir", metavar="PATH",
                        help="custom -game directory for both sides (or 'auto')")
    lt_cmp.add_argument("--json", action="store_true", help="print comparison JSON on stdout")
    lt_cmp.add_argument("--out", help="directory for artifacts (default: results/loadtime-compare-<time>)")
    lt_cmp.set_defaults(func=cmd_loadtime_compare)

    lt_insp = lt_sub.add_parser("inspect", help="parse and summarize a saved timestamped.log or loadtime run")
    lt_insp.add_argument("path", help="timestamped.log, timelog.json, or loadtime run directory")
    lt_insp.add_argument("--top", type=int, default=10, help="top single-step startup gaps to show (default 10)")
    lt_insp.add_argument("--json", action="store_true", help="print parsed report JSON on stdout")
    lt_insp.set_defaults(func=cmd_loadtime_inspect)

    lt_diff = lt_sub.add_parser("diff", help="diff two saved timestamped.log captures phase by phase")
    lt_diff.add_argument("base", help="baseline timestamped.log, timelog.json, or run dir")
    lt_diff.add_argument("cand", help="candidate timestamped.log, timelog.json, or run dir")
    lt_diff.set_defaults(func=cmd_loadtime_diff)

    commands.add_parser("restore", help="put back files an interrupted run left modified").set_defaults(func=cmd_restore)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    def terminate(_signum, _frame):
        raise KeyboardInterrupt

    previous = signal.signal(signal.SIGTERM, terminate)
    try:
        return args.func(args)
    except KeyboardInterrupt:
        log("interrupted")
        return 130
    except Tf2benchError as exc:
        log(f"error: {exc}")
        return exc.exit_code
    finally:
        signal.signal(signal.SIGTERM, previous)
