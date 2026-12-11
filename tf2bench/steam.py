"""Locating Steam, Team Fortress 2 and the container runtime, and reading launch options.

Linux is the tested platform. The Windows branches are written from documentation and are
untested; ``doctor`` reports them as experimental.
"""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

from . import vdf
from .errors import ConfigError

TF2_APPID = 440
SNIPER_APPID = 1628350          # "Steam Linux Runtime 3.0 (sniper)", required by the Linux client
FLATPAK_STEAM_ID = "com.valvesoftware.Steam"
_STEAMID64_BASE = 76561197960265728
IS_WINDOWS = sys.platform.startswith("win")


@dataclass(frozen=True)
class LaunchOptions:
    """A game's Steam launch options split the way Steam interprets them."""

    raw: str = ""
    args: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict)
    wrapper: tuple[str, ...] = ()      # e.g. ("gamemoderun",); tf2bench reports but does not run these


def _flatpak_home(steam_root: Path) -> Path | None:
    if IS_WINDOWS:
        return None
    prefix = (Path.home() / ".var" / "app" / FLATPAK_STEAM_ID).resolve()
    try:
        steam_root.resolve().relative_to(prefix)
    except ValueError:
        return None
    return prefix


@dataclass(frozen=True)
class Installation:
    steam_root: Path
    game_root: Path                    # .../steamapps/common/Team Fortress 2
    build_id: str
    sniper_dir: Path | None            # None on Windows

    @property
    def tf_dir(self) -> Path:
        return self.game_root / "tf"

    @property
    def executable(self) -> Path:
        return self.game_root / ("tf_win64.exe" if IS_WINDOWS else "tf_linux64")

    @property
    def flatpak_home(self) -> Path | None:
        """Sandbox home directory if this is a Flatpak Steam install, else None."""
        return _flatpak_home(self.steam_root)

    @property
    def is_flatpak(self) -> bool:
        return self.flatpak_home is not None

    @property
    def launch_client(self) -> Path | None:
        """Path to pressure-vessel's steam-runtime-launch-client inside sniper, if present."""
        if self.sniper_dir is None:
            return None
        client = self.sniper_dir / "pressure-vessel" / "bin" / "steam-runtime-launch-client"
        return client if client.is_file() else None

    def sandbox_path(self, path: Path) -> Path:
        """Path as seen inside the Steam sandbox (unchanged for native Steam or paths outside it)."""
        fp_home = self.flatpak_home
        if fp_home is None:
            return path
        resolved = path.resolve()
        try:
            rel = resolved.relative_to(fp_home)
        except ValueError:
            return resolved
        return Path.home() / rel


def find_steam_root() -> Path:
    override = os.environ.get("TF2BENCH_STEAM_ROOT")
    if override:
        candidates = [Path(override)]
    elif IS_WINDOWS:
        candidates = _windows_steam_candidates()
    else:
        home = Path.home()
        candidates = [home / ".steam" / "root", home / ".steam" / "steam", home / ".local" / "share" / "Steam",
                      home / ".var" / "app" / "com.valvesoftware.Steam" / ".local" / "share" / "Steam"]
    found: list[Path] = []
    for candidate in candidates:
        if (candidate / "steamapps").is_dir():
            resolved = candidate.resolve()
            if resolved not in found:
                found.append(resolved)
    if not found:
        raise ConfigError("Steam was not found. Set TF2BENCH_STEAM_ROOT to the folder that contains steamapps/.")
    for candidate in found:
        if find_app(candidate, TF2_APPID) is not None:
            return candidate
    return found[0]


def _windows_steam_candidates() -> list[Path]:
    found = []
    try:
        import winreg  # type: ignore[import-not-found]
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as key:
            found.append(Path(winreg.QueryValueEx(key, "SteamPath")[0]))
    except (ImportError, OSError):
        pass
    for variable in ("ProgramFiles(x86)", "ProgramFiles"):
        if os.environ.get(variable):
            found.append(Path(os.environ[variable]) / "Steam")
    return found


def library_folders(steam_root: Path) -> list[Path]:
    """Every Steam library, the root one first."""
    folders = [steam_root]
    fp_home = _flatpak_home(steam_root)
    host_home = Path.home().resolve()
    index = steam_root / "steamapps" / "libraryfolders.vdf"
    if index.is_file():
        data = vdf.loads(index.read_text(encoding="utf-8", errors="replace"))
        for entry in (vdf.get(data, "libraryfolders", default={}) or {}).values():
            raw_path = entry.get("path") if isinstance(entry, dict) else None
            if not raw_path:
                continue
            path = Path(raw_path)
            if fp_home is not None and not path.is_dir():
                try:
                    mapped = fp_home / path.resolve().relative_to(host_home)
                except ValueError:
                    mapped = None
                if mapped is not None and mapped.is_dir():
                    path = mapped
            if path.resolve() not in [f.resolve() for f in folders]:
                folders.append(path)
    return folders


def find_app(steam_root: Path, appid: int) -> tuple[Path, str] | None:
    """Return (install directory, build id) for an installed app, or None."""
    for library in library_folders(steam_root):
        manifest = library / "steamapps" / f"appmanifest_{appid}.acf"
        if manifest.is_file():
            state = vdf.get(vdf.loads(manifest.read_text(encoding="utf-8", errors="replace")), "AppState", default={})
            install = library / "steamapps" / "common" / str(state.get("installdir", ""))
            if state.get("installdir") and install.is_dir():
                return install, str(state.get("buildid", "unknown"))
    return None


