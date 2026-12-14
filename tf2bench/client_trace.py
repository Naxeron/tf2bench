"""Parse, correlate, summarize, and diff instrumented ``client.so`` traces and ``perf`` profiles.

The instrumented ``source-sdk-2013`` profiling target (``tf2bench_prof``) emits up to five CSV
files per measured pass when ``tf2bench_trace_start`` / ``tf2bench_trace_stop`` run:

- ``client_trace_pN.csv`` (compressed to ``.csv.gz``): per-frame stage timings on ``CLOCK_MONOTONIC``
  tagged with exact ``demo_tick``.
- ``client_trace_pN.hud.csv``: per-HUD-panel self paint cost (via ``Panel::PaintTraverse``).
- ``client_trace_pN.particles.csv``: per-particle-effect main-thread ``Update`` and ``Simulate`` cost.
- ``client_trace_pN.models.csv``: per-model ``SetupBones`` and ``DrawModel`` cost and bone masks.
- ``client_trace_pN.entities.csv``: per-entity-class ``Think``, ``Simulate``, and ``OnDataChanged`` cost.

Because both MangoHud's frame log (anchored to ``time.monotonic()``) and ``client.so`` use
``CLOCK_MONOTONIC``, MangoHud frame-time spikes (1% / 0.1% lows, ``max_ms``) can be correlated
directly back to the exact ``demo_tick`` and client subsystem that caused them.
"""

from __future__ import annotations

import csv
import gzip
import json
import os
import re
import statistics
import subprocess
from bisect import bisect_right
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import stats
from .errors import ConfigError

STAGE_COLUMNS: tuple[tuple[str, str], ...] = (
    ("view_render_us", "View_Render"),
    ("render_start_us", "OnRenderStart"),
    ("interp_ents_us", "  InterpolateServerEntities"),
    ("view_onrender_us", "  View+Rope::OnRenderStart"),
    ("client_anims_us", "  UpdateClientSideAnims"),
    ("data_changed_us", "  OnDataChangedEvents"),
    ("sim_ents_us", "  SimulateEntities+Phys"),
    ("client_thinks_us", "    ClientThinks"),
    ("threaded_bones_us", "  ThreadedBoneSetup"),
    ("tempents_us", "  Client TempEnts"),
    ("particles_sim_us", "  ParticleMgr::Simulate"),
    ("add_vis_ents_us", "  AimEnts+AddVisibleEnts"),
    ("prerender_us", "  PreRender (Shadow+Sys)"),
    ("build_world_us", "  SetupVis+BuildWorldLists"),
    ("build_rend_us", "  BuildRenderableLists"),
    ("draw_world_us", "  DrawWorld"),
    ("draw_opaque_us", "  DrawOpaqueRenderables"),
    ("draw_translucent_us", "  DrawTranslucentRenderables"),
    ("post_scene_us", "  PostScene+Overlays+Snd"),
    ("draw_hud_us", "  VGui_DrawHud"),
    ("net_update_us", "NetUpdate"),
    ("setup_bones_us", "SetupBones (main)"),
    ("draw_model_us", "DrawModel (main)"),
)

_PERF_ROW_RE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)%\s+\S+\s+(\S+)\s+\[[^\]]+\]\s+(.+?)\s*$")


@dataclass(frozen=True)
class FrameRow:
    frame: int
    demo_tick: int
    t_start_ns: int
    t_end_ns: int
    view_render_us: float
    render_start_us: float
    sim_ents_us: float
    threaded_bones_us: float
    tempents_us: float
    particles_sim_us: float
    draw_world_us: float
    draw_opaque_us: float
    draw_translucent_us: float
    draw_hud_us: float
    net_update_us: float
    setup_bones_us: float
    setup_bones_calls: int
    draw_model_us: float
    draw_model_calls: int
    interp_ents_us: float = 0.0
    view_onrender_us: float = 0.0
    client_anims_us: float = 0.0
    data_changed_us: float = 0.0
    add_vis_ents_us: float = 0.0
    client_thinks_us: float = 0.0
    prerender_us: float = 0.0
    build_world_us: float = 0.0
    build_rend_us: float = 0.0
    post_scene_us: float = 0.0

    @property
    def client_total_us(self) -> float:
        return self.view_render_us + self.render_start_us + self.net_update_us


