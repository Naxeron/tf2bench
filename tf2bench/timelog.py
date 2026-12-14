"""Parse, summarize, and diff Source engine ``-profile`` (``timestamped.log``) captures.

When TF2 is launched with ``-profile``, ``COM_TimestampedLog()`` (``tier0/dbg.cpp``) writes
cumulative and delta timestamps at 0.1 ms precision to ``timestamped.log`` in the game root.
This module breaks those logs into startup and per-demo-load phases, computes per-load deltas
for the engine's cumulative sound/model timers, and formats readable reports and diffs.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .errors import ConfigError

_LINE_RE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*/\s*([0-9]+(?:\.[0-9]+)?):\s*(.*)$")
_MAP_FINISH_RE = re.compile(r"Map_LoadModel:\s*Finish\s*-\s*loading took\s+([0-9.]+)\s+seconds")
_FLOAT_TAIL_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)(?:\s+-\w+)?\s*$")
_INFO_VDF_RE = re.compile(r"^KeyValues::LoadFromFile\((.+[/\\]info\.vdf)\):\s*End\s*/\s*(Success|FileNotFound)$")
_VMT_MISS_RE = re.compile(r"^KeyValues::LoadFromFile\((?:GAME/)?materials/([^)]+\.vmt)\):\s*End\s*/\s*FileNotFound$")
_CLIENT_PHASE_RE = re.compile(r"^TF2BENCH_CLIENT:\s*([^:]+):\s*(Start|End)$")

# Ordered startup phase keys and human labels for tables and diffs.
STARTUP_PHASE_LABELS: tuple[tuple[str, str], ...] = (
    ("load_app_systems_s", "AppSystems / DLLs"),
    ("steam_init_s", "SteamAPI init"),
    ("filesystem_init_s", "COM_InitFilesystem (VPK + search paths)"),
    ("window_and_video_s", "Window / video / SetMode"),
    ("startup_video_sleep_s", "PlayStartupVideos (fullscreen sleep)"),
    ("startup_graphic_s", "DrawStartupGraphic"),
    ("server_dll_init_s", "SV_InitGameDLL (soundscripts + server PCFs)"),
    ("engine_vgui_s", "EngineVGui + SourceScheme + GameUI"),
    ("client_dll_pre_custom_s", "ClientDLL_Init (client PCFs)"),
    ("custom_mod_check_s", "CheckCustomModSearchPaths (info.vdf)"),
    ("client_hud_and_postinit_s", "ClientScheme + HUD + Host_PostInit (items_game)"),
    ("vguipreload_parse_s", "vguipreload.res KeyValues parse"),
    ("vguipreload_upload_s", "vguipreload ImagePanel uploads"),
    ("post_vgui_to_ready_s", "Post-preload / audio / menu settle"),
    ("total_to_ready_s", "Total startup (to ready)"),
)

DEMO_PHASE_LABELS: tuple[tuple[str, str], ...] = (
    ("dialog_to_server_info_s", "LoadingDialog -> ProcessServerInfo"),
    ("process_server_info_s", "ProcessServerInfo + CreateStringTable"),
    ("signon_new_pre_bsp_s", "Signon NEW pre-BSP (MD5 + BSP mount)"),
    ("map_load_model_s", "Map_LoadModel (BSP + CM_LoadMap + LZMA)"),
    ("stringtable_and_materials_s", "StringTable callbacks + CacheUsedMaterials"),
    ("r_level_init_s", "R_LevelInit (static props + world geom)"),
    ("level_init_pre_entity_s", "LevelInitPreEntity (map PCFs + soundscapes)"),
    ("entity_spawn_s", "dem_stringtables + entity creation"),
    ("fully_connected_s", "CL_FullyConnected (lighting + purge)"),
    ("total_load_s", "Total demo load (ServerInfo -> Complete)"),
    ("engine_sound_s", "  [engine] Sound loading"),
    ("engine_model_total_s", "  [engine] Model loading total"),
    ("engine_model_studio_s", "  [engine] Model loading studio"),
    ("engine_model_world_s", "  [engine] Model loading world"),
    ("engine_model_materials_s", "  [engine] Mod_GetModelMaterials"),
    ("engine_model_vcollide_async_s", "  [engine] GetVCollide async"),
)


@dataclass(frozen=True)
class TimelogEntry:
    """One timestamped line emitted by ``COM_TimestampedLog``."""

    line: int
    elapsed: float
    delta: float
    message: str


@dataclass(frozen=True)
class TopStep:
    """One notable single-step gap in ``timestamped.log``."""

    line: int
    elapsed: float
    delta: float
    after: str
    message: str

    def to_json(self) -> dict:
        return asdict(self)


@dataclass
class StartupBreakdown:
    """Startup phase timings in seconds (None when the anchor was absent)."""

    load_app_systems_s: float | None = None
    steam_init_s: float | None = None
    filesystem_init_s: float | None = None
    window_and_video_s: float | None = None
    startup_video_sleep_s: float | None = None
    startup_graphic_s: float | None = None
    server_dll_init_s: float | None = None
    engine_vgui_s: float | None = None
    client_dll_pre_custom_s: float | None = None
    custom_mod_check_s: float | None = None
    client_hud_and_postinit_s: float | None = None
    vguipreload_parse_s: float | None = None
    vguipreload_upload_s: float | None = None
    post_vgui_to_ready_s: float | None = None
    total_to_ready_s: float | None = None
    reload_font_glyphs_s: float = 0.0
    reload_font_glyphs_calls: int = 0
    info_vdf_found: int = 0
    info_vdf_missing: int = 0
    vguipreload_vmt_loads: int = 0
    client_phases: dict[str, float] = field(default_factory=dict)

    def to_json(self) -> dict:
        return asdict(self)


@dataclass
class DemoLoadBreakdown:
    """Phase timings (seconds) for one ``ProcessServerInfo .. Map Load Complete`` load."""

    index: int
    start_elapsed: float
    end_elapsed: float
    dialog_to_server_info_s: float | None = None
    process_server_info_s: float | None = None
    signon_new_pre_bsp_s: float | None = None
    map_load_model_s: float | None = None
    cm_load_map_s: float | None = None
    mod_load_lighting_s: float | None = None
    stringtable_and_materials_s: float | None = None
    r_level_init_s: float | None = None
    level_init_pre_entity_s: float | None = None
    entity_spawn_s: float | None = None
    fully_connected_s: float | None = None
    total_load_s: float | None = None
    engine_sound_s: float | None = None
    engine_model_total_s: float | None = None
    engine_model_studio_s: float | None = None
    engine_model_world_s: float | None = None
    engine_model_materials_s: float | None = None
    engine_model_vcollide_async_s: float | None = None
    vmt_misses: int = 0
    doubled_vmt_misses: int = 0
    model_loads: int = 0
    client_phases: dict[str, float] = field(default_factory=dict)

    def to_json(self) -> dict:
        return asdict(self)


@dataclass
class TimelogReport:
    """Structured analysis of a complete ``timestamped.log`` capture."""

    line_count: int
    total_elapsed_s: float | None
    startup: StartupBreakdown
    demo_loads: list[DemoLoadBreakdown] = field(default_factory=list)
    top_startup_steps: list[TopStep] = field(default_factory=list)

    def to_json(self) -> dict:
        return {
            "line_count": self.line_count,
            "total_elapsed_s": self.total_elapsed_s,
            "startup": self.startup.to_json(),
            "demo_loads": [d.to_json() for d in self.demo_loads],
            "top_startup_steps": [s.to_json() for s in self.top_startup_steps],
        }

    @classmethod
    def from_json(cls, data: dict) -> "TimelogReport":
        startup = StartupBreakdown(**data["startup"])
        loads = [DemoLoadBreakdown(**row) for row in data.get("demo_loads", [])]
        steps = [TopStep(**row) for row in data.get("top_startup_steps", [])]
        return cls(
            line_count=int(data.get("line_count", 0)),
            total_elapsed_s=data.get("total_elapsed_s"),
            startup=startup,
            demo_loads=loads,
            top_startup_steps=steps,
        )


def parse_entries(text: str) -> list[TimelogEntry]:
    """Parse ``COM_TimestampedLog`` lines into ``TimelogEntry`` objects."""
    entries: list[TimelogEntry] = []
    for line_no, raw in enumerate(text.splitlines(), 1):
        match = _LINE_RE.match(raw)
        if match:
            entries.append(TimelogEntry(
                line=line_no,
                elapsed=float(match.group(1)),
                delta=float(match.group(2)),
                message=match.group(3),
            ))
    return entries


def _first_idx(entries: list[TimelogEntry], predicate, start: int = 0, end: int | None = None) -> int | None:
    hi = len(entries) if end is None else min(end, len(entries))
    for i in range(max(0, start), hi):
        if predicate(entries[i].message):
            return i
    return None


def _last_idx(entries: list[TimelogEntry], predicate, start: int = 0, end: int | None = None) -> int | None:
    hi = len(entries) if end is None else min(end, len(entries))
    for i in range(hi - 1, max(0, start) - 1, -1):
        if predicate(entries[i].message):
            return i
    return None


def _span(entries: list[TimelogEntry], a: int | None, b: int | None) -> float | None:
    if a is None or b is None or b < a:
        return None
    return max(0.0, entries[b].elapsed - entries[a].elapsed)


def _is_doubled_material_path(rel_vmt: str) -> bool:
    """True for duplicated prefix misses like ``console/models/foo/console/models/foo.vmt``."""
    parts = [p.lower() for p in rel_vmt.replace("\\", "/").split("/") if p]
    if len(parts) < 4:
        return False
    # Check if any 2-segment prefix repeats later in the path (e.g. models/weapons/.../models/weapons/...).
    for width in (3, 2):
        if len(parts) >= 2 * width:
            prefix = parts[:width]
            for pos in range(1, len(parts) - width + 1):
                if parts[pos:pos + width] == prefix:
                    return True
    return False


def _extract_client_phases(entries: list[TimelogEntry], start: int, end: int) -> dict[str, float]:
    """Sum ``TF2BENCH_CLIENT: <phase>: Start`` .. ``End`` intervals inside ``entries[start:end]``."""
    starts: dict[str, float] = {}
    totals: dict[str, float] = {}
    for entry in entries[max(0, start):min(len(entries), end)]:
        m = _CLIENT_PHASE_RE.match(entry.message)
        if not m:
            continue
        phase, kind = m.group(1).strip(), m.group(2)
        if kind == "Start":
            starts[phase] = entry.elapsed
        elif kind == "End" and phase in starts:
            totals[phase] = round(totals.get(phase, 0.0) + max(0.0, entry.elapsed - starts.pop(phase)), 6)
    return totals


def _extract_startup(entries: list[TimelogEntry], startup_end: int) -> tuple[StartupBreakdown, list[TopStep]]:
    sb = StartupBreakdown()
    if not entries or startup_end <= 0:
        return sb, []

    idx_app = _first_idx(entries, lambda m: m.startswith("LoadAppSystems:"), 0, startup_end)
    idx_steam = _first_idx(entries, lambda m: "Steam3Client().Activate()" in m, 0, startup_end)
    idx_fs = _first_idx(entries, lambda m: m.startswith("COM_InitFilesystem("), 0, startup_end)
    idx_fs_end = (
        _first_idx(entries, lambda m: m == "KeyValues::LoadFromFile(gameinfo.txt): Begin", idx_fs + 1, startup_end)
        if idx_fs is not None else None
    )
    idx_game_init = _first_idx(entries, lambda m: m == "game->Init", 0, startup_end)
    if idx_fs_end is None:
        idx_fs_end = idx_game_init
    idx_setmode_end = _first_idx(entries, lambda m: m == "SetMode - Finish", 0, startup_end)
    idx_audio_early = (
        _first_idx(entries, lambda m: m.startswith("audiosourcecache->Init("), idx_setmode_end, startup_end)
        if idx_setmode_end is not None else None
    )
    idx_gfx_start = _first_idx(entries, lambda m: m == "DrawStartupGraphic - Start", 0, startup_end)
    idx_gfx_end = _first_idx(entries, lambda m: m == "DrawStartupGraphic - Finish", 0, startup_end)
    idx_sv_init = _first_idx(entries, lambda m: m == "SV_InitGameDLL", 0, startup_end)
    idx_sv_done = _first_idx(entries, lambda m: m == "SV_InitSendTables", 0, startup_end)
    idx_vgui = _first_idx(entries, lambda m: m == "EngineVGui()->Init()", 0, startup_end)
    idx_client = _first_idx(entries, lambda m: m == "ClientDLL_Init()", 0, startup_end)

    # CheckCustomModSearchPaths(): first info.vdf check after ClientDLL_Init -> scripts/vgui_screens.txt
    idx_info_first = (
        _first_idx(entries, lambda m: "/info.vdf): Begin" in m or "\\info.vdf): Begin" in m, idx_client, startup_end)
        if idx_client is not None else None
    )
    idx_vgui_screens = (
        _first_idx(entries, lambda m: "scripts/vgui_screens.txt): Begin" in m, idx_client, startup_end)
        if idx_client is not None else None
    )
    if idx_info_first is not None:
        info_end = idx_vgui_screens if idx_vgui_screens is not None else startup_end
        for entry in entries[idx_info_first:info_end]:
            m = _INFO_VDF_RE.match(entry.message)
            if m:
                if m.group(2) == "Success":
                    sb.info_vdf_found += 1
                else:
                    sb.info_vdf_missing += 1

    # vguipreload.res parse & ImagePanel uploads (may be absent when casual-pre-loader isn't installed)
    vgui_search_from = idx_vgui_screens if idx_vgui_screens is not None else (idx_client or 0)
    idx_preload_begin = _first_idx(
        entries, lambda m: "vguipreload.res): Begin" in m and m.startswith("KeyValues::LoadFromFile("),
        vgui_search_from, startup_end,
    )
    idx_preload_end = (
        _last_idx(entries, lambda m: "vguipreload.res): End" in m, idx_preload_begin, startup_end)
        if idx_preload_begin is not None else None
    )
    idx_preload_upload_end = (
        _last_idx(entries, lambda m: "materials/vgui/../" in m, idx_preload_end, startup_end)
        if idx_preload_end is not None else None
    )

    if idx_app is not None:
        sb.load_app_systems_s = entries[idx_app].elapsed
    sb.steam_init_s = _span(entries, idx_app, idx_steam)
    sb.filesystem_init_s = _span(entries, idx_fs, idx_fs_end)
    video_end = idx_audio_early if (idx_audio_early is not None and idx_gfx_start is not None and idx_audio_early < idx_gfx_start) else idx_setmode_end
    sb.window_and_video_s = _span(entries, idx_fs_end, video_end)
    sb.startup_video_sleep_s = _span(entries, video_end, idx_gfx_start)
    sb.startup_graphic_s = _span(entries, idx_gfx_start, idx_gfx_end)
    sb.server_dll_init_s = _span(entries, idx_sv_init, idx_sv_done)
    sb.engine_vgui_s = _span(entries, idx_vgui, idx_client)

    if idx_client is not None:
        if idx_info_first is not None:
            sb.client_dll_pre_custom_s = _span(entries, idx_client, idx_info_first)
            sb.custom_mod_check_s = _span(entries, idx_info_first, idx_vgui_screens)
        elif idx_vgui_screens is not None:
            sb.client_dll_pre_custom_s = _span(entries, idx_client, idx_vgui_screens)
            sb.custom_mod_check_s = 0.0

    hud_start = idx_vgui_screens if idx_vgui_screens is not None else idx_client
    if idx_preload_begin is not None and idx_preload_end is not None:
        sb.client_hud_and_postinit_s = _span(entries, hud_start, idx_preload_begin)
        sb.vguipreload_parse_s = _span(entries, idx_preload_begin, idx_preload_end)
        if idx_preload_upload_end is not None:
            sb.vguipreload_upload_s = _span(entries, idx_preload_end, idx_preload_upload_end)
            sb.vguipreload_vmt_loads = sum(
                1 for e in entries[idx_preload_end:idx_preload_upload_end + 1]
                if e.message.startswith("KeyValues::LoadFromFile(") and "materials/vgui/../" in e.message and ": Begin" in e.message
            )
            sb.post_vgui_to_ready_s = _span(entries, idx_preload_upload_end, startup_end - 1 if startup_end == len(entries) else startup_end)
        else:
            sb.vguipreload_upload_s = 0.0
            sb.post_vgui_to_ready_s = _span(entries, idx_preload_end, startup_end - 1 if startup_end == len(entries) else startup_end)
    else:
        end_idx = startup_end - 1 if startup_end == len(entries) else startup_end
        sb.client_hud_and_postinit_s = _span(entries, hud_start, end_idx)
        sb.vguipreload_parse_s = 0.0
        sb.vguipreload_upload_s = 0.0
        sb.post_vgui_to_ready_s = 0.0

    ready_idx = startup_end if startup_end < len(entries) else len(entries) - 1
    sb.total_to_ready_s = entries[ready_idx].elapsed

    # Sum ReloadFontGlyphs(): Start -> End pairs during startup.
    font_start: float | None = None
    for entry in entries[:startup_end]:
        if entry.message == "ReloadFontGlyphs(): Start":
            font_start = entry.elapsed
        elif entry.message == "ReloadFontGlyphs(): End" and font_start is not None:
            sb.reload_font_glyphs_s += max(0.0, entry.elapsed - font_start)
            sb.reload_font_glyphs_calls += 1
            font_start = None

    sb.client_phases = _extract_client_phases(entries, 0, startup_end)

    top_raw = sorted(range(startup_end), key=lambda i: entries[i].delta, reverse=True)[:15]
    top_steps = [
        TopStep(
            line=entries[i].line,
            elapsed=entries[i].elapsed,
            delta=entries[i].delta,
            after=entries[i - 1].message if i > 0 else "(start)",
            message=entries[i].message,
        )
        for i in top_raw
        if entries[i].delta >= 0.01
    ]
    return sb, top_steps


def _parse_trailing_float(msg: str) -> float | None:
    match = _FLOAT_TAIL_RE.search(msg)
    return float(match.group(1)) if match else None


def _extract_demo_loads(entries: list[TimelogEntry]) -> tuple[int, list[DemoLoadBreakdown]]:
    """Find every ``CBaseClient::ProcessServerInfo .. *** Map Load Complete`` window."""
    starts: list[int] = []
    for i, entry in enumerate(entries):
        if entry.message == "CBaseClient::ProcessServerInfo":
            starts.append(i)

    if not starts:
        return len(entries), []

    loads: list[DemoLoadBreakdown] = []
    prev_cum: dict[str, float] = {}

    for load_num, start_idx in enumerate(starts, 1):
        search_end = starts[load_num] if load_num < len(starts) else len(entries)
        complete_idx = _first_idx(entries, lambda m: m == "*** Map Load Complete", start_idx, search_end)
        if complete_idx is None:
            continue
        end_idx = complete_idx
        if end_idx + 1 < search_end and entries[end_idx + 1].message == "CClientState::SetSignonState: end 6":
            end_idx = end_idx + 1

        dl = DemoLoadBreakdown(
            index=load_num,
            start_elapsed=entries[start_idx].elapsed,
            end_elapsed=entries[end_idx].elapsed,
            total_load_s=max(0.0, entries[end_idx].elapsed - entries[start_idx].elapsed),
        )

        # For reloads (2+), capture LoadingDialogNoBanner.res -> ProcessServerInfo cleanly.
        if load_num > 1 and loads:
            prev_end_idx = _first_idx(entries, lambda m: m == "*** Map Load Complete", starts[load_num - 2], start_idx)
            search_from = (prev_end_idx + 1) if prev_end_idx is not None else 0
            dlg_idx = _first_idx(
                entries,
                lambda m: "LoadingDialogNoBanner.res): Begin" in m and m.startswith("KeyValues::LoadFromFile("),
                search_from,
                start_idx,
            )
            if dlg_idx is not None:
                dl.dialog_to_server_info_s = max(0.0, entries[start_idx].elapsed - entries[dlg_idx].elapsed)

        idx_s3 = _first_idx(entries, lambda m: m == "CClientState::SetSignonState: start 3", start_idx, end_idx + 1)
        idx_map_start = _first_idx(entries, lambda m: m == "Map_LoadModel: Start", start_idx, end_idx + 1)
        idx_cm = _first_idx(entries, lambda m: m == "CM_LoadMap", start_idx, end_idx + 1)
        idx_verts = _first_idx(entries, lambda m: m == "Mod_LoadVertices", start_idx, end_idx + 1)
        idx_light = _first_idx(entries, lambda m: m == "Mod_LoadLighting", start_idx, end_idx + 1)
        idx_prim = _first_idx(entries, lambda m: m == "Mod_LoadPrimitives", start_idx, end_idx + 1)
        idx_map_end = _first_idx(entries, lambda m: m.startswith("Map_LoadModel: Finish"), start_idx, end_idx + 1)
        idx_r_start = _first_idx(entries, lambda m: m == "R_LevelInit: Start", start_idx, end_idx + 1)
        idx_r_end = _first_idx(entries, lambda m: m == "R_LevelInit: Finish", start_idx, end_idx + 1)
        idx_pre_start = _first_idx(entries, lambda m: m == "LevelInitPreEntity: start 5", start_idx, end_idx + 1)
        idx_pre_end = _first_idx(entries, lambda m: m == "LevelInitPreEntity: end 5", start_idx, end_idx + 1)
        idx_s5_end = _first_idx(entries, lambda m: m == "CClientState::SetSignonState: end 5", start_idx, end_idx + 1)
        idx_s6_start = _first_idx(entries, lambda m: m == "CClientState::SetSignonState: start 6", start_idx, end_idx + 1)

        dl.process_server_info_s = _span(entries, start_idx, idx_s3)
        dl.signon_new_pre_bsp_s = _span(entries, idx_s3, idx_map_start)
        if idx_map_end is not None:
            m_map = _MAP_FINISH_RE.search(entries[idx_map_end].message)
            dl.map_load_model_s = float(m_map.group(1)) if m_map else _span(entries, idx_map_start, idx_map_end)
        dl.cm_load_map_s = _span(entries, idx_cm, idx_verts)
        dl.mod_load_lighting_s = _span(entries, idx_light, idx_prim)
        dl.stringtable_and_materials_s = _span(entries, idx_map_end, idx_r_start)
        dl.r_level_init_s = _span(entries, idx_r_start, idx_r_end)
        dl.level_init_pre_entity_s = _span(entries, idx_pre_start, idx_pre_end)
        dl.entity_spawn_s = _span(entries, idx_s5_end or idx_pre_end, idx_s6_start)
        dl.fully_connected_s = _span(entries, idx_s6_start, end_idx)

        # Count VMT misses (especially doubled console/models/.../console/models/... paths) and model loads.
        cum_raw: dict[str, float] = {}
        for entry in entries[start_idx:end_idx + 1]:
            msg = entry.message
            if msg.startswith("Load of "):
                dl.model_loads += 1
            elif msg.endswith(": End / FileNotFound"):
                m_vmt = _VMT_MISS_RE.match(msg)
                if m_vmt:
                    dl.vmt_misses += 1
                    if _is_doubled_material_path(m_vmt.group(1)):
                        dl.doubled_vmt_misses += 1
            elif msg.startswith("Sound Loading time "):
                val = _parse_trailing_float(msg)
                if val is not None:
                    cum_raw["sound"] = val
            elif msg.startswith("Model Loading time studio "):
                val = _parse_trailing_float(msg)
                if val is not None:
                    cum_raw["model_studio"] = val
            elif msg.startswith("Model Loading time world "):
                val = _parse_trailing_float(msg)
                if val is not None:
                    cum_raw["model_world"] = val
            elif msg.startswith("Model loading time Mod_GetModelMaterials only "):
                val = _parse_trailing_float(msg)
                if val is not None:
                    cum_raw["model_materials"] = val
            elif msg.startswith("Model Loading time GetVCollide ") and msg.endswith("-async"):
                val = _parse_trailing_float(msg)
                if val is not None:
                    cum_raw["model_vcollide_async"] = val
            elif msg.startswith("Model Loading time ") and len(msg.split()) == 4:
                val = _parse_trailing_float(msg)
                if val is not None:
                    cum_raw["model_total"] = val

        # Convert engine cumulative counters into per-load deltas.
        def delta_counter(key: str) -> float | None:
            if key not in cum_raw:
                return None
            cur = cum_raw[key]
            prev = prev_cum.get(key, 0.0)
            prev_cum[key] = cur
            return max(0.0, cur - prev)

        dl.engine_sound_s = delta_counter("sound")
        dl.engine_model_total_s = delta_counter("model_total")
        dl.engine_model_studio_s = delta_counter("model_studio")
        dl.engine_model_world_s = delta_counter("model_world")
        dl.engine_model_materials_s = delta_counter("model_materials")
        dl.engine_model_vcollide_async_s = delta_counter("model_vcollide_async")
        dl.client_phases = _extract_client_phases(entries, start_idx, end_idx + 1)
        loads.append(dl)

    return starts[0], loads


def parse_timelog(text: str) -> TimelogReport:
    """Parse a full ``timestamped.log`` text into startup + per-demo-load breakdowns."""
    entries = parse_entries(text)
    if not entries:
        return TimelogReport(line_count=0, total_elapsed_s=None, startup=StartupBreakdown())
    startup_end, demo_loads = _extract_demo_loads(entries)
    startup, top_steps = _extract_startup(entries, startup_end)
    return TimelogReport(
        line_count=len(entries),
        total_elapsed_s=entries[-1].elapsed,
        startup=startup,
        demo_loads=demo_loads,
        top_startup_steps=top_steps,
    )


def format_report(report: TimelogReport, *, top_steps: int = 8) -> str:
    """Human-readable startup and demo-load breakdown from ``timestamped.log``."""
    lines = [f"COM_TimestampedLog profile ({report.line_count} lines):"]
    sb = report.startup
    total = sb.total_to_ready_s or 0.0

    lines.append("\nStartup phases:")
    lines.append(f"  {'phase':<48} {'seconds':>9} {'share':>7}")
    for key, label in STARTUP_PHASE_LABELS:
        val = getattr(sb, key)
        if val is None:
            continue
        pct = (val / total * 100.0) if total > 0 else 0.0
        lines.append(f"  {label:<48} {val:>8.3f}s {pct:>6.1f}%")
    lines.append(
        f"  diagnostics: info.vdf found={sb.info_vdf_found}, missing={sb.info_vdf_missing}; "
        f"vguipreload VMT loads={sb.vguipreload_vmt_loads}; "
        f"ReloadFontGlyphs={sb.reload_font_glyphs_s * 1000.0:.1f} ms ({sb.reload_font_glyphs_calls} calls)"
    )
    if sb.client_phases:
        lines.append("\n  Instrumented client.so startup phases:")
        for phase, sec in sb.client_phases.items():
            lines.append(f"    {phase:<46} {sec:>8.3f}s")

    for dl in report.demo_loads:
        tag = "cold" if dl.index == 1 else f"load #{dl.index}"
        lines.append(f"\nDemo load #{dl.index} ({tag}, t={dl.start_elapsed:.3f}s..{dl.end_elapsed:.3f}s):")
        lines.append(f"  {'phase':<48} {'seconds':>9}")
        for key, label in DEMO_PHASE_LABELS:
            val = getattr(dl, key)
            if val is None:
                continue
            lines.append(f"  {label:<48} {val:>8.3f}s")
        lines.append(
            f"  diagnostics: model loads={dl.model_loads}, VMT FileNotFound={dl.vmt_misses} "
            f"(doubled-path misses={dl.doubled_vmt_misses})"
        )
        if dl.client_phases:
            lines.append("  Instrumented client.so level-init phases:")
            for phase, sec in dl.client_phases.items():
                lines.append(f"    {phase:<46} {sec:>8.3f}s")

    if top_steps > 0 and report.top_startup_steps:
        lines.append(f"\nTop {min(top_steps, len(report.top_startup_steps))} single-step startup gaps:")
        for step in report.top_startup_steps[:top_steps]:
            lines.append(f"  L{step.line:<6d} t={step.elapsed:>7.3f}s (+{step.delta:>6.3f}s)  {step.message[:76]}")

    return "\n".join(lines)


def format_diff(base: TimelogReport, cand: TimelogReport) -> str:
    """Phase-by-phase delta table between two ``timestamped.log`` reports (negative = faster)."""
    lines = ["COM_TimestampedLog diff (negative = candidate faster):"]
    lines.append("\nStartup phases:")
    lines.append(f"  {'phase':<46} {'base':>8} {'cand':>8} {'delta':>9} {'pct':>8}")
    for key, label in STARTUP_PHASE_LABELS:
        b_val = getattr(base.startup, key)
        c_val = getattr(cand.startup, key)
        if b_val is None and c_val is None:
            continue
        b_num = b_val or 0.0
        c_num = c_val or 0.0
        delta = c_num - b_num
        pct = f"{(delta / b_num) * 100.0:+7.1f}%" if b_num > 0.0005 else "     n/a"
        lines.append(f"  {label:<46} {b_num:>7.3f}s {c_num:>7.3f}s {delta:>+8.3f}s {pct}")
    lines.append(
        f"  diagnostics: info.vdf missing {base.startup.info_vdf_missing} -> {cand.startup.info_vdf_missing}, "
        f"vguipreload VMTs {base.startup.vguipreload_vmt_loads} -> {cand.startup.vguipreload_vmt_loads}"
    )
    all_startup_cli = list(dict.fromkeys([*base.startup.client_phases, *cand.startup.client_phases]))
    if all_startup_cli:
        lines.append("  Instrumented client.so startup phases:")
        for phase in all_startup_cli:
            b_num = base.startup.client_phases.get(phase, 0.0)
            c_num = cand.startup.client_phases.get(phase, 0.0)
            delta = c_num - b_num
            pct = f"{(delta / b_num) * 100.0:+7.1f}%" if b_num > 0.0005 else "     n/a"
            lines.append(f"    {phase:<44} {b_num:>7.3f}s {c_num:>7.3f}s {delta:>+8.3f}s {pct}")

    n_loads = min(len(base.demo_loads), len(cand.demo_loads))
    for i in range(n_loads):
        b_dl, c_dl = base.demo_loads[i], cand.demo_loads[i]
        tag = "cold" if i == 0 else f"load #{i + 1}"
        lines.append(f"\nDemo load #{i + 1} ({tag}):")
        lines.append(f"  {'phase':<46} {'base':>8} {'cand':>8} {'delta':>9} {'pct':>8}")
        for key, label in DEMO_PHASE_LABELS:
            b_val = getattr(b_dl, key)
            c_val = getattr(c_dl, key)
            if b_val is None and c_val is None:
                continue
            b_num = b_val or 0.0
            c_num = c_val or 0.0
            delta = c_num - b_num
            pct = f"{(delta / b_num) * 100.0:+7.1f}%" if b_num > 0.0005 else "     n/a"
            lines.append(f"  {label:<46} {b_num:>7.3f}s {c_num:>7.3f}s {delta:>+8.3f}s {pct}")
        lines.append(
            f"  diagnostics: VMT misses {b_dl.vmt_misses} -> {c_dl.vmt_misses} "
            f"(doubled {b_dl.doubled_vmt_misses} -> {c_dl.doubled_vmt_misses})"
        )
        all_dl_cli = list(dict.fromkeys([*b_dl.client_phases, *c_dl.client_phases]))
        if all_dl_cli:
            lines.append("  Instrumented client.so level-init phases:")
            for phase in all_dl_cli:
                b_num = b_dl.client_phases.get(phase, 0.0)
                c_num = c_dl.client_phases.get(phase, 0.0)
                delta = c_num - b_num
                pct = f"{(delta / b_num) * 100.0:+7.1f}%" if b_num > 0.0005 else "     n/a"
                lines.append(f"    {phase:<44} {b_num:>7.3f}s {c_num:>7.3f}s {delta:>+8.3f}s {pct}")

    return "\n".join(lines)


def load_path(path: Path) -> TimelogReport:
    """Load a ``TimelogReport`` from a ``timestamped.log``, ``timelog.json``, or run directory."""
    target = Path(path).expanduser().resolve()
    if not target.exists():
        raise ConfigError(f"Path not found: {path}")
    if target.is_dir():
        json_candidates = sorted(target.glob("**/timelog.json"))
        if json_candidates:
            return TimelogReport.from_json(json.loads(json_candidates[0].read_text(encoding="utf-8")))
        raw_candidates = sorted(target.glob("**/timestamped.log"))
        if raw_candidates:
            return parse_timelog(raw_candidates[0].read_text(encoding="utf-8", errors="replace"))
        raise ConfigError(f"No timelog.json or timestamped.log found under {target}")
    if target.suffix.lower() == ".json":
        data = json.loads(target.read_text(encoding="utf-8"))
        if isinstance(data, dict) and "startup" in data:
            return TimelogReport.from_json(data)
        if isinstance(data, dict) and isinstance(data.get("result"), dict) and data["result"].get("timelog"):
            return TimelogReport.from_json(data["result"]["timelog"])
        raise ConfigError(f"JSON file does not contain a timelog report: {target}")
    rep = parse_timelog(target.read_text(encoding="utf-8", errors="replace"))
    if rep.line_count == 0:
        raise ConfigError(f"No COM_TimestampedLog lines found in {target}")
    return rep
