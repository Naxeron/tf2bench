"""Human-readable results of an optimization run, and the modules.cfg it recommends."""

from __future__ import annotations

import datetime
import re
import shutil
from pathlib import Path

from .errors import ConfigError
from .optimize import strategy
from .optimize.runlog import LaunchRecord, RunLog

REPORT_NAME = "report.md"
CONFIG_NAME = "recommended-modules.cfg"
USABLE_VERDICTS = ("PASS", "BORDERLINE", "FASTEST", "NOTHING_FREE", "UNCONFIRMED")
_ASSIGNMENT = re.compile(r"^\s*([a-z0-9_]+)=([A-Za-z0-9_.\-]+)")


def recommended_modules_cfg(user_text: str, recommended: dict[str, str], order: list[str]) -> str:
    """The user's modules.cfg with every searched module set to its recommended level.

    Lines for other modules, comments and anything else the user wrote are kept as they are.
    """
    kept = []
    for line in user_text.splitlines():
        if line.strip().startswith("// --- chosen by tf2bench"):
            continue
        match = _ASSIGNMENT.match(line)
        if not (match and match.group(1) in recommended):
            kept.append(line)
    while kept and not kept[-1].strip():
        kept.pop()
    stamp = datetime.date.today().isoformat()
    kept.append(f"// --- chosen by tf2bench on {stamp} ---")
    kept += [f"{name}={recommended[name]}" for name in order if name in recommended]
    return "\n".join(kept) + "\n"


def _mean(records: list[LaunchRecord], field: str) -> float | None:
    values = [r.telemetry[field] for r in records if field in r.telemetry]
    return sum(values) / len(values) if values else None


def _hours(seconds: float) -> str:
    minutes = round(seconds / 60.0)
    return f"{minutes // 60} h {minutes % 60:02d} min" if minutes >= 60 else f"{minutes} min"


def summary_lines(log: RunLog, evaluation: strategy.Evaluation) -> list[str]:
    """A few lines for the terminal."""
    stats = evaluation.stats
    if not evaluation.finished:
        planned = evaluation.next
        return [f"Run in progress: {stats.get('launches', 0)} launches so far, stage '{planned.stage}', "
                f"next: {planned.note}."]
    result = evaluation.result
    lines = [f"{result['verdict']}: {result['message']}"]
    if "recommended_fps" in result:
        parts = [f"recommended {result['recommended_fps']:.1f} fps", f"fastest found {result['base_fps']:.1f} fps"]
        if "current_fps" in result:
            parts.append(f"your current config {result['current_fps']:.1f} fps "
                         f"({result['gain_over_current_pct']:+.1f}% for the recommendation)")
        lines.append(", ".join(parts) + ".")
    if result["verdict"] != "NOT_CERTIFIABLE":
        raised = sum(1 for m, lv in result["recommended"].items() if lv != result["floor"][m])
        lines.append(f"{raised} of {len(result['recommended'])} searched modules are above their lowest level; "
                     f"{stats.get('launches', 0)} launches in {_hours(stats.get('seconds', 0.0))}.")
    for event in evaluation.events:
        if event["type"] == "warning":
            lines.append(f"warning: {event['message']}")
    return lines