@dataclass(frozen=True)
class StageSummary:
    name: str
    label: str
    mean_us: float
    p99_us: float
    max_us: float
    max_tick: int

    def to_json(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class SpikeEntry:
    frame: int
    demo_tick: int
    mangohud_ms: float | None
    client_ms: float
    other_ms: float | None
    view_render_ms: float
    render_start_ms: float
    draw_opaque_ms: float
    setup_bones_ms: float
    particles_ms: float
    draw_hud_ms: float
    net_update_ms: float
    setup_bones_calls: int
    draw_model_calls: int

    def to_json(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class HudPanelEntry:
    panel: str
    calls: int
    self_ms: float
    avg_frame_us: float
    avg_call_us: float
    peak_call_us: float
    peak_frame_us: float
    peak_tick: int

    def to_json(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class ParticleEntry:
    effect: str
    updates: int
    update_ms: float
    sims: int
    sim_ms: float
    total_ms: float
    avg_frame_us: float
    peak_us: float
    peak_tick: int

    def to_json(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class ModelEntry:
    model: str
    bones_calls: int
    bones_rebuilds: int
    bones_ms: float
    bones_avg_frame_us: float
    bones_peak_us: float
    bones_peak_tick: int
    bone_mask_hex: str
    draw_calls: int
    draw_ms: float
    draw_avg_frame_us: float
    draw_peak_us: float
    draw_peak_tick: int
    total_avg_frame_us: float

    def to_json(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class EntityEntry:
    classname: str
    think_calls: int
    think_ms: float
    think_avg_frame_us: float
    think_peak_us: float
    sim_calls: int
    sim_ms: float
    sim_avg_frame_us: float
    sim_peak_us: float
    dc_calls: int
    dc_ms: float
    dc_avg_frame_us: float
    dc_peak_us: float
    total_ms: float
    avg_frame_us: float
    peak_us: float
    peak_tick: int

    def to_json(self) -> dict:
        return asdict(self)


@dataclass
class ClientTraceReport:
    frames: int
    duration_s: float
    avg_client_ms: float
    p99_client_ms: float
    max_client_ms: float
    setup_bones_calls_per_frame: float
    draw_model_calls_per_frame: float
    mangohud_present_lag_ms: float | None = None
    stages: list[StageSummary] = field(default_factory=list)
    mangohud_spikes: list[SpikeEntry] = field(default_factory=list)
    client_spikes: list[SpikeEntry] = field(default_factory=list)
    hud_panels: list[HudPanelEntry] = field(default_factory=list)
    particles: list[ParticleEntry] = field(default_factory=list)
    models: list[ModelEntry] = field(default_factory=list)
    entities: list[EntityEntry] = field(default_factory=list)

    def to_json(self) -> dict:
        return {
            "frames": self.frames,
            "duration_s": self.duration_s,
            "avg_client_ms": self.avg_client_ms,
            "p99_client_ms": self.p99_client_ms,
            "max_client_ms": self.max_client_ms,
            "setup_bones_calls_per_frame": self.setup_bones_calls_per_frame,
            "draw_model_calls_per_frame": self.draw_model_calls_per_frame,
            "mangohud_present_lag_ms": self.mangohud_present_lag_ms,
            "stages": [s.to_json() for s in self.stages],
            "mangohud_spikes": [s.to_json() for s in self.mangohud_spikes],
            "client_spikes": [s.to_json() for s in self.client_spikes],
            "hud_panels": [h.to_json() for h in self.hud_panels],
            "particles": [p.to_json() for p in self.particles],
            "models": [m.to_json() for m in self.models],
            "entities": [e.to_json() for e in self.entities],
        }

    @classmethod
    def from_json(cls, data: dict) -> "ClientTraceReport":
        return cls(
            frames=int(data["frames"]),
            duration_s=float(data["duration_s"]),
            avg_client_ms=float(data["avg_client_ms"]),
            p99_client_ms=float(data["p99_client_ms"]),
            max_client_ms=float(data["max_client_ms"]),
            setup_bones_calls_per_frame=float(data.get("setup_bones_calls_per_frame", 0.0)),
            draw_model_calls_per_frame=float(data.get("draw_model_calls_per_frame", 0.0)),
            mangohud_present_lag_ms=data.get("mangohud_present_lag_ms"),
            stages=[StageSummary(**row) for row in data.get("stages", [])],
            mangohud_spikes=[SpikeEntry(**row) for row in data.get("mangohud_spikes", [])],
            client_spikes=[SpikeEntry(**row) for row in data.get("client_spikes", [])],
            hud_panels=[HudPanelEntry(**row) for row in data.get("hud_panels", [])],
            particles=[ParticleEntry(**row) for row in data.get("particles", [])],
            models=[ModelEntry(**row) for row in data.get("models", [])],
            entities=[EntityEntry(**row) for row in data.get("entities", [])],
        )


def default_prof_game_dir() -> Path | None:
    """Locate the built ``tf2bench_prof/tf`` profiling mod directory if present."""
    env = os.environ.get("TF2BENCH_PROF_GAME_DIR")
    candidates: list[Path] = []
    if env:
        candidates.append(Path(env).expanduser())
    repo_parent = Path(__file__).resolve().parent.parent.parent
    candidates.extend([
        repo_parent / "source-sdk-2013" / "game" / "tf2bench_prof" / "tf",
        Path.home() / "Projects" / "source-sdk-2013" / "game" / "tf2bench_prof" / "tf",
    ])
    for cand in candidates:
        if (cand / "gameinfo.txt").is_file() and (cand / "bin" / "linux64" / "client.so").is_file():
            return cand.resolve()
    return None


def _open_text(path: Path):
    if path.suffix == ".gz":
        return gzip.open(path, "rt", encoding="utf-8", errors="replace", newline="")
    return path.open("r", encoding="utf-8", errors="replace", newline="")


def parse_frames(path: Path) -> list[FrameRow]:
    rows: list[FrameRow] = []
    with _open_text(Path(path)) as handle:
        reader = csv.DictReader(handle)
        for rec in reader:
            try:
                rows.append(FrameRow(
                    frame=int(rec["frame"]),
                    demo_tick=int(rec["demo_tick"]),
                    t_start_ns=int(rec["t_start_ns"]),
                    t_end_ns=int(rec["t_end_ns"]),
                    view_render_us=float(rec["view_render_us"]),
                    render_start_us=float(rec["render_start_us"]),
                    sim_ents_us=float(rec["sim_ents_us"]),
                    threaded_bones_us=float(rec["threaded_bones_us"]),
                    tempents_us=float(rec["tempents_us"]),
                    particles_sim_us=float(rec["particles_sim_us"]),
                    draw_world_us=float(rec["draw_world_us"]),
                    draw_opaque_us=float(rec["draw_opaque_us"]),
                    draw_translucent_us=float(rec["draw_translucent_us"]),
                    draw_hud_us=float(rec["draw_hud_us"]),
                    net_update_us=float(rec["net_update_us"]),
                    setup_bones_us=float(rec["setup_bones_us"]),
                    setup_bones_calls=int(rec["setup_bones_calls"]),
                    draw_model_us=float(rec["draw_model_us"]),
                    draw_model_calls=int(rec["draw_model_calls"]),
                    interp_ents_us=float(rec.get("interp_ents_us", 0.0)),
                    view_onrender_us=float(rec.get("view_onrender_us", 0.0)),
                    client_anims_us=float(rec.get("client_anims_us", 0.0)),
                    data_changed_us=float(rec.get("data_changed_us", 0.0)),
                    add_vis_ents_us=float(rec.get("add_vis_ents_us", 0.0)),
                    client_thinks_us=float(rec.get("client_thinks_us", 0.0)),
                    prerender_us=float(rec.get("prerender_us", 0.0)),
                    build_world_us=float(rec.get("build_world_us", 0.0)),
                    build_rend_us=float(rec.get("build_rend_us", 0.0)),
                    post_scene_us=float(rec.get("post_scene_us", 0.0)),
                ))
            except (KeyError, ValueError):
                continue
    return rows


def parse_hud(path: Path) -> list[HudPanelEntry]:
    if not path.is_file():
        return []
    entries: list[HudPanelEntry] = []
    with _open_text(path) as handle:
        reader = csv.DictReader(handle)
        for rec in reader:
            try:
                entries.append(HudPanelEntry(
                    panel=rec["panel"],
                    calls=int(rec["calls"]),
                    self_ms=float(rec["self_ms"]),
                    avg_frame_us=float(rec["avg_frame_us"]),
                    avg_call_us=float(rec["avg_call_us"]),
                    peak_call_us=float(rec["peak_call_us"]),
                    peak_frame_us=float(rec["peak_frame_us"]),
                    peak_tick=int(rec["peak_tick"]),
                ))
            except (KeyError, ValueError):
                continue
    entries.sort(key=lambda e: e.self_ms, reverse=True)
    return entries


def parse_particles(path: Path) -> list[ParticleEntry]:
    if not path.is_file():
        return []
    entries: list[ParticleEntry] = []
    with _open_text(path) as handle:
        reader = csv.DictReader(handle)
        for rec in reader:
            try:
                entries.append(ParticleEntry(
                    effect=rec["effect"],
                    updates=int(rec["updates"]),
                    update_ms=float(rec["update_ms"]),
                    sims=int(rec["sims"]),
                    sim_ms=float(rec["sim_ms"]),
                    total_ms=float(rec["total_ms"]),
                    avg_frame_us=float(rec["avg_frame_us"]),
                    peak_us=float(rec["peak_us"]),
                    peak_tick=int(rec["peak_tick"]),
                ))
            except (KeyError, ValueError):
                continue
    entries.sort(key=lambda e: e.total_ms, reverse=True)
    return entries


def parse_models(path: Path) -> list[ModelEntry]:
    if not path.is_file():
        return []
    entries: list[ModelEntry] = []
    with _open_text(path) as handle:
        reader = csv.DictReader(handle)
        for rec in reader:
            try:
                entries.append(ModelEntry(
                    model=rec["model"],
                    bones_calls=int(rec["bones_calls"]),
                    bones_rebuilds=int(rec["bones_rebuilds"]),
                    bones_ms=float(rec["bones_ms"]),
                    bones_avg_frame_us=float(rec["bones_avg_frame_us"]),
                    bones_peak_us=float(rec["bones_peak_us"]),
                    bones_peak_tick=int(rec["bones_peak_tick"]),
                    bone_mask_hex=rec["bone_mask_hex"],
                    draw_calls=int(rec["draw_calls"]),
                    draw_ms=float(rec["draw_ms"]),
                    draw_avg_frame_us=float(rec["draw_avg_frame_us"]),
                    draw_peak_us=float(rec["draw_peak_us"]),
                    draw_peak_tick=int(rec["draw_peak_tick"]),
                    total_avg_frame_us=float(rec["total_avg_frame_us"]),
                ))
            except (KeyError, ValueError):
                continue
    entries.sort(key=lambda e: e.total_avg_frame_us, reverse=True)
    return entries


def parse_entities(path: Path) -> list[EntityEntry]:
    if not path.is_file():
        return []
    entries: list[EntityEntry] = []
    with _open_text(path) as handle:
        reader = csv.DictReader(handle)
        for rec in reader:
            try:
                entries.append(EntityEntry(
                    classname=rec["classname"],
                    think_calls=int(rec["think_calls"]),
                    think_ms=float(rec["think_ms"]),
                    think_avg_frame_us=float(rec["think_avg_frame_us"]),
                    think_peak_us=float(rec["think_peak_us"]),
                    sim_calls=int(rec["sim_calls"]),
                    sim_ms=float(rec["sim_ms"]),
                    sim_avg_frame_us=float(rec["sim_avg_frame_us"]),
                    sim_peak_us=float(rec["sim_peak_us"]),
                    dc_calls=int(rec["dc_calls"]),
                    dc_ms=float(rec["dc_ms"]),
                    dc_avg_frame_us=float(rec["dc_avg_frame_us"]),
                    dc_peak_us=float(rec["dc_peak_us"]),
                    total_ms=float(rec["total_ms"]),
                    avg_frame_us=float(rec["avg_frame_us"]),
                    peak_us=float(rec["peak_us"]),
                    peak_tick=int(rec["peak_tick"]),
                ))
            except (KeyError, ValueError):
                continue
    entries.sort(key=lambda e: e.total_ms, reverse=True)
    return entries


def _make_spike(row: FrameRow, mangohud_ms: float | None = None) -> SpikeEntry:
    client_ms = row.client_total_us / 1000.0
    other_ms = (mangohud_ms - client_ms) if mangohud_ms is not None else None
    return SpikeEntry(
        frame=row.frame,
        demo_tick=row.demo_tick,
        mangohud_ms=round(mangohud_ms, 3) if mangohud_ms is not None else None,
        client_ms=round(client_ms, 3),
        other_ms=round(other_ms, 3) if other_ms is not None else None,
        view_render_ms=round(row.view_render_us / 1000.0, 3),
        render_start_ms=round(row.render_start_us / 1000.0, 3),
        draw_opaque_ms=round(row.draw_opaque_us / 1000.0, 3),
        setup_bones_ms=round(row.setup_bones_us / 1000.0, 3),
        particles_ms=round(row.particles_sim_us / 1000.0, 3),
        draw_hud_ms=round(row.draw_hud_us / 1000.0, 3),
        net_update_ms=round(row.net_update_us / 1000.0, 3),
        setup_bones_calls=row.setup_bones_calls,
        draw_model_calls=row.draw_model_calls,
    )


def correlate_mangohud_spikes(
    rows: list[FrameRow],
    mangohud_elapsed: list[float],
    anchor_s: float,
    *,
    top: int = 15,
) -> tuple[float | None, list[SpikeEntry]]:
    """Match MangoHud's slowest presented frames inside the trace span to exact client.so frames."""
    if not rows or len(mangohud_elapsed) < 3:
        return None, []

    cl_end = [r.t_end_ns / 1e9 for r in rows]
    win_start = rows[0].t_start_ns / 1e9
    win_end = cl_end[-1] + 0.05

    # Extract MangoHud frames that fall inside the client trace window.
    mh_abs = [anchor_s + e for e in mangohud_elapsed]
    mh_in: list[tuple[float, float]] = []  # (present_s, frame_time_ms)
    for idx in range(1, len(mh_abs)):
        t_pres = mh_abs[idx]
        if win_start <= t_pres <= win_end:
            dt_ms = (mh_abs[idx] - mh_abs[idx - 1]) * 1000.0
            if dt_ms > 0:
                mh_in.append((t_pres, dt_ms))
    if not mh_in:
        return None, []

    # Estimate median positive lag from View_Render end to vkQueuePresentKHR (cancels anchor slack).
    sample_lags: list[float] = []
    stride = max(1, len(mh_in) // 400)
    for t_pres, _dt in mh_in[::stride]:
        pos = bisect_right(cl_end, t_pres) - 1
        if 0 <= pos < len(cl_end):
            lag = t_pres - cl_end[pos]
            if 0.0 <= lag <= 0.05:
                sample_lags.append(lag)
    median_lag_s = statistics.median(sample_lags) if sample_lags else 0.0

    # Rank MangoHud frames by frame time descending and match each to the client frame that produced it.
    slowest = sorted(mh_in, key=lambda item: item[1], reverse=True)[: max(top * 2, 20)]
    spikes: list[SpikeEntry] = []
    seen_frames: set[int] = set()
    for t_pres, dt_ms in slowest:
        target = t_pres - median_lag_s
        pos = bisect_right(cl_end, target + 0.0005) - 1
        if pos < 0:
            pos = 0
        elif pos >= len(rows):
            pos = len(rows) - 1
        # Check immediate neighbor in case of slight jitter around the median present lag.
        best_pos = pos
        best_err = abs(cl_end[pos] - target)
        if pos + 1 < len(rows) and abs(cl_end[pos + 1] - target) < best_err:
            best_pos = pos + 1
            best_err = abs(cl_end[pos + 1] - target)
        if best_err > 0.05:
            continue
        row = rows[best_pos]
        if row.frame in seen_frames:
            continue
        seen_frames.add(row.frame)
        spikes.append(_make_spike(row, mangohud_ms=dt_ms))
        if len(spikes) >= top:
            break

    return round(median_lag_s * 1000.0, 3), spikes


def build_report(
    frames_path: Path,
    hud_path: Path | None = None,
    particles_path: Path | None = None,
    *,
    models_path: Path | None = None,
    entities_path: Path | None = None,
    mangohud_elapsed: list[float] | None = None,
    anchor_s: float | None = None,
    top_spikes: int = 15,
) -> ClientTraceReport:
    rows = parse_frames(frames_path)
    if not rows:
        raise ConfigError(f"Client trace contains no frame rows: {frames_path}")

    n = len(rows)
    duration_s = max(0.0, (rows[-1].t_end_ns - rows[0].t_start_ns) / 1e9)
    client_ms = sorted(r.client_total_us / 1000.0 for r in rows)

    stages: list[StageSummary] = []
    for col, label in STAGE_COLUMNS:
        vals = [getattr(r, col) for r in rows]
        s_vals = sorted(vals)
        max_idx = max(range(n), key=lambda i: vals[i])
        stages.append(StageSummary(
            name=col,
            label=label,
            mean_us=round(sum(vals) / n, 2),
            p99_us=round(stats.percentile(s_vals, 0.99), 2),
            max_us=round(vals[max_idx], 2),
            max_tick=rows[max_idx].demo_tick,
        ))

    top_client = [
        _make_spike(r)
        for r in sorted(rows, key=lambda r: r.client_total_us, reverse=True)[:top_spikes]
    ]

    lag_ms: float | None = None
    mh_spikes: list[SpikeEntry] = []
    if mangohud_elapsed is not None and anchor_s is not None:
        lag_ms, mh_spikes = correlate_mangohud_spikes(rows, mangohud_elapsed, anchor_s, top=top_spikes)

    hud_entries = parse_hud(hud_path) if hud_path is not None else []
    part_entries = parse_particles(particles_path) if particles_path is not None else []
    model_entries = parse_models(models_path) if models_path is not None else []
    ent_entries = parse_entities(entities_path) if entities_path is not None else []

    return ClientTraceReport(
        frames=n,
        duration_s=round(duration_s, 3),
        avg_client_ms=round(sum(client_ms) / n, 3),
        p99_client_ms=round(stats.percentile(client_ms, 0.99), 3),
        max_client_ms=round(client_ms[-1], 3),
        setup_bones_calls_per_frame=round(sum(r.setup_bones_calls for r in rows) / n, 1),
        draw_model_calls_per_frame=round(sum(r.draw_model_calls for r in rows) / n, 1),
        mangohud_present_lag_ms=lag_ms,
        stages=stages,
        mangohud_spikes=mh_spikes,
        client_spikes=top_client,
        hud_panels=hud_entries,
        particles=part_entries,
        models=model_entries,
        entities=ent_entries,
    )


def format_report(report: ClientTraceReport, *, top: int = 15) -> str:
    lines: list[str] = [
        f"Client trace summary: {report.frames} frames over {report.duration_s:.2f} s "
        f"(client CPU avg {report.avg_client_ms:.3f} ms, p99 {report.p99_client_ms:.3f} ms, "
        f"max {report.max_client_ms:.3f} ms; "
        f"SetupBones {report.setup_bones_calls_per_frame:.1f}/f, DrawModel {report.draw_model_calls_per_frame:.1f}/f)"
    ]

    if report.stages:
        lines.append("\nClient stages (us/frame):")
        lines.append(f"  {'stage':<28} {'mean us':>9} {'p99 us':>9} {'max us':>9} {'max tick':>9}")
        for st in report.stages:
            lines.append(f"  {st.label:<28} {st.mean_us:>9.1f} {st.p99_us:>9.1f} {st.max_us:>9.1f} {st.max_tick:>9d}")

    spikes = report.mangohud_spikes or report.client_spikes
    if spikes:
        if report.mangohud_spikes:
            lag_note = f", median present lag {report.mangohud_present_lag_ms:.2f} ms" if report.mangohud_present_lag_ms is not None else ""
            lines.append(f"\nTop {min(top, len(spikes))} MangoHud frame-time spikes correlated to client.so ({len(spikes)} matched{lag_note}):")
            lines.append(
                f"  {'tick':>6} {'mh ms':>7} {'cli ms':>7} {'oth ms':>7} "
                f"{'view':>6} {'rstrt':>6} {'opaq':>6} {'bones':>6} {'part':>6} {'hud':>6} {'net':>6}"
            )
            for sp in spikes[:top]:
                lines.append(
                    f"  {sp.demo_tick:>6d} {sp.mangohud_ms:>7.2f} {sp.client_ms:>7.2f} {(sp.other_ms or 0.0):>7.2f} "
                    f"{sp.view_render_ms:>6.2f} {sp.render_start_ms:>6.2f} {sp.draw_opaque_ms:>6.2f} "
                    f"{sp.setup_bones_ms:>6.2f} {sp.particles_ms:>6.2f} {sp.draw_hud_ms:>6.2f} {sp.net_update_ms:>6.2f}"
                )
        else:
            lines.append(f"\nTop {min(top, len(spikes))} slowest client.so CPU frames:")
            lines.append(
                f"  {'tick':>6} {'cli ms':>7} {'view':>6} {'rstrt':>6} {'opaq':>6} "
                f"{'bones':>6} {'part':>6} {'hud':>6} {'net':>6}"
            )
            for sp in spikes[:top]:
                lines.append(
                    f"  {sp.demo_tick:>6d} {sp.client_ms:>7.2f} {sp.view_render_ms:>6.2f} "
                    f"{sp.render_start_ms:>6.2f} {sp.draw_opaque_ms:>6.2f} {sp.setup_bones_ms:>6.2f} "
                    f"{sp.particles_ms:>6.2f} {sp.draw_hud_ms:>6.2f} {sp.net_update_ms:>6.2f}"
                )

    if report.hud_panels:
        lines.append(f"\nTop {min(top, len(report.hud_panels))} HUD panels by self paint time:")
        lines.append(f"  {'panel':<48} {'us/f':>8} {'total ms':>9} {'calls':>8} {'peak us':>8} {'tick':>6}")
        for h in report.hud_panels[:top]:
            lines.append(
                f"  {h.panel:<48} {h.avg_frame_us:>8.2f} {h.self_ms:>9.2f} {h.calls:>8d} "
                f"{h.peak_frame_us:>8.1f} {h.peak_tick:>6d}"
            )

    if report.particles:
        lines.append(f"\nTop {min(top, len(report.particles))} particle effects by update + sim CPU time:")
        lines.append(f"  {'effect':<42} {'us/f':>8} {'upd ms':>8} {'sim ms':>8} {'peak us':>8} {'tick':>6}")
        for p in report.particles[:top]:
            lines.append(
                f"  {p.effect:<42} {p.avg_frame_us:>8.2f} {p.update_ms:>8.2f} {p.sim_ms:>8.2f} "
                f"{p.peak_us:>8.1f} {p.peak_tick:>6d}"
            )

    if report.models:
        lines.append(f"\nTop {min(top, len(report.models))} models by SetupBones + DrawModel self time:")
        lines.append(
            f"  {'model':<54} {'tot us':>7} {'bon us':>7} {'b/f':>5} {'reb/f':>5} {'mask':>10} {'drw us':>7} {'d/f':>5}"
        )
        inv_f = 1.0 / report.frames if report.frames else 0.0
        for m in report.models[:top]:
            lines.append(
                f"  {m.model[:54]:<54} {m.total_avg_frame_us:>7.2f} {m.bones_avg_frame_us:>7.2f} "
                f"{m.bones_calls * inv_f:>5.1f} {m.bones_rebuilds * inv_f:>5.1f} {m.bone_mask_hex:>10} "
                f"{m.draw_avg_frame_us:>7.2f} {m.draw_calls * inv_f:>5.1f}"
            )

    if report.entities:
        lines.append(f"\nTop {min(top, len(report.entities))} entity classes by Think + Simulate + OnDataChanged:")
        lines.append(f"  {'classname':<32} {'tot us':>7} {'thk us':>7} {'sim us':>7} {'dc us':>7} {'peak us':>9} {'tick':>6}")
        for e in report.entities[:top]:
            lines.append(
                f"  {e.classname:<32} {e.avg_frame_us:>7.2f} {e.think_avg_frame_us:>7.2f} "
                f"{e.sim_avg_frame_us:>7.2f} {e.dc_avg_frame_us:>7.2f} {e.peak_us:>9.1f} {e.peak_tick:>6d}"
            )

    return "\n".join(lines)


def format_diff(base: ClientTraceReport, cand: ClientTraceReport, *, top: int = 15) -> str:
    """Compare two client traces across stages, HUD panels, and particle effects (negative = faster)."""
    delta_ms = cand.avg_client_ms - base.avg_client_ms
    lines = [
        f"Client trace diff: {base.avg_client_ms:.3f} ms -> {cand.avg_client_ms:.3f} ms ({delta_ms:+.3f} ms/frame); "
        f"p99 {base.p99_client_ms:.3f} -> {cand.p99_client_ms:.3f} ms"
    ]

    b_stages = {s.name: s for s in base.stages}
    c_stages = {s.name: s for s in cand.stages}
    lines.append("\nClient stages (us/frame, negative = candidate faster):")
    lines.append(f"  {'stage':<28} {'base us':>9} {'cand us':>9} {'delta us':>9} {'d_p99':>8}")
    for col, label in STAGE_COLUMNS:
        bs, cs = b_stages.get(col), c_stages.get(col)
        if not bs and not cs:
            continue
        b_mean = bs.mean_us if bs else 0.0
        c_mean = cs.mean_us if cs else 0.0
        b_p99 = bs.p99_us if bs else 0.0
        c_p99 = cs.p99_us if cs else 0.0
        lines.append(
            f"  {label:<28} {b_mean:>9.1f} {c_mean:>9.1f} {c_mean - b_mean:>+9.1f} {c_p99 - b_p99:>+8.1f}"
        )

    b_hud = {h.panel: h for h in base.hud_panels}
    c_hud = {h.panel: h for h in cand.hud_panels}
    hud_deltas = []
    for name in set(b_hud) | set(c_hud):
        bv = b_hud[name].avg_frame_us if name in b_hud else 0.0
        cv = c_hud[name].avg_frame_us if name in c_hud else 0.0
        hud_deltas.append((name, bv, cv, cv - bv))
    hud_deltas.sort(key=lambda row: abs(row[3]), reverse=True)
    if hud_deltas:
        lines.append(f"\nTop {min(top, len(hud_deltas))} HUD panel deltas (us/frame):")
        lines.append(f"  {'panel':<48} {'base us':>8} {'cand us':>8} {'delta':>8}")
        for name, bv, cv, dv in hud_deltas[:top]:
            lines.append(f"  {name:<48} {bv:>8.2f} {cv:>8.2f} {dv:>+8.2f}")

    b_part = {p.effect: p for p in base.particles}
    c_part = {p.effect: p for p in cand.particles}
    part_deltas = []
    for name in set(b_part) | set(c_part):
        bv = b_part[name].avg_frame_us if name in b_part else 0.0
        cv = c_part[name].avg_frame_us if name in c_part else 0.0
        part_deltas.append((name, bv, cv, cv - bv))
    part_deltas.sort(key=lambda row: abs(row[3]), reverse=True)
    if part_deltas:
        lines.append(f"\nTop {min(top, len(part_deltas))} particle effect deltas (us/frame):")
        lines.append(f"  {'effect':<42} {'base us':>8} {'cand us':>8} {'delta':>8}")
        for name, bv, cv, dv in part_deltas[:top]:
            lines.append(f"  {name:<42} {bv:>8.2f} {cv:>8.2f} {dv:>+8.2f}")

    b_mod = {m.model: m for m in base.models}
    c_mod = {m.model: m for m in cand.models}
    mod_deltas = []
    for name in set(b_mod) | set(c_mod):
        bv = b_mod[name].total_avg_frame_us if name in b_mod else 0.0
        cv = c_mod[name].total_avg_frame_us if name in c_mod else 0.0
        mod_deltas.append((name, bv, cv, cv - bv))
    mod_deltas.sort(key=lambda row: abs(row[3]), reverse=True)
    if mod_deltas:
        lines.append(f"\nTop {min(top, len(mod_deltas))} model deltas (SetupBones + DrawModel, us/frame):")
        lines.append(f"  {'model':<54} {'base us':>8} {'cand us':>8} {'delta':>8}")
        for name, bv, cv, dv in mod_deltas[:top]:
            lines.append(f"  {name[:54]:<54} {bv:>8.2f} {cv:>8.2f} {dv:>+8.2f}")

    b_ent = {e.classname: e for e in base.entities}
    c_ent = {e.classname: e for e in cand.entities}
    ent_deltas = []
    for name in set(b_ent) | set(c_ent):
        bv = b_ent[name].avg_frame_us if name in b_ent else 0.0
        cv = c_ent[name].avg_frame_us if name in c_ent else 0.0
        ent_deltas.append((name, bv, cv, cv - bv))
    ent_deltas.sort(key=lambda row: abs(row[3]), reverse=True)
    if ent_deltas:
        lines.append(f"\nTop {min(top, len(ent_deltas))} entity class deltas (us/frame):")
        lines.append(f"  {'classname':<32} {'base us':>8} {'cand us':>8} {'delta':>8}")
        for name, bv, cv, dv in ent_deltas[:top]:
            lines.append(f"  {name:<32} {bv:>8.2f} {cv:>8.2f} {dv:>+8.2f}")

    return "\n".join(lines)


def load_path(path: Path) -> ClientTraceReport:
    """Load a saved ``ClientTraceReport`` from a JSON file, run directory, or raw trace CSV."""
    target = Path(path).expanduser().resolve()
    if not target.exists():
        raise ConfigError(f"Path not found: {path}")
    if target.is_dir():
        candidates = sorted(target.glob("**/client_trace_p*.json"))
        if candidates:
            return ClientTraceReport.from_json(json.loads(candidates[0].read_text(encoding="utf-8")))
        csv_candidates = sorted(target.glob("**/client_trace_p*.csv.gz")) + sorted(target.glob("**/client_trace_p*.csv"))
        if csv_candidates:
            p = csv_candidates[0]
            base = p.name.removesuffix(".csv.gz").removesuffix(".csv")
            return build_report(
                p, p.parent / f"{base}.hud.csv", p.parent / f"{base}.particles.csv",
                models_path=p.parent / f"{base}.models.csv",
                entities_path=p.parent / f"{base}.entities.csv",
            )
        raise ConfigError(f"No client_trace_p*.json or .csv found under {target}")
    if target.suffix.lower() == ".json":
        return ClientTraceReport.from_json(json.loads(target.read_text(encoding="utf-8")))
    base = target.name.removesuffix(".csv.gz").removesuffix(".csv")
    return build_report(
        target, target.parent / f"{base}.hud.csv", target.parent / f"{base}.particles.csv",
        models_path=target.parent / f"{base}.models.csv",
        entities_path=target.parent / f"{base}.entities.csv",
    )


def summarize_perf(perf_data: Path, out_txt: Path, *, top: int = 25) -> dict | None:
    """Generate a stdio ``perf report`` for ``perf_data`` and parse top user-space symbols."""
    if not perf_data.is_file() or perf_data.stat().st_size == 0:
        return None
    try:
        proc = subprocess.run(
            ["perf", "report", "--stdio", "--no-children", "--percent-limit", "0.3", "-i", str(perf_data)],
            capture_output=True, text=True, timeout=60.0,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0 or not proc.stdout:
        return None
    out_txt.write_text(proc.stdout, encoding="utf-8")
    symbols: list[dict] = []
    for line in proc.stdout.splitlines():
        m = _PERF_ROW_RE.match(line)
        if not m:
            continue
        symbols.append({
            "pct": float(m.group(1)),
            "dso": m.group(2),
            "symbol": m.group(3),
        })
        if len(symbols) >= top:
            break
    return {"perf_data": perf_data.name, "report_txt": out_txt.name, "top_symbols": symbols}


def format_perf_summary(perf_info: dict, *, top: int = 20) -> str:
    symbols = perf_info.get("top_symbols") or []
    if not symbols:
        return "perf report: no symbols above threshold"
    lines = [f"Top {min(top, len(symbols))} perf cycles:u hotspots ({perf_info.get('report_txt', '')}):"]
    lines.append(f"  {'pct':>6} {'shared object':<26} symbol")
    for row in symbols[:top]:
        lines.append(f"  {row['pct']:>5.2f}% {row['dso']:<26} {row['symbol']}")
    return "\n".join(lines)
