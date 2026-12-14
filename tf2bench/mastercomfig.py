"""Optional mastercomfig discovery, module validation, and per-launch override rendering.

Nothing here is tied to a mastercomfig release: modules, levels and presets are read from the
VPK or custom folder that is actually installed. When mastercomfig is absent, ``discover()``
returns ``None`` and benchmarks run against vanilla TF2 directly.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from .errors import ConfigError
from .vpk import VpkFile

_COMFIG = "cfg/comfig/comfig.cfg"
_SELECTOR = re.compile(r'^alias ([a-z0-9_]+)=([A-Za-z0-9_.\-]+)\s*"', re.MULTILINE)
_DEFAULT = re.compile(r"^alias ([a-z0-9_]+) ([a-z0-9_.\-]+)\s*$", re.MULTILINE)
_LEVEL_ECHO = re.compile(r"alias ([a-z0-9_]+)_level echo ([a-z0-9_]+)=")
_VERSION = re.compile(r"mastercomfig version: ([^\s|\"]+)")
_ASSIGNMENT = re.compile(r"^\s*([a-z0-9_]+)=([A-Za-z0-9_.\-]+)\s*(?://.*)?$")


@dataclass(frozen=True)
class Mastercomfig:
    vpk_path: Path
    version: str
    modules: dict[str, tuple[str, ...]]          # module -> levels in the order mastercomfig defines them
    defaults: dict[str, str]                      # module -> level applied when nothing selects one
    presets: dict[str, dict[str, str]] = field(default_factory=dict)
    echo_aliases: dict[str, str] = field(default_factory=dict)   # echoed name -> module name (e.g. upstream typos)

    def validate(self, selection: dict[str, str]) -> None:
        for module, level in selection.items():
            if module not in self.modules:
                raise ConfigError(f"mastercomfig {self.version} has no module named {module!r}")
            if level not in self.modules[module]:
                raise ConfigError(
                    f"Module {module!r} has no level {level!r}; choose one of {', '.join(self.modules[module])}")


def find_optional(tf_dir: Path) -> Path | None:
    """Locate the VPK or loose custom folder carrying mastercomfig in ``tf/custom``, or None."""
    custom = tf_dir / "custom"
    if not custom.is_dir():
        return None
    candidates = sorted(custom.glob("*.vpk"))
    candidates.sort(key=lambda p: (p.name != "mastercomfig-base.vpk", p.name))
    for path in candidates:
        try:
            if _COMFIG in VpkFile(path):
                return path
        except (ValueError, OSError):
            continue
    for path in sorted(p for p in custom.iterdir() if p.is_dir()):
        if (path / _COMFIG).is_file():
            return path
    return None


def find_vpk(tf_dir: Path) -> Path:
    """Locate mastercomfig in ``tf/custom``; raises ConfigError if not installed."""
    found = find_optional(tf_dir)
    if found is None:
        raise ConfigError(f"No mastercomfig found in {tf_dir / 'custom'}. Install mastercomfig first (https://comfig.app).")
    return found


def discover(tf_dir: Path) -> Mastercomfig | None:
    """Load the installed mastercomfig from ``tf/custom``, or return None if absent."""
    found = find_optional(tf_dir)
    return load(found) if found is not None else None


def parse_assignments(text: str) -> dict[str, str]:
    """Read ``module=level`` lines; later lines win, anything else is ignored."""
    result: dict[str, str] = {}
    for line in text.splitlines():
        match = _ASSIGNMENT.match(line)
        if match:
            result[match.group(1)] = match.group(2)
    return result


def load(vpk_path: Path) -> Mastercomfig:
    if vpk_path.is_dir():
        comfig_file = vpk_path / _COMFIG
        if not comfig_file.is_file():
            raise ConfigError(f"{vpk_path} does not contain {_COMFIG}")
        text = comfig_file.read_text(encoding="utf-8", errors="replace")
        echo_file = vpk_path / "cfg" / "comfig" / "echo.cfg"
        echo_text = echo_file.read_text(encoding="utf-8", errors="replace") if echo_file.is_file() else ""
        preset_files = {
            p.stem: p.read_text(encoding="utf-8", errors="replace")
            for p in sorted((vpk_path / "cfg" / "presets").glob("*.cfg"))
        } if (vpk_path / "cfg" / "presets").is_dir() else {}
    else:
        vpk = VpkFile(vpk_path)
        if _COMFIG not in vpk:
            raise ConfigError(f"{vpk_path} does not contain {_COMFIG}")
        text = vpk.read_text(_COMFIG)
        echo_text = vpk.read_text("cfg/comfig/echo.cfg") if "cfg/comfig/echo.cfg" in vpk else ""
        preset_files = {
            name[len("cfg/presets/"):-len(".cfg")]: vpk.read_text(name)
            for name in vpk.names()
            if name.startswith("cfg/presets/") and name.endswith(".cfg")
        }
    modules: dict[str, list[str]] = {}
    for module, level in _SELECTOR.findall(text):
        levels = modules.setdefault(module, [])
        if level not in levels:
            levels.append(level)
    modules.pop("preset", None)
    defaults = {}
    for module, target in _DEFAULT.findall(text):
        if module in modules and target.startswith(module + "_") and target[len(module) + 1:] in modules[module]:
            defaults[module] = target[len(module) + 1:]
    echo_aliases = {echoed: module for module, echoed in _LEVEL_ECHO.findall(text)
                    if module in modules and echoed != module}
    version = "unknown"
    match = _VERSION.search(echo_text)
    if match:
        version = match.group(1)
    presets = {
        preset_name: {m: lv for m, lv in parse_assignments(preset_text).items() if m in modules}
        for preset_name, preset_text in preset_files.items()
    }
    return Mastercomfig(vpk_path, version, {m: tuple(lv) for m, lv in modules.items()}, defaults, presets,
                        echo_aliases)


@dataclass(frozen=True)
class UserConfig:
    """The user's own selections, read without modifying anything."""

    modules_text: str                 # verbatim cfg/overrides/modules.cfg ('' if absent)
    modules: dict[str, str]
    preset: str | None

    def effective(self, comfig: Mastercomfig) -> dict[str, str]:
        """Level of every module after preset, then modules.cfg, on top of built-in defaults."""
        levels = dict(comfig.defaults)
        if self.preset:
            levels.update(comfig.presets.get(self.preset, {}))
        levels.update({m: lv for m, lv in self.modules.items() if m in comfig.modules})
        return levels


