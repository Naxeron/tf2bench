"""Command-line interface. Progress and diagnostics go to stderr; results go to stdout."""

from __future__ import annotations

import argparse
import datetime
import json
import os
import shlex
import shutil
import signal
import sys
from pathlib import Path

from . import (__version__, bench, client_trace, demo as demo_files, guard, launch, loadtime,
               protocol, steam, timelog, vprof)
from .capture import mangohud
from .errors import ConfigError, Tf2benchError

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
                    "Build https://github.com/Naxeron/source-sdk-2013 (branch tf2bench-prof), "
                    "set TF2BENCH_PROF_GAME_DIR, or pass --game-dir PATH."
                )
            return found
        return Path(raw).expanduser().resolve()
    if require_prof:
        found = client_trace.default_prof_game_dir()
        if found is None:
            raise ConfigError(
                "--client-trace needs the instrumented client.so profiling mod dir. "
                "Build https://github.com/Naxeron/source-sdk-2013 (branch tf2bench-prof), "
                "set TF2BENCH_PROF_GAME_DIR, or pass --game-dir PATH."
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


def _recover_guard() -> None:
    recovered = guard.recover()
    if recovered and recovered != "busy":
        log(f"restored files left modified by an interrupted run: {', '.join(recovered)}")


def _parse_launch_options(raw: str | None) -> tuple[tuple[str, ...] | None, dict[str, str] | None]:
    if raw is None:
        return None, None
    parsed = steam.parse_launch_options(raw)
    if parsed.wrapper:
        log(f"note: launch wrapper '{' '.join(parsed.wrapper)}' in --launch-options is not used")
    return parsed.args, parsed.env


def _resolve_compare_launch_options(
    base_raw: str | None, cand_raw: str | None,
) -> tuple[tuple[str, ...] | None, dict[str, str] | None, tuple[str, ...] | None, dict[str, str] | None]:
    if base_raw is not None:
        b_args, b_env = _parse_launch_options(base_raw)
        if cand_raw is not None:
            c_args, c_env = _parse_launch_options(cand_raw)
        else:
            c_args, c_env = b_args, b_env
        return b_args, b_env, c_args, c_env
    if cand_raw is not None:
        args, env = _parse_launch_options(cand_raw)
        return args, env, args, env
    return None, None, None, None


def _resolve_mods(raw_mods: list[str] | None) -> tuple[Path, ...]:
    return tuple(Path(p).expanduser().resolve() for p in (raw_mods or []))


def progress_printer(event: str, data: dict) -> None:
    if event == "launch":
        log(f"launch {data['number']}/{data['of']}: starting the game")
    elif event == "pair_launch":
        log(f"pair {data['pair']}/{data['of']} [{data['side']}]: starting the game")
    elif event == "pair_result":
        lr = data["result"]
        for warning in lr.warnings:
            log(f"  warning: {warning}")
        if lr.ok:
            fps_text = ", ".join(f"{p.metrics['avg_fps']:.1f}" for p in lr.passes)
            log(f"  {data['side']}: {fps_text} fps")
    elif event == "started":
        log(f"  game is up after {data['seconds']:.0f} s, warming up")
    elif event == "pass":
        log(f"  pass {data['index']}/{data['of']} measured")
    elif event == "stopped":
        log(f"  game stopped in {data['seconds']:.1f} s")
    elif event == "interrupted":
        log("  interrupted, stopping the game and restoring your files")


# ---------------------------------------------------------------- doctor, modules, demo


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
    if ctx.comfig is not None:
        print(f"  ok    mastercomfig {ctx.comfig.version} ({ctx.comfig.vpk_path.name}), preset "
              f"{ctx.user.preset or 'custom'}, {len(ctx.user.modules)} modules set in your modules.cfg")
    else:
        print("  note  mastercomfig not installed (optional; --set and 'modules' require it, --cvar and --mod work without it)")
    prof_dir = client_trace.default_prof_game_dir()
    if prof_dir is not None:
        print(f"  ok    instrumented client.so profiling target at {prof_dir}")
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


def cmd_modules(_args: argparse.Namespace) -> int:
    ctx = bench.Context.discover()
    if ctx.comfig is None:
        raise ConfigError(f"No mastercomfig found in {ctx.inst.tf_dir / 'custom'}.")
    effective = ctx.user.effective(ctx.comfig)
    print(f"mastercomfig {ctx.comfig.version} ({ctx.comfig.vpk_path.name}), preset {ctx.user.preset or 'custom'}")
    print(f"{'module':<22} {'yours':<14} levels")
    for name in sorted(ctx.comfig.modules):
        levels = ctx.comfig.modules[name]
        print(f"{name:<22} {effective.get(name, '-'):<14} {', '.join(levels)}")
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


# ---------------------------------------------------------------- run, profile, compare


def print_run_table(result: bench.BenchResult, ctx: bench.Context) -> None:
    header = demo_files.read_header(result.spec.demo)
    start, end = bench.window_ticks(header, result.spec)
    seg = result.spec.segments[0]
    comfig_note = f", mastercomfig {ctx.comfig.version}" if ctx.comfig is not None else ""
    print(f"demo {result.spec.demo.name} ({header.map_name}), ticks {start}-{end}, "
          f"{(end - start) * header.tick_interval:.0f} s window{comfig_note}")
    if seg.overrides:
        print("overrides: " + ", ".join(f"{k}={v}" for k, v in seg.overrides.items()))
    if seg.cvars:
        print("cvars: " + ", ".join(f"{k}={v}" for k, v in seg.cvars.items()))
    if result.spec.mods:
        print("mods: " + ", ".join(m.name for m in result.spec.mods))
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


def cmd_run(args: argparse.Namespace) -> int:
    ctx = bench.Context.discover()
    _recover_guard()
    selection = parse_pairs(args.set, "--set")
    bench.validate_overrides(ctx.comfig, selection)
    overrides = {**selection, **bench.forced_overrides(ctx.comfig)}
    launch_args, launch_env = _parse_launch_options(args.launch_options)
    segment = bench.Segment(overrides, parse_pairs(args.cvar, "--cvar"), args.passes)
    want_trace = bool(args.client_trace)
    game_dir = resolve_game_dir(args.game_dir, require_prof=want_trace)
    spec = bench.BenchSpec(
        demo=resolve_demo(args.demo), segments=(segment,), warmup_scale=args.warmup_scale,
        start_tick=args.start_tick, end_tick=args.end_tick, mute=args.mute, launch_args=launch_args,
        launch_env=launch_env, extra_args=tuple(shlex.split(args.extra_args or "")),
        extra_env=parse_pairs(args.env, "--env"), mods=_resolve_mods(args.mod), vprof=bool(args.vprof),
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
                print("\n" + vprof.format_report(vprof.VprofReport.from_json(first_vprof), top=20))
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


def cmd_profile(args: argparse.Namespace) -> int:
    if args.diff:
        printed = False
        if args.client_trace:
            base_ct = client_trace.load_path(Path(args.diff[0]))
            cand_ct = client_trace.load_path(Path(args.diff[1]))
            print(client_trace.format_diff(base_ct, cand_ct, top=args.top))
            return 0
        try:
            base_rep = vprof.load_path(Path(args.diff[0]))
            cand_rep = vprof.load_path(Path(args.diff[1]))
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
    _recover_guard()
    selection = parse_pairs(args.set, "--set")
    bench.validate_overrides(ctx.comfig, selection)
    overrides = {**selection, **bench.forced_overrides(ctx.comfig)}
    launch_args, launch_env = _parse_launch_options(args.launch_options)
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
        extra_env=parse_pairs(args.env, "--env"), mods=_resolve_mods(args.mod), vprof=want_vprof,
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
        print("\n" + vprof.format_report(vprof.VprofReport.from_json(first_pass.vprof), top=args.top))
    if first_pass.client_trace:
        print("\n" + client_trace.format_report(client_trace.ClientTraceReport.from_json(first_pass.client_trace), top=args.top))
    if first_pass.perf:
        print("\n" + client_trace.format_perf_summary(first_pass.perf, top=args.top))
    print(f"\nartifacts: {out_dir}")
    return 0


def cmd_compare(args: argparse.Namespace) -> int:
    ctx = bench.Context.discover()
    _recover_guard()
    base_set = parse_pairs(args.base_set, "--base-set")
    cand_set = {**base_set, **parse_pairs(args.set, "--set")}
    bench.validate_overrides(ctx.comfig, base_set)
    bench.validate_overrides(ctx.comfig, cand_set)
    forced = bench.forced_overrides(ctx.comfig)
    base_cvars = parse_pairs(args.base_cvar, "--base-cvar")
    cand_cvars = {**base_cvars, **parse_pairs(args.cvar, "--cvar")}
    base_mods = _resolve_mods(args.base_mod)
    cand_mods = base_mods + _resolve_mods(args.mod)
    base_extra = tuple(shlex.split(args.base_extra_args or ""))
    cand_extra = base_extra + tuple(shlex.split(args.extra_args or ""))
    base_env = parse_pairs(args.base_env, "--base-env")
    cand_env = {**base_env, **parse_pairs(args.env, "--env")}
    base_launch_args, base_launch_env, cand_launch_args, cand_launch_env = _resolve_compare_launch_options(
        args.base_launch_options, args.launch_options,
    )
    want_trace = bool(args.client_trace)
    game_dir = resolve_game_dir(args.game_dir, require_prof=want_trace)
    demo_path = resolve_demo(args.demo)
    base_spec = bench.BenchSpec(
        demo=demo_path, segments=(bench.Segment({**base_set, **forced}, base_cvars, args.passes, "baseline"),),
        warmup_scale=args.warmup_scale, start_tick=args.start_tick, end_tick=args.end_tick, mute=args.mute,
        launch_args=base_launch_args, launch_env=base_launch_env, extra_args=base_extra, extra_env=base_env,
        mods=base_mods, vprof=bool(args.vprof), game_dir=game_dir, client_trace=want_trace, perf=bool(args.perf))
    cand_spec = bench.BenchSpec(
        demo=demo_path, segments=(bench.Segment({**cand_set, **forced}, cand_cvars, args.passes, "candidate"),),
        warmup_scale=args.warmup_scale, start_tick=args.start_tick, end_tick=args.end_tick, mute=args.mute,
        launch_args=cand_launch_args, launch_env=cand_launch_env, extra_args=cand_extra, extra_env=cand_env,
        mods=cand_mods, vprof=bool(args.vprof), game_dir=game_dir, client_trace=want_trace, perf=bool(args.perf))
    out_dir = new_out_dir("compare", args.out)
    payload = bench.compare_benchmarks(
        ctx, base_spec, cand_spec, out_dir, pairs=args.pairs, seed=args.seed, progress=progress_printer,
    )
    summary_text = bench.format_compare_table(payload)
    (out_dir / "compare.md").write_text(summary_text + "\n", encoding="utf-8")
    if args.json:
        print(json.dumps(payload))
    else:
        print(summary_text)
        print(f"\nartifacts: {out_dir}")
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
    _recover_guard()
    overrides = parse_pairs(args.set, "--set")
    bench.validate_overrides(ctx.comfig, overrides)
    launch_args, launch_env = _parse_launch_options(args.launch_options)
    spec = loadtime.LoadSpec(
        demos=_resolve_load_demos(args.demo, bool(args.startup_only)),
        reloads=args.reloads,
        startup_only=bool(args.startup_only),
        keep_preloader=bool(args.keep_preloader),
        profile=bool(args.profile),
        overrides=overrides,
        cvars=parse_pairs(args.cvar, "--cvar"),
        mods=_resolve_mods(args.mod),
        mute=bool(args.mute),
        launch_args=launch_args,
        launch_env=launch_env,
        extra_args=tuple(shlex.split(args.extra_args or "")),
        extra_env=parse_pairs(args.env, "--env"),
        menu_wait_frames=args.menu_wait,
        game_dir=resolve_game_dir(args.game_dir),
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
    _recover_guard()
    base_set = parse_pairs(args.base_set, "--base-set")
    cand_set = {**base_set, **parse_pairs(args.set, "--set")}
    bench.validate_overrides(ctx.comfig, base_set)
    bench.validate_overrides(ctx.comfig, cand_set)
    base_cvars = parse_pairs(args.base_cvar, "--base-cvar")
    cand_cvars = {**base_cvars, **parse_pairs(args.cvar, "--cvar")}
    base_mods = _resolve_mods(args.base_mod)
    cand_mods = base_mods + _resolve_mods(args.mod)
    base_extra = tuple(shlex.split(args.base_extra_args or ""))
    cand_extra = base_extra + tuple(shlex.split(args.extra_args or ""))
    base_env = parse_pairs(args.base_env, "--base-env")
    cand_env = {**base_env, **parse_pairs(args.env, "--env")}
    base_launch_args, base_launch_env, cand_launch_args, cand_launch_env = _resolve_compare_launch_options(
        args.base_launch_options, args.launch_options,
    )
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


# ---------------------------------------------------------------- restore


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


# ---------------------------------------------------------------- parser


def _add_demo_window_args(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("--demo", help=f"demo file (default: demos/{DEFAULT_DEMO_NAME})")
    sub.add_argument("--start-tick", type=int, help="first tick of the measured window (default 200)")
    sub.add_argument("--end-tick", type=int, help="last tick of the measured window (default: near the end)")
    sub.add_argument("--warmup-scale", type=float, default=4.0,
                     help="playback speed of the discarded warm-up pass; 0 skips it (default 4)")


def _add_single_config_args(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("--set", action="append", metavar="MODULE=LEVEL",
                     help="mastercomfig module level for this run (requires mastercomfig); repeatable")
    sub.add_argument("--cvar", action="append", metavar="NAME=VALUE",
                     help="console variable applied at startup; repeatable")
    sub.add_argument("--mod", action="append", metavar="PATH",
                     help="mod directory or .vpk file mounted ahead of tf/custom and base VPKs; repeatable")
    sub.add_argument("--mute", action="store_true",
                     help="silence the game through a dummy audio device; the engine still mixes sound")
    sub.add_argument("--launch-options", help="replace Steam launch options for this run")
    sub.add_argument("--extra-args", help="extra game arguments (use --extra-args=-flag for leading dash)")
    sub.add_argument("--env", action="append", metavar="NAME=VALUE",
                     help="environment variable for the game process; repeatable")


def _add_compare_config_args(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("--mute", action="store_true", help="silence the game via dummy audio device")
    sub.add_argument("--base-launch-options", help="baseline Steam launch options replacement")
    sub.add_argument("--launch-options",
                     help="Steam launch options replacement (candidate if --base-launch-options is also set)")
    sub.add_argument("--base-set", action="append", metavar="MODULE=LEVEL", help="baseline module level; repeatable")
    sub.add_argument("--base-cvar", action="append", metavar="NAME=VALUE", help="baseline cvar; repeatable")
    sub.add_argument("--base-mod", action="append", metavar="PATH", help="baseline mod dir/.vpk; repeatable")
    sub.add_argument("--base-extra-args", help="baseline extra args")
    sub.add_argument("--base-env", action="append", metavar="NAME=VALUE", help="baseline env var; repeatable")
    sub.add_argument("--set", action="append", metavar="MODULE=LEVEL", help="candidate module level; repeatable")
    sub.add_argument("--cvar", action="append", metavar="NAME=VALUE", help="candidate cvar; repeatable")
    sub.add_argument("--mod", action="append", metavar="PATH", help="candidate mod dir/.vpk; repeatable")
    sub.add_argument("--extra-args", help="candidate extra args (appended to baseline)")
    sub.add_argument("--env", action="append", metavar="NAME=VALUE", help="candidate env var; repeatable")


def _add_profiling_args(sub: argparse.ArgumentParser, *, include_vprof_toggle: bool = True) -> None:
    if include_vprof_toggle:
        sub.add_argument("--vprof", action="store_true",
                         help="capture Source VPROF CPU breakdown during measured passes (adds slight overhead)")
    sub.add_argument("--game-dir", metavar="PATH",
                     help="custom -game directory (e.g. instrumented client.so profiling target, or 'auto')")
    sub.add_argument("--client-trace", action="store_true",
                     help="capture per-frame/HUD/particle/model/entity trace from instrumented client.so (implies --game-dir auto)")
    sub.add_argument("--perf", action="store_true",
                     help="record user-space perf samples during measured pass windows (Linux)")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tf2bench",
        description="Automated Team Fortress 2 FPS, load-time, and CPU benchmarking tool.",
    )
    parser.add_argument("--version", action="version", version=f"tf2bench {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)

    commands.add_parser("doctor", help="check that this machine can run benchmarks").set_defaults(func=cmd_doctor)
    commands.add_parser("modules", help="list installed mastercomfig modules and your active levels").set_defaults(
        func=cmd_modules)

    demo = commands.add_parser("demo", help="inspect a demo file")
    demo_commands = demo.add_subparsers(dest="demo_command", required=True)
    info = demo_commands.add_parser("info", help="print a demo's map, length and default window")
    info.add_argument("path", nargs="?")
    info.set_defaults(func=cmd_demo_info)

    run = commands.add_parser("run", help="benchmark one configuration in real-time demo playback")
    _add_demo_window_args(run)
    run.add_argument("--passes", type=int, default=2, help="measured playbacks per launch (default 2)")
    run.add_argument("--launches", type=int, default=1, help="separate game launches (default 1)")
    _add_single_config_args(run)
    _add_profiling_args(run)
    run.add_argument("--json", action="store_true", help="print only the metric object on stdout")
    run.add_argument("--out", help="directory for artifacts (default: results/run-<time>)")
    run.set_defaults(func=cmd_run)

    prof = commands.add_parser("profile", help="profile CPU/frame hotspots (VPROF, --client-trace, --perf) or diff saved profiles")
    _add_demo_window_args(prof)
    _add_single_config_args(prof)
    _add_profiling_args(prof, include_vprof_toggle=False)
    prof.add_argument("--no-vprof", action="store_true",
                      help="skip Source VPROF capture (useful with --client-trace or --perf for minimal overhead)")
    prof.add_argument("--top", type=int, default=25, help="number of top entries to display (default 25)")
    prof.add_argument("--diff", nargs=2, metavar=("BASE", "CAND"),
                      help="diff two existing profile dirs/files instead of running the game")
    prof.add_argument("--by", choices=("self", "inclusive"), default="self",
                      help="sort VPROF --diff output by exclusive (self) or inclusive time (default self)")
    prof.add_argument("--out", help="directory for artifacts (default: results/profile-<time>)")
    prof.set_defaults(func=cmd_profile)

    cmp = commands.add_parser("compare", help="paired randomized A/B FPS benchmark of baseline vs candidate")
    _add_demo_window_args(cmp)
    cmp.add_argument("--pairs", type=int, default=2, help="randomized A/B launch pairs (default 2)")
    cmp.add_argument("--passes", type=int, default=2, help="measured passes per launch (default 2)")
    cmp.add_argument("--seed", type=int, default=1, help="RNG seed for pair ordering (default 1)")
    _add_compare_config_args(cmp)
    _add_profiling_args(cmp)
    cmp.add_argument("--json", action="store_true", help="print comparison JSON on stdout")
    cmp.add_argument("--out", help="directory for artifacts (default: results/compare-<time>)")
    cmp.set_defaults(func=cmd_compare)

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
    _add_single_config_args(lt_run)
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
    _add_compare_config_args(lt_cmp)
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