def discover() -> Installation:
    steam_root = find_steam_root()
    game = find_app(steam_root, TF2_APPID)
    if game is None:
        raise ConfigError("Team Fortress 2 is not installed in any Steam library.")
    sniper = None
    if not IS_WINDOWS:
        runtime = find_app(steam_root, SNIPER_APPID)
        if runtime is not None and (runtime[0] / "run").is_file():
            sniper = runtime[0]
    return Installation(steam_root, game[0], game[1], sniper)


def parse_launch_options(raw: str) -> LaunchOptions:
    raw = raw.strip()
    if not raw:
        return LaunchOptions()
    try:
        tokens = shlex.split(raw, posix=not IS_WINDOWS)
    except ValueError:
        tokens = raw.split()
    if "%command%" not in tokens:
        return LaunchOptions(raw, tuple(tokens))
    split = tokens.index("%command%")
    prefix, args = tokens[:split], tokens[split + 1:]
    env: dict[str, str] = {}
    while prefix and "=" in prefix[0] and not prefix[0].startswith(("-", "/", "=")):
        key, value = prefix.pop(0).split("=", 1)
        env[key] = value
    return LaunchOptions(raw, tuple(args), env, tuple(prefix))


def active_account_id(steam_root: Path) -> str | None:
    """Account whose per-user settings Steam is using: the most recently logged-in one."""
    users_file = steam_root / "config" / "loginusers.vdf"
    if not users_file.is_file():
        return None
    users = vdf.get(vdf.loads(users_file.read_text(encoding="utf-8", errors="replace")), "users", default={}) or {}
    best, best_key = None, (-1, -1)
    for steamid, info in users.items():
        if not isinstance(info, dict) or not steamid.isdigit():
            continue
        key = (int(info.get("MostRecent", info.get("mostrecent", "0")) or 0), int(info.get("Timestamp", "0") or 0))
        if key > best_key:
            best, best_key = steamid, key
    return str(int(best) - _STEAMID64_BASE) if best else None


def user_launch_options(steam_root: Path, appid: int = TF2_APPID) -> LaunchOptions:
    """Launch options the user set for the game in Steam; empty if they cannot be determined."""
    account = active_account_id(steam_root)
    if account is None:
        return LaunchOptions()
    config = steam_root / "userdata" / account / "config" / "localconfig.vdf"
    if not config.is_file():
        return LaunchOptions()
    try:
        data = vdf.loads(config.read_text(encoding="utf-8", errors="replace"))
    except ValueError:
        return LaunchOptions()
    raw = vdf.get(data, "UserLocalConfigStore", "Software", "Valve", "Steam", "apps", str(appid), "LaunchOptions",
                  default="")
    return parse_launch_options(raw if isinstance(raw, str) else "")


def flatpak_runtime_branch(app_id: str = FLATPAK_STEAM_ID) -> tuple[str, str] | None:
    """Return (arch, branch) of the Freedesktop runtime used by Flatpak Steam, if readable."""
    if IS_WINDOWS:
        return None
    for base in (Path("/var/lib/flatpak"), Path.home() / ".local" / "share" / "flatpak"):
        metadata = base / "app" / app_id / "current" / "active" / "metadata"
        if not metadata.is_file():
            continue
        try:
            for line in metadata.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.startswith("runtime="):
                    parts = line.split("=", 1)[1].strip().split("/")
                    if len(parts) == 3:
                        return parts[1], parts[2]
        except OSError:
            continue
    return None


def flatpak_launcher_bus(inst: Installation) -> str | None:
    """D-Bus name of the running Flatpak Steam's LaunchAlongsideSteam service, if reachable."""
    if not inst.is_flatpak or inst.launch_client is None:
        return None
    try:
        proc = subprocess.run([str(inst.launch_client), "--list"], capture_output=True, text=True, timeout=5.0)
    except (OSError, subprocess.SubprocessError):
        return None
    prefix = "--bus-name=com.steampowered.PressureVessel.LaunchAlongsideSteam."
    for line in proc.stdout.splitlines():
        line = line.strip()
        if line.startswith(prefix):
            return line.split("=", 1)[1]
    return None


def steam_running(steam_root: Path) -> bool:
    if IS_WINDOWS:
        try:
            import winreg  # type: ignore[import-not-found]
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam\ActiveProcess") as key:
                return int(winreg.QueryValueEx(key, "pid")[0]) != 0
        except (ImportError, OSError, ValueError):
            return False
    if _flatpak_home(steam_root) is None:
        for pid_file in (Path.home() / ".steam" / "steam.pid", steam_root / "steam.pid"):
            try:
                pid = int(pid_file.read_text().strip())
            except (OSError, ValueError):
                continue
            try:
                if "steam" in Path(f"/proc/{pid}/comm").read_text().lower():
                    return True
            except OSError:
                continue
    # Match a live host steam process under this installation (handles Flatpak container PIDs too).
    target = str(steam_root.resolve()) + os.sep
    for entry in Path("/proc").iterdir():
        if not entry.name.isdecimal():
            continue
        try:
            exe = os.readlink(entry / "exe").removesuffix(" (deleted)")
        except OSError:
            continue
        if exe.startswith(target) and Path(exe).name == "steam":
            return True
    return False


def game_pids(game_root: Path) -> list[int]:
    """Processes running the game's own executable from this installation (Linux only)."""
    if IS_WINDOWS:
        return []
    target = str(game_root.resolve())
    pids = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdecimal():
            continue
        try:
            exe = os.readlink(entry / "exe").removesuffix(" (deleted)")
        except OSError:
            continue
        if exe.startswith(target + os.sep) and Path(exe).name.startswith("tf_"):
            pids.append(int(entry.name))
    return sorted(pids)
