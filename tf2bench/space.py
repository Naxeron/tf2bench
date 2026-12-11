"""The search space: which modules may change, and each one's ladder of levels.

Built by crossing the curated grouping in ``data/modules.toml`` with the modules and levels
the installed mastercomfig actually defines, so a newer or older release degrades gracefully:
missing modules and levels are dropped with a note, unknown modules are left pinned.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from importlib import resources

from .errors import ConfigError
from .mastercomfig import Mastercomfig

GROUP_NAMES = ("visual", "visibility", "hud", "sound")


def load_metadata() -> dict:
    return tomllib.loads(resources.files("tf2bench").joinpath("data/modules.toml").read_text(encoding="utf-8"))


@dataclass(frozen=True)
class Module:
    name: str
    group: str
    ladder: tuple[str, ...]          # fastest / lowest quality first
    gpu_hint: bool = False

    @property
    def lowest(self) -> str:
        return self.ladder[0]

    @property
    def top(self) -> str:
        return self.ladder[-1]


@dataclass(frozen=True)
class SearchSpace:
    modules: tuple[Module, ...]                  # priority order, most valuable first
    forced: dict[str, str]
    pins: dict[str, str] = field(default_factory=dict)   # explicit user pins for this run
    notes: tuple[str, ...] = ()                  # differences between metadata and the installed VPK

    def __getitem__(self, name: str) -> Module:
        for module in self.modules:
            if module.name == name:
                return module
        raise KeyError(name)

    def floor(self) -> dict[str, str]:
        return {m.name: m.lowest for m in self.modules}

    def ceiling(self) -> dict[str, str]:
        return {m.name: m.top for m in self.modules}

    def overrides(self, selection: dict[str, str]) -> dict[str, str]:
        """Everything tf2bench writes after the user's modules.cfg for one launch."""
        unknown = set(selection) - {m.name for m in self.modules}
        if unknown:
            raise ConfigError(f"Not in the search space: {', '.join(sorted(unknown))}")
        return {**self.pins, **selection, **self.forced}


def build(comfig: Mastercomfig, groups: list[str] | None = None, only: list[str] | None = None,
          pins: dict[str, str] | None = None, metadata: dict | None = None,
          effective: dict[str, str] | None = None) -> SearchSpace:
    """Assemble the search space for the installed mastercomfig.

    ``groups`` selects whole groups (default all), ``only`` narrows to named modules,
    ``pins`` fixes modules at a level, removing them from the search, and ``effective``
    (the user's active module levels) drops levels mastercomfig overrides under those settings.
    """
    meta = metadata or load_metadata()
    pins = dict(pins or {})
    comfig.validate(pins)
    active = {**(effective or {}), **pins}
    chosen_groups = list(groups) if groups else list(meta["groups"])
    for group in chosen_groups:
        if group not in meta["groups"]:
            raise ConfigError(f"Unknown module group {group!r}; choose from {', '.join(meta['groups'])}")
    searchable = {name: group for group in meta["groups"] for name in meta["groups"][group]}
    if only:
        unknown = [name for name in only if name not in searchable]
        if unknown:
            raise ConfigError(f"Not searchable modules: {', '.join(unknown)}. See `tf2bench modules`.")
    blocked_by: dict[tuple[str, str], tuple[str, str]] = {}
    for blocker_mod, blocker_lv, target_mod, blocked_lv in comfig.constraints:
        if active.get(blocker_mod) == blocker_lv:
            blocked_by[(target_mod, blocked_lv)] = (blocker_mod, blocker_lv)
    notes, modules = [], []
    gpu_hints = set(meta.get("hints", {}).get("gpu", []))
    for group in meta["groups"]:
        if group not in chosen_groups:
            continue
        for name in meta["groups"][group]:
            if (only and name not in only) or name in pins:
                continue
            if name not in comfig.modules:
                notes.append(f"{name}: not defined by mastercomfig {comfig.version}, skipped")
                continue
            wanted = meta.get("ladders", {}).get(name) or list(comfig.modules[name])
            ladder = tuple(level for level in wanted if level in comfig.modules[name])
            missing = [level for level in wanted if level not in comfig.modules[name]]
            if missing:
                notes.append(f"{name}: level(s) {', '.join(missing)} not in mastercomfig {comfig.version}, dropped")
            usable = []
            for level in ladder:
                blocker = blocked_by.get((name, level))
                if blocker is not None:
                    notes.append(
                        f"{name}: level {level} dropped (mastercomfig overrides it when {blocker[0]}={blocker[1]})"
                    )
                else:
                    usable.append(level)
            ladder = tuple(usable)
            if len(ladder) < 2:
                notes.append(f"{name}: fewer than two usable levels, skipped")
                continue
            modules.append(Module(name, group, ladder, name in gpu_hints))
    known = set(searchable) | set(meta.get("pinned", {}).get("modules", []))
    for name in comfig.modules:
        if name not in known:
            notes.append(f"{name}: unknown to tf2bench (new in mastercomfig {comfig.version}?), left at your value")
    forced = {k: v for k, v in meta.get("forced", {}).items() if k in comfig.modules and v in comfig.modules[k]}
    return SearchSpace(tuple(modules), forced, pins, tuple(notes))
