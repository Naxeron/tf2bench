"""Parse, summarize, and diff Source engine VPROF console reports.

TF2 on Linux is built with ``VPROF_LEVEL=1`` and exposes ``vprof_on``, ``vprof_off``,
``vprof_reset``, ``vprof_generate_report`` and ``vprof_generate_report_hierarchy`` without
requiring ``sv_cheats 1``.

Because those commands use ``DEFERRED_CON_COMMAND`` (a single static slot executed on the next
frame), callers must schedule them on separate demo ticks rather than chaining two in one tick.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .errors import ConfigError

_BEGIN = "******** BEGIN VPROF REPORT ********"
_END = "******** END VPROF REPORT ********"
_INCLUSIVE_HEADING = "-- Profile scopes sorted by time (including children) --"
_EXCLUSIVE_HEADING = "-- Profile scopes sorted by time (without children) --"
_HIERARCHY_HEADING = "-- Hierarchical Call Graph --"

# 10 trailing numeric columns emitted by DumpSorted() in tier0/vprof.cpp:
#   Calls Calls/Frame Time+Child Pct Time Pct Avg/Frame Avg/Call Avg-NoChild Peak
_ROW_RE = re.compile(
    r"^\s*(.+?)\s+"
    r"(\d+)\s+"
    r"([-+]?\d+(?:\.\d+)?)\s+"
    r"([-+]?\d+(?:\.\d+)?)\s+"
    r"([-+]?\d+(?:\.\d+)?)\s+"
    r"([-+]?\d+(?:\.\d+)?)\s+"
    r"([-+]?\d+(?:\.\d+)?)\s+"
    r"([-+]?\d+(?:\.\d+)?)\s+"
    r"([-+]?\d+(?:\.\d+)?)\s+"
    r"([-+]?\d+(?:\.\d+)?)\s+"
    r"([-+]?\d+(?:\.\d+)?)\s*$"
)

# Subsystem buckets for high-level CPU triage. Each bucket lists representative top-level scopes
# that do NOT double-count one another within the same bucket (first matched or summed exclusive).
SUBSYSTEM_SCOPES: dict[str, tuple[str, ...]] = {
    "Frame total": ("CEngine::Frame", "_Host_RunFrame"),
    "Render total": ("_Host_RunFrame_Render", "V_RenderView", "CViewRender::RenderView"),
    "Swap / MatQueue": (
        "CMaterialSystem::SwapBuffers",
        "CMaterialSystem::BeginFrame",
        "CMaterialSystem::EndFrame",
        "Mat_ThreadedEndframe",
        "CShaderAPIDx8::ForceHardwareSync",
    ),
    "World": (
        "BuildWorldRenderLists",
        "DrawWorld",
        "CViewRender::DrawTranslucentWorldInLeaves",
        "CViewRender::SetupVis",
    ),
    "Models / Props": (
        "CViewRender::DrawOpaqueRenderables",
        "CViewRender::DrawTranslucentRenderables",
        "CStaticPropMgr::DrawStaticProps",
        "C_BaseAnimating::SetupBones",
        "CModelRender::DrawModelSetup",
        "CModelRender::DrawModelExecute",
        "CStudioRender::DrawModel",
        "CViewRender::DrawViewModel",
    ),
    "Particles": (
        "ParticleMgr()->Simulate",
        "CParticleMSG::UpdateNewEffects",
        "CParticleCollection::Simulate",
        "CNewParticleEffect::DrawModel",
        "CParticleSystemMgr::DrawRenderCache",
        "CParticleCollection::GenerateSortedIndexList",
    ),
    "VGUI / HUD": (
        "CEngineVGui::Paint",
        "CEngineVGui::Simulate",
        "VGui_DrawHud",
    ),
    "Sound": ("_Host_RunFrame_Sound",),
    "Client Sim & Net": (
        "_Host_RunFrame - ClientDLL_Update",
        "Client SimulateEntities",
        "_Host_RunFrame_Client",
        "_Host_RunFrame_Input",
    ),
    "3D Sky / FX": (
        "CViewRender::Draw3dSkyboxworld",
        "CViewRender::PerformScreenSpaceEffects",
        "CViewRender::PerformScreenOverlay",
    ),
}


@dataclass(frozen=True)
class VprofScope:
    """One aggregated scope row from ``vprof_generate_report``."""

    name: str
    calls: int
    calls_per_frame: float
    time_ms: float
    pct_inclusive: float
    self_ms: float
    pct_self: float
    avg_frame_ms: float
    avg_call_ms: float
    avg_self_call_ms: float
    peak_ms: float
    self_frame_ms: float

    def to_json(self) -> dict:
        return asdict(self)


@dataclass
class VprofReport:
    """Parsed VPROF dump for one measured pass."""

    frames: int | None
    total_ms: float | None
    avg_frame_ms: float | None
    scopes: list[VprofScope] = field(default_factory=list)
    hierarchy: str = ""
    raw: str = ""

    def by_name(self) -> dict[str, VprofScope]:
        return {scope.name: scope for scope in self.scopes}

    def top_self(self, limit: int = 25) -> list[VprofScope]:
        return sorted(self.scopes, key=lambda s: s.self_frame_ms, reverse=True)[:limit]

    def top_inclusive(self, limit: int = 25) -> list[VprofScope]:
        return sorted(self.scopes, key=lambda s: s.avg_frame_ms, reverse=True)[:limit]

    def to_json(self) -> dict:
        return {
            "frames": self.frames,
            "total_ms": self.total_ms,
            "avg_frame_ms": self.avg_frame_ms,
            "scopes": [scope.to_json() for scope in self.scopes],
            "subsystems": subsystem_breakdown(self),
        }

    @classmethod
    def from_json(cls, data: dict) -> "VprofReport":
        scopes = [VprofScope(**row) for row in data.get("scopes", [])]
        return cls(
            frames=data.get("frames"),
            total_ms=data.get("total_ms"),
            avg_frame_ms=data.get("avg_frame_ms"),
            scopes=scopes,
        )


def extract_raw_blocks(console_text: str) -> list[str]:
    """Return every ``BEGIN VPROF REPORT .. END VPROF REPORT`` block in order."""
    blocks: list[str] = []
    pos = 0
    while True:
        start = console_text.find(_BEGIN, pos)
        if start < 0:
            break
        end = console_text.find(_END, start)
        if end < 0:
            break
        blocks.append(console_text[start:end + len(_END)])
        pos = end + len(_END)
    return blocks


def _estimate_frames(rows: list[tuple[str, int, float, float, float, float, float, float, float, float, float]]) -> int | None:
    """Recover ``g_TotalFrames`` from the numeric columns when ``VPRT_SUMMARY`` was omitted."""
    best: tuple[int, int] | None = None
    for _name, calls, calls_per_frame, time_ms, _pi, _sm, _ps, avg_frame_ms, *_rest in rows:
        if calls > 0 and calls_per_frame > 0:
            est = round(calls / calls_per_frame)
            if est > 0 and (best is None or calls > best[0]):
                best = (calls, est)
        elif time_ms > 0 and avg_frame_ms > 0:
            est = round(time_ms / avg_frame_ms)
            if est > 0 and best is None:
                best = (0, est)
    return best[1] if best is not None else None


def parse_block(block: str) -> VprofReport:
    """Parse a single VPROF report block (sorted table, hierarchy, or both)."""
    section: str | None = None
    raw_rows: dict[str, tuple[str, int, float, float, float, float, float, float, float, float, float]] = {}
    hierarchy_lines: list[str] = []
    frames_summary: int | None = None
    avg_frame_summary: float | None = None

    for line in block.splitlines():
        stripped = line.strip()
        if stripped == _INCLUSIVE_HEADING:
            section = "inclusive"
            continue
        if stripped == _EXCLUSIVE_HEADING:
            section = "exclusive"
            continue
        if stripped == _HIERARCHY_HEADING:
            section = "hierarchy"
            continue
        if stripped.startswith("-- ") and stripped.endswith(" --"):
            section = "other"
            continue
        if stripped in (_BEGIN, _END):
            section = None
            continue

        if section == "hierarchy":
            hierarchy_lines.append(line)
            continue

        if section in ("inclusive", "exclusive"):
            match = _ROW_RE.match(line)
            if not match:
                continue
            name = match.group(1).strip()
            if not name or name.startswith("---"):
                continue
            parsed = (
                name,
                int(match.group(2)),
                float(match.group(3)),
                float(match.group(4)),
                float(match.group(5)),
                float(match.group(6)),
                float(match.group(7)),
                float(match.group(8)),
                float(match.group(9)),
                float(match.group(10)),
                float(match.group(11)),
            )
            # Both sorted sections contain the exact same scopes; keep the first copy.
            raw_rows.setdefault(name, parsed)
        else:
            m_frames = re.match(r"^(\d+)\s+frames sampled for\s+([0-9.]+)\s+seconds$", stripped)
            if m_frames:
                frames_summary = int(m_frames.group(1))
            m_avg = re.match(r"^Average\s+[0-9.]+\s+fps,\s+([0-9.]+)\s+ms per frame$", stripped)
            if m_avg:
                avg_frame_summary = float(m_avg.group(1))

    raw_frames = frames_summary or _estimate_frames(list(raw_rows.values()))
    # TF2 calls MarkFrame() twice per real rendered frame in some loops, making CEngine::Frame
    # report Calls/Frame = 0.500 and halving Avg/Frame. Normalize per-frame numbers to real
    # CEngine::Frame calls when available.
    engine_row = raw_rows.get("CEngine::Frame") or raw_rows.get("_Host_RunFrame")
    frames = engine_row[1] if (engine_row is not None and engine_row[1] > 0) else raw_frames
    scopes: list[VprofScope] = []
    for name, calls, cpf, time_ms, pct_inc, self_ms, pct_self, avg_frame, avg_call, avg_self_call, peak in raw_rows.values():
        if frames and frames > 0:
            real_cpf = calls / frames
            real_avg_frame = time_ms / frames
            self_frame = self_ms / frames
        else:
            real_cpf = cpf
            real_avg_frame = avg_frame
            self_frame = avg_frame * (self_ms / time_ms) if time_ms > 0 else 0.0
        scopes.append(VprofScope(
            name=name,
            calls=calls,
            calls_per_frame=real_cpf,
            time_ms=time_ms,
            pct_inclusive=pct_inc,
            self_ms=self_ms,
            pct_self=pct_self,
            avg_frame_ms=real_avg_frame,
            avg_call_ms=avg_call,
            avg_self_call_ms=avg_self_call,
            peak_ms=peak,
            self_frame_ms=self_frame,
        ))
    scopes.sort(key=lambda s: s.avg_frame_ms, reverse=True)

    total_ms: float | None = None
    avg_frame_ms = avg_frame_summary
    by_name = {s.name: s for s in scopes}
    root = by_name.get("CEngine::Frame") or by_name.get("_Host_RunFrame") or (scopes[0] if scopes else None)
    if root is not None:
        if root.pct_inclusive > 0:
            total_ms = root.time_ms / (root.pct_inclusive / 100.0)
        else:
            total_ms = root.time_ms
        if avg_frame_ms is None and frames and frames > 0 and total_ms is not None:
            avg_frame_ms = total_ms / frames

    return VprofReport(
        frames=frames,
        total_ms=total_ms,
        avg_frame_ms=avg_frame_ms,
        scopes=scopes,
        hierarchy="\n".join(hierarchy_lines).strip(),
        raw=block,
    )


def parse_console(console_text: str) -> list[VprofReport]:
    """Parse all VPROF reports in a console log, merging adjacent sorted+hierarchy dumps."""
    blocks = extract_raw_blocks(console_text)
    reports: list[VprofReport] = []
    for block in blocks:
        parsed = parse_block(block)
        # Merge a standalone hierarchy dump right after its sorted scope report.
        if not parsed.scopes and parsed.hierarchy and reports and not reports[-1].hierarchy:
            reports[-1].hierarchy = parsed.hierarchy
            reports[-1].raw = reports[-1].raw + "\n\n" + parsed.raw
        else:
            reports.append(parsed)
    return reports


def subsystem_breakdown(report: VprofReport) -> dict[str, list[dict[str, float | str]]]:
    """Group key Source engine scopes into readable subsystem buckets."""
    by_name = report.by_name()
    out: dict[str, list[dict[str, float | str]]] = {}
    for group, names in SUBSYSTEM_SCOPES.items():
        entries: list[dict[str, float | str]] = []
        for name in names:
            scope = by_name.get(name)
            if scope is not None:
                entries.append({
                    "scope": scope.name,
                    "avg_frame_ms": round(scope.avg_frame_ms, 4),
                    "self_frame_ms": round(scope.self_frame_ms, 4),
                    "pct_inclusive": round(scope.pct_inclusive, 2),
                    "calls_per_frame": round(scope.calls_per_frame, 2),
                    "peak_ms": round(scope.peak_ms, 2),
                })
        if entries:
            out[group] = entries
    return out


def diff_reports(base: VprofReport, candidate: VprofReport, *, by: str = "self", limit: int = 25) -> list[dict]:
    """Compare two VPROF reports per scope (negative delta_ms means candidate is faster)."""
    base_map = base.by_name()
    cand_map = candidate.by_name()
    rows: list[dict] = []
    for name in sorted(set(base_map) | set(cand_map)):
        b = base_map.get(name)
        c = cand_map.get(name)
        b_inc = b.avg_frame_ms if b else 0.0
        c_inc = c.avg_frame_ms if c else 0.0
        b_self = b.self_frame_ms if b else 0.0
        c_self = c.self_frame_ms if c else 0.0
        b_cpf = b.calls_per_frame if b else 0.0
        c_cpf = c.calls_per_frame if c else 0.0
        rows.append({
            "scope": name,
            "base_inc_ms": b_inc,
            "cand_inc_ms": c_inc,
            "delta_inc_ms": c_inc - b_inc,
            "base_self_ms": b_self,
            "cand_self_ms": c_self,
            "delta_self_ms": c_self - b_self,
            "base_cpf": b_cpf,
            "cand_cpf": c_cpf,
            "delta_cpf": c_cpf - b_cpf,
        })
    key = "delta_inc_ms" if by == "inclusive" else "delta_self_ms"
    rows.sort(key=lambda r: abs(r[key]), reverse=True)
    return rows[:limit]


def format_report(report: VprofReport, top: int = 25) -> str:
    """Human-readable summary of a parsed VPROF report."""
    lines: list[str] = []
    header = "VPROF summary:"
    if report.frames is not None:
        header += f" {report.frames} frames"
    if report.avg_frame_ms is not None and report.avg_frame_ms > 0:
        header += f", {report.avg_frame_ms:.3f} ms/frame ({1000.0 / report.avg_frame_ms:.1f} fps)"
    lines.append(header)

    subs = subsystem_breakdown(report)
    if subs:
        lines.append("\nKey engine scopes (inclusive / self ms per frame):")
        lines.append(f"  {'subsystem':<18} {'scope':<44} {'inc ms':>8} {'self ms':>8} {'pct':>6} {'calls/f':>8} {'peak':>7}")
        for group, entries in subs.items():
            for idx, item in enumerate(entries):
                label = group if idx == 0 else ""
                lines.append(
                    f"  {label:<18} {str(item['scope']):<44} {item['avg_frame_ms']:>8.3f} "
                    f"{item['self_frame_ms']:>8.3f} {item['pct_inclusive']:>5.1f}% "
                    f"{item['calls_per_frame']:>8.1f} {item['peak_ms']:>7.2f}"
                )

    lines.append(f"\nTop {top} scopes by exclusive (self) time per frame:")
    lines.append(f"  {'scope':<52} {'self ms':>8} {'self%':>6} {'inc ms':>8} {'calls/f':>8} {'peak':>7}")
    for s in report.top_self(top):
        lines.append(
            f"  {s.name:<52} {s.self_frame_ms:>8.3f} {s.pct_self:>5.1f}% {s.avg_frame_ms:>8.3f} "
            f"{s.calls_per_frame:>8.1f} {s.peak_ms:>7.2f}"
        )

    lines.append(f"\nTop {top} scopes by inclusive time per frame:")
    lines.append(f"  {'scope':<52} {'inc ms':>8} {'inc%':>6} {'self ms':>8} {'calls/f':>8} {'peak':>7}")
    for s in report.top_inclusive(top):
        lines.append(
            f"  {s.name:<52} {s.avg_frame_ms:>8.3f} {s.pct_inclusive:>5.1f}% {s.self_frame_ms:>8.3f} "
            f"{s.calls_per_frame:>8.1f} {s.peak_ms:>7.2f}"
        )
    return "\n".join(lines)


def format_diff(base: VprofReport, candidate: VprofReport, *, by: str = "self", limit: int = 25) -> str:
    """Human-readable delta table between two VPROF reports (negative = faster)."""
    lines: list[str] = []
    if base.avg_frame_ms and candidate.avg_frame_ms:
        delta = candidate.avg_frame_ms - base.avg_frame_ms
        lines.append(
            f"Frame time: {base.avg_frame_ms:.3f} ms -> {candidate.avg_frame_ms:.3f} ms "
            f"({delta:+.3f} ms/frame, {1000.0 / base.avg_frame_ms:.1f} -> {1000.0 / candidate.avg_frame_ms:.1f} fps)"
        )
    rows = diff_reports(base, candidate, by=by, limit=limit)
    lines.append(f"\nTop {limit} scope deltas by {by} time (negative ms = faster):")
    lines.append(f"  {'scope':<48} {'base ms':>8} {'cand ms':>8} {'delta':>8} {'d_inc':>8} {'d_calls/f':>10}")
    for r in rows:
        if by == "inclusive":
            b_val, c_val, d_val = r["base_inc_ms"], r["cand_inc_ms"], r["delta_inc_ms"]
        else:
            b_val, c_val, d_val = r["base_self_ms"], r["cand_self_ms"], r["delta_self_ms"]
        lines.append(
            f"  {r['scope']:<48} {b_val:>8.3f} {c_val:>8.3f} {d_val:>+8.3f} "
            f"{r['delta_inc_ms']:>+8.3f} {r['delta_cpf']:>+10.1f}"
        )
    return "\n".join(lines)


def load_path(path: Path) -> VprofReport:
    """Load a saved ``VprofReport`` from a JSON file, run directory, text report, or console.log."""
    target = Path(path).expanduser().resolve()
    if not target.exists():
        raise ConfigError(f"Path not found: {path}")
    if target.is_dir():
        candidates = sorted(target.glob("**/vprof_p*.json"))
        if candidates:
            return VprofReport.from_json(json.loads(candidates[0].read_text(encoding="utf-8")))
        txt_candidates = sorted(target.glob("**/vprof_p*.txt")) + sorted(target.glob("**/console.log"))
        for cand in txt_candidates:
            reports = parse_console(cand.read_text(encoding="utf-8", errors="replace"))
            if reports:
                return reports[0]
        raise ConfigError(f"No VPROF report found under {target}")
    if target.suffix.lower() == ".json":
        return VprofReport.from_json(json.loads(target.read_text(encoding="utf-8")))
    reports = parse_console(target.read_text(encoding="utf-8", errors="replace"))
    if not reports:
        raise ConfigError(f"No VPROF report found in {target}")
    return reports[0]