def render(log: RunLog, evaluation: strategy.Evaluation) -> str:
    """The full Markdown report."""
    header, stats = log.header, evaluation.stats
    result = evaluation.result or {}
    lines = ["# tf2bench optimization report", ""]
    lines += [f"**{line}**" if i == 0 else line for i, line in enumerate(summary_lines(log, evaluation))]
    demo = header["demo"]
    lines += ["", "## What was measured", "",
              f"- Demo `{demo['name']}` ({demo['map']}), ticks {demo['window'][0]}-{demo['window'][1]}, played in real time",
              f"- Team Fortress 2 build {header['game_build']}, mastercomfig {header['mastercomfig']}",
              f"- Mode `{header['params'].get('mode', 'optimize')}`, tolerance "
              f"{100 * header['params'].get('tolerance', strategy.DEFAULTS['tolerance']):.1f}%, started {header['created']}"]
    if "pass_sd_pct" in stats:
        lines += [f"- Noise: {stats['pass_sd_pct']:.2f}% between passes, {stats['launch_sd_pct']:.2f}% between launches; "
                  f"{stats['probe_passes']} pass per screening probe, {stats['main_passes']} per other launch",
                  f"- Floor (everything at its fastest level) {stats['floor_fps']:.1f} fps, ceiling (everything at top) "
                  f"{stats['ceiling_fps']:.1f} fps ({stats['ceiling_cost_pct']:.1f}% slower)"]
    if header.get("pins"):
        lines.append("- Pinned for this run: " + ", ".join(f"{m}={lv}" for m, lv in header["pins"].items()))

    if result.get("recommended") and result.get("verdict") != "NOT_CERTIFIABLE":
        by_key = {r.key: r for r in log.launches if r.ok}
        confirm = [r for r in by_key.values() if r.stage == "confirm"]
        base_runs = [r for r in confirm if r.config == result["base"]]
        cand_runs = [r for r in confirm if r.config == result["recommended"] and r.config != result["base"]]
        if base_runs and cand_runs and _mean(base_runs, "gpu_load") is not None:
            lines += ["", f"GPU load {_mean(base_runs, 'gpu_load'):.0f}% at the fastest configuration, "
                          f"{_mean(cand_runs, 'gpu_load'):.0f}% at the recommended one"
                          + (f" (GPU power {_mean(base_runs, 'gpu_power'):.0f} W to {_mean(cand_runs, 'gpu_power'):.0f} W)."
                             if _mean(base_runs, "gpu_power") else ".")]
        reasons = {}
        for event in evaluation.events:
            if event["type"] in ("screen", "refine"):
                wording = {"free": "no detectable cost", "faster": "faster than the lowest level"}.get(event["verdict"], event["verdict"])
                detail = f"{event['level']}: {wording} ({event['cost_pct']:+.2f}% ± {event['se_pct']:.2f}, {event['type']})"
                reasons.setdefault(event["module"], []).append(detail)
        yours = header.get("user_modules", {})
        lines += ["", "## Recommended levels", "",
                  "| module | group | yours | recommended | lowest | top | evidence (FPS cost ± standard error) |",
                  "| --- | --- | --- | --- | --- | --- | --- |"]
        for module in header["modules"]:
            name = module["name"]
            chosen = result["recommended"][name]
            note = "; ".join(reasons.get(name, []))
            if name in result.get("dropped", {}):
                note = (note + "; " if note else "") + result["dropped"][name]
            marker = f"**{chosen}**" if chosen != yours.get(name) else chosen
            lines.append(f"| {name} | {module['group']} | {yours.get(name, '-')} | {marker} | {module['ladder'][0]} | "
                         f"{module['ladder'][-1]} | {note} |")
        lines += ["", "Bold marks a change from your current setting. A positive cost means FPS lost.", "",
                  "## Applying it", "",
                  f"`{CONFIG_NAME}` in this folder is your `modules.cfg` with the levels above. Install it with "
                  f"`python3 -m tf2bench apply {log.directory}` (your current file is backed up first)."]
    decisions = [e for e in evaluation.events if e["type"] in ("confirm", "repair", "fallback")]
    if decisions:
        lines += ["", "## Confirmation", ""]
        for event in decisions:
            if event["type"] == "confirm":
                plural = "" if event["upgrades"] == 1 else "s"
                lines.append(f"- Round {event['id'].split('/')[-1]}: **{event['verdict']}** with {event['upgrades']} upgrade{plural} over "
                             f"{event['pairs']} launch pairs: loss {event['loss_pct']:+.2f}% "
                             f"(confidence bounds {event['lower_pct']:+.2f}% to {event['upper_pct']:+.2f}%)")
            elif event["type"] == "repair":
                detail = ", ".join(event.get("removed", [])) or f"kept up to the one before {event.get('tipping')}"
                lines.append(f"- Repair ({event['mode']}): {detail}")
            else:
                lines.append(f"- {event['message']}")
    warnings = [e["message"] for e in evaluation.events if e["type"] == "warning"]
    if warnings:
        lines += ["", "## Warnings", ""] + [f"- {message}" for message in warnings]
    failed = [r for r in log.launches if not r.ok]
    lines += ["", "## Run", "",
              f"- {len(log.launches)} launches ({len(failed)} failed and repeated), {_hours(stats.get('seconds', 0.0))} of game time",
              "- Raw data: `launches.jsonl`, decisions: `decisions.jsonl`, per-launch artifacts under `launches/`"]
    for note in header.get("notes", []):
        lines.append(f"- Note: {note}")
    return "\n".join(lines) + "\n"


def write(log: RunLog, evaluation: strategy.Evaluation, user_modules_text: str) -> list[Path]:
    """Write the report and, when there is a recommendation, the modules.cfg to install."""
    written = [log.directory / REPORT_NAME]
    written[0].write_text(render(log, evaluation), encoding="utf-8")
    result = evaluation.result
    if evaluation.finished and result and result["verdict"] in USABLE_VERDICTS:
        order = [m["name"] for m in log.header["modules"]]
        config = log.directory / CONFIG_NAME
        config.write_text(recommended_modules_cfg(user_modules_text, result["recommended"], order), encoding="utf-8")
        written.append(config)
    return written


def apply(run_directory: Path, tf_dir: Path) -> tuple[Path, Path | None]:
    """Install a run's recommended modules.cfg; returns (installed path, backup path or None)."""
    source = Path(run_directory) / CONFIG_NAME
    if not source.is_file():
        raise ConfigError(f"{run_directory} has no {CONFIG_NAME}; the run has not finished with a recommendation.")
    target = tf_dir / "cfg" / "overrides" / "modules.cfg"
    target.parent.mkdir(parents=True, exist_ok=True)
    backup = None
    if target.exists():
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        backup = target.with_name(f"modules.cfg.before-tf2bench-{stamp}")
        shutil.copy2(target, backup)
    shutil.copyfile(source, target)
    return target, backup
