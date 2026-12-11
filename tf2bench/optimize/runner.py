"""Carry out an optimization run: ask the strategy what to launch, launch it, log it, repeat."""

from __future__ import annotations

import dataclasses
import datetime
import hashlib
import time
from pathlib import Path
from typing import Callable

from .. import __version__, bench, demo as demo_files, space, stats
from ..errors import ConfigError, MeasurementError, Tf2benchError
from . import strategy
from .runlog import LaunchRecord, RunLog

Reporter = Callable[[str, dict], None]
MAX_FAILURES_IN_A_ROW = 3


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def build_header(ctx: bench.Context, search: space.SearchSpace, params: dict, template: bench.BenchSpec) -> dict:
    """Everything that defines a run and must not change while it is resumed."""
    header = demo_files.read_header(template.demo)
    start, end = bench.window_ticks(header, template)
    return {
        "tool": f"tf2bench {__version__}",
        "created": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "params": dict(params),
        "modules": [{"name": m.name, "group": m.group, "ladder": list(m.ladder), "gpu": m.gpu_hint} for m in search.modules],
        "forced": dict(search.forced),
        "pins": dict(search.pins),
        "notes": list(search.notes),
        "demo": {"path": str(template.demo), "name": template.demo.name, "sha256": _sha256(template.demo),
                 "map": header.map_name, "ticks": header.ticks, "window": [start, end]},
        "bench": {"warmup_scale": template.warmup_scale, "mute": template.mute,
                  "launch_args": list(template.launch_args) if template.launch_args is not None else None,
                  "launch_env": dict(template.launch_env) if template.launch_env is not None else None,
                  "launch_options": ctx.launch_options.raw if template.launch_args is None else None},
        "game_build": ctx.inst.build_id,
        "mastercomfig": ctx.comfig.version,
        "user_modules": ctx.user.effective(ctx.comfig),
    }


def check_resumable(ctx: bench.Context, header: dict, template: bench.BenchSpec, force: bool = False) -> list[str]:
    """Differences between now and when the run started that would make old and new launches incomparable."""
    changed = []
    if header.get("game_build") != ctx.inst.build_id:
        changed.append(f"the game updated (build {header.get('game_build')} -> {ctx.inst.build_id})")
    if header.get("mastercomfig") != ctx.comfig.version:
        changed.append(f"mastercomfig changed ({header.get('mastercomfig')} -> {ctx.comfig.version})")
    if not template.demo.is_file() or _sha256(template.demo) != header["demo"]["sha256"]:
        changed.append("the demo file is missing or different")
    if header.get("user_modules") != ctx.user.effective(ctx.comfig):
        changed.append("your own module settings changed, which moves every pinned module")
    recorded_opts = header.get("bench", {}).get("launch_options")
    if recorded_opts is not None and template.launch_args is None and recorded_opts != ctx.launch_options.raw:
        changed.append("your Steam launch options changed")
    if changed and not force:
        raise ConfigError("This run cannot be resumed as it is: " + "; ".join(changed) +
                          ". Start a new run, or pass --force to continue anyway.")
    return changed


def template_from_header(header: dict) -> bench.BenchSpec:
    """The benchmark settings a run was started with."""
    settings = header["bench"]
    start, end = header["demo"]["window"]
    return bench.BenchSpec(demo=Path(header["demo"]["path"]), warmup_scale=settings["warmup_scale"],
                           start_tick=start, end_tick=end, mute=settings["mute"],
                           launch_args=tuple(settings["launch_args"]) if settings["launch_args"] is not None else None,
                           launch_env=dict(settings["launch_env"]) if settings.get("launch_env") is not None else None)


def run(ctx: bench.Context, log: RunLog, template: bench.BenchSpec, report: Reporter,
        progress: bench.Progress | None = None) -> strategy.Evaluation:
    """Drive the run in ``log`` until the strategy is finished. Safe to interrupt and call again."""
    forced, pins = log.header["forced"], log.header["pins"]
    failures_in_a_row = 0
    while True:
        evaluation = strategy.evaluate(log.header, log.launches)
        for event in log.record_decisions(evaluation.events):
            report("decision", event)
        if evaluation.finished:
            return evaluation
        planned = evaluation.next
        overrides = dict(forced) if planned.config is None else {**pins, **planned.config, **forced}
        spec = dataclasses.replace(template, segments=(bench.Segment(overrides, {}, planned.passes, planned.note),))
        number = log.next_id()
        report("launch", {"number": number, "stage": planned.stage, "note": planned.note, "passes": planned.passes,
                          "seconds": evaluation.stats.get("seconds", 0.0)})
        try:
            result = bench.run_launch(ctx, spec, log.directory / "launches" / f"{number:04d}", progress)
        except ConfigError:
            raise                                    # nothing ran: the machine is not ready, stop here
        except Tf2benchError as exc:
            result = None
            failure = str(exc)
        if result is None:
            record = LaunchRecord(number, planned.key, planned.stage, planned.config, planned.passes, False, failure,
                                  started=time.time())
        else:
            telemetry = {}
            for name in sorted({key for p in result.passes for key in p.telemetry}):
                value = stats.mean_finite([p.telemetry.get(name) for p in result.passes if p.telemetry.get(name) is not None])
                if value is not None:
                    telemetry[name] = value
            record = LaunchRecord(number, planned.key, planned.stage, planned.config, planned.passes, result.ok,
                                  result.error, result.started_epoch, result.duration_seconds,
                                  [dict(p.metrics) for p in result.passes], telemetry, list(result.warnings))
        log.append(record)
        report("measured", {"number": number, "ok": record.ok, "error": record.error, "duration": record.duration,
                            "fps": [p["avg_fps"] for p in record.pass_metrics]})
        failures_in_a_row = 0 if record.ok else failures_in_a_row + 1
        if failures_in_a_row >= MAX_FAILURES_IN_A_ROW:
            raise MeasurementError(f"{failures_in_a_row} launches in a row failed; the last error was: {record.error}. "
                                   f"Nothing is lost: fix the cause and continue with --resume {log.directory}")


def estimate(search: space.SearchSpace, params: dict, template: bench.BenchSpec) -> dict:
    """A rough forecast of launches and time, before anything has been measured."""
    merged = {**strategy.DEFAULTS, **params}
    header = demo_files.read_header(template.demo)

    def seconds(passes: int) -> float:
        return bench.estimate_seconds(dataclasses.replace(template, segments=(bench.Segment(passes=passes),)), header)

    modules = len(search.modules)
    extra_levels = sum(len(m.ladder) - 2 for m in search.modules)
    k_probe, k_main, k_cal = merged["probe_passes"], merged["main_passes"], merged["cal_passes"]
    calibrate = (merged["cal_floor"] + 1) * seconds(k_cal)
    if merged["mode"] == "screen":
        probes, references = modules * 1.1, modules / merged["ref_every"] + 2
        refine, confirm_launches = 0.0, 8
    else:
        probes, references = modules * 1.1 + extra_levels * 0.35, (modules + extra_levels * 0.3) / merged["ref_every"] + 4
        from . import design
        refine = (design.runs_for(max(1, round(modules * 0.75))) + 2) * seconds(k_main)
        confirm_launches = 12
    total = calibrate + probes * seconds(k_probe) + references * seconds(k_main) + refine + (confirm_launches + 1) * seconds(k_main)
    launches = (merged["cal_floor"] + 1) + probes + references + (refine / seconds(k_main) if refine else 0) + confirm_launches + 1
    return {"launches": round(launches), "hours": total / 3600.0, "launch_seconds": {"probe": seconds(k_probe), "main": seconds(k_main)}}