def read_user_config(tf_dir: Path) -> UserConfig:
    modules_path = tf_dir / "cfg" / "overrides" / "modules.cfg"
    text = modules_path.read_text(encoding="utf-8", errors="replace") if modules_path.is_file() else ""
    preset = None
    # The comfig.app writes its hook under tf/custom/*/cfg/app (or packed in a VPK); a hand-written override runs after it.
    custom_dir = tf_dir / "custom"
    if custom_dir.is_dir():
        for vpk_path in sorted(custom_dir.glob("*.vpk")):
            try:
                archive = VpkFile(vpk_path)
                if "cfg/app/setup_hook.cfg" in archive:
                    preset = parse_assignments(archive.read_text("cfg/app/setup_hook.cfg")).get("preset", preset)
            except (ValueError, OSError):
                continue
    hooks = sorted(tf_dir.glob("custom/*/cfg/app/setup_hook.cfg")) + [tf_dir / "cfg" / "app" / "setup_hook.cfg",
                                                                  tf_dir / "cfg" / "overrides" / "setup_hook.cfg"]
    for hook in hooks:
        if hook.is_file():
            preset = parse_assignments(hook.read_text(encoding="utf-8", errors="replace")).get("preset", preset)
    return UserConfig(text, parse_assignments(text), preset)


def render_modules_cfg(user_text: str, overrides: dict[str, str]) -> str:
    """The user's modules.cfg verbatim, followed by tf2bench's selections, which therefore win."""
    lines = [user_text.rstrip("\n")] if user_text.strip() else []
    lines.append("// --- tf2bench overrides for this launch ---")
    lines += [f"{module}={level}" for module, level in overrides.items()]
    return "\n".join(lines) + "\n"


def parse_level_echo(lines: list[str], comfig: Mastercomfig) -> dict[str, str]:
    """Pick ``module=level`` lines out of the console output of mastercomfig's ``module_levels``."""
    levels: dict[str, str] = {}
    for line in lines:
        match = _ASSIGNMENT.match(line)
        if not match:
            continue
        name = comfig.echo_aliases.get(match.group(1), match.group(1))
        if name in comfig.modules or name == "preset":
            levels[name] = match.group(2)
    return levels
