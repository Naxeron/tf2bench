"""Starting the game as a child process, and stopping everything it spawned.

On Linux the client only runs inside the Steam Linux Runtime ("sniper") container, so the game
is started through that runtime's ``run`` script while the Steam client is running. Launching
it ourselves, rather than asking Steam to, makes the game a real child: it inherits CPU
affinity and environment, and tf2bench can watch it and take it down.

The game stays in tf2bench's own process group on purpose. A supervisor that signals that
group (a benchmark harness or a terminal's Ctrl-C) then reaches the game as well.
"""

from __future__ import annotations

import os
import re
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Sequence

from . import steam
from .errors import ConfigError

OVERLAY_MARK = "tf2bench-overlay"       # appears in the game's command line; identifies our launches
UNSET_ENV = ("MANGOHUD_CONFIG", "DISABLE_MANGOHUD")
SOURCE_CMDLINE_MAX = 512                 # Source's CCommandLine::CreateCmdLine hard ceiling (bytes)
_PRELOADER_CFGS = frozenset({"w/config", "w/config.cfg"})
_MAP_CMD_RE = re.compile(r"(?im)^\s*(?:map|map_background)\s+\S")


def _cfg_loads_map(tf_dir: Path | None, cfg_arg: str) -> bool:
    """True when ``cfg_arg`` is a known casual-pre-loader cfg or a local cfg that starts a map."""
    norm = cfg_arg.strip().replace("\\", "/").lstrip("/").lower()
    if norm in _PRELOADER_CFGS:
        return True
    if tf_dir is None:
        return False
    rel = norm if norm.endswith(".cfg") else f"{norm}.cfg"
    cfg_path = tf_dir / "cfg" / rel
    if not cfg_path.is_file():
        return False
    try:
        text = re.sub(r"//[^\n]*", "", cfg_path.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return False
    return bool(_MAP_CMD_RE.search(text))


def strip_conflicting_user_args(user_args: Sequence[str], tf_dir: Path | None = None) -> tuple[list[str], list[str]]:
    """Remove startup map-preload args (e.g. casual-pre-loader's ``+exec w/config.cfg``) that race ``playdemo``."""
    cleaned: list[str] = []
    stripped: list[str] = []
    i = 0
    n = len(user_args)
    while i < n:
        tok = user_args[i]
        low = tok.lower()
        if low in ("+map", "+map_background") and i + 1 < n:
            stripped.append(f"{tok} {user_args[i + 1]}")
            i += 2
            continue
        if low == "+exec" and i + 1 < n and _cfg_loads_map(tf_dir, user_args[i + 1]):
            stripped.append(f"{tok} {user_args[i + 1]}")
            i += 2
            continue
        cleaned.append(tok)
        i += 1
    return cleaned, stripped


@dataclass(frozen=True)
class LaunchPlan:
    argv: list[str]
    env: dict[str, str] = field(default_factory=dict)      # added to the inherited environment
    unset: tuple[str, ...] = ()
    cwd: Path | None = None
    marker: str = ""                                       # unique overlay path for finding subsandbox PIDs


class CleanupShield:
    """Keep a second Ctrl-C or SIGTERM from cutting cleanup short.

    A supervisor typically sends SIGINT, then SIGTERM a moment later. Once tf2bench is already
    stopping the game and restoring files, further signals are ignored until that is done.
    """

    def __init__(self) -> None:
        self._previous: dict[int, object] = {}

    def __enter__(self) -> "CleanupShield":
        return self

    def engage(self) -> None:
        if not self._previous and threading.current_thread() is threading.main_thread():
            for signum in (signal.SIGINT, signal.SIGTERM):
                self._previous[signum] = signal.signal(signum, signal.SIG_IGN)

    def __exit__(self, *_exc) -> None:
        for signum, handler in self._previous.items():
            signal.signal(signum, handler)
        self._previous = {}


def _parse_cpu_list(spec: str) -> set[int]:
    cpus: set[int] = set()
    for part in spec.strip().split(","):
        if not part:
            continue
        if "-" in part:
            start, end = part.split("-", 1)
            cpus.update(range(int(start), int(end) + 1))
        else:
            cpus.add(int(part))
    return cpus


def _format_cpu_list(cpus: set[int]) -> str:
    ordered = sorted(cpus)
    ranges: list[str] = []
    start = prev = ordered[0]
    for cpu in ordered[1:]:
        if cpu == prev + 1:
            prev = cpu
        else:
            ranges.append(f"{start}-{prev}" if start != prev else str(start))
            start = prev = cpu
    ranges.append(f"{start}-{prev}" if start != prev else str(start))
    return ",".join(ranges)


def _restricted_cpus() -> str | None:
    """Compact CPU list if this process has restricted affinity, else None."""
    if not hasattr(os, "sched_getaffinity"):
        return None
    try:
        allowed = set(os.sched_getaffinity(0))
    except OSError:
        return None
    if not allowed:
        return None
    try:
        online = _parse_cpu_list(Path("/sys/devices/system/cpu/online").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        online = set(range(os.cpu_count() or 0))
    if not online or allowed >= online:
        return None
    return _format_cpu_list(allowed)


def plan_launch(inst: steam.Installation, *, overlay: Path, session_dir: Path, user_args: Sequence[str],
                console_log: str, exec_cfg: str, extra_args: Sequence[str] = (),
                extra_env: dict[str, str] | None = None, bus_name: str | None = None,
                extra_search_paths: Sequence[Path] = (), game_dir: Path | None = None) -> LaunchPlan:
    """Build the command that starts one benchmark launch."""
    overlay_in = inst.sandbox_path(overlay)
    all_search = [overlay_in, *(inst.sandbox_path(p) for p in extra_search_paths)]
    if any("," in str(p) for p in all_search):
        raise ConfigError("Search path cannot contain commas (-insert_search_path uses ',' as delimiter)")
    search_arg = ",".join(str(p) for p in all_search)
    game_dir_in = inst.sandbox_path(game_dir) if game_dir is not None else None
    game_selector = ["-game", str(game_dir_in)] if game_dir_in is not None else []
    game_args = [*game_selector, "-steam", *user_args, "-insecure", "-insert_search_path", search_arg,
                 "+con_logfile", console_log, "+exec", exec_cfg, *extra_args]
    # Source's tier0/commandline.cpp rejects full command lines >= 512 bytes with exit code 255.
    exe_in = inst.sandbox_path(inst.executable)
    approx_parts = [str(exe_in), *([] if game_selector else ["-game", "tf"]), *game_args]
    approx_cmdline = " ".join(approx_parts)
    if len(approx_cmdline.encode("utf-8")) >= SOURCE_CMDLINE_MAX:
        raise ConfigError(
            f"TF2 command line is {len(approx_cmdline.encode('utf-8'))} bytes "
            f"(Source's hard limit is {SOURCE_CMDLINE_MAX - 1}); shorten --out/--mod paths or --extra-args."
        )
    env = {"SteamAppId": str(steam.TF2_APPID), "SteamGameId": str(steam.TF2_APPID), **(extra_env or {})}
    if steam.IS_WINDOWS:
        win_args = [*game_args] if game_selector else ["-game", "tf", *game_args]
        return LaunchPlan([str(inst.executable), *win_args], env, cwd=inst.game_root,
                          marker=str(overlay_in))
    if inst.sniper_dir is None:
        raise ConfigError("The Steam Linux Runtime 3.0 (sniper) is not installed; Steam installs it with TF2.")
    script = inst.game_root / "tf.sh"
    if not script.is_file():
        raise ConfigError(f"{script} is missing; is this a current Team Fortress 2 install?")
    extra_fs = [f"--filesystem={game_dir_in}"] if game_dir_in is not None else []
    if inst.is_flatpak:
        client = inst.launch_client
        if client is None:
            raise ConfigError(f"steam-runtime-launch-client is missing under {inst.sniper_dir}.")
        bus = bus_name if bus_name is not None else steam.flatpak_launcher_bus(inst)
        if not bus:
            raise ConfigError(
                "Flatpak Steam's Steam Runtime launcher service (LaunchAlongsideSteam) is not reachable; "
                "make sure Steam is running and logged in, or restart Steam."
            )
        session_in = inst.sandbox_path(session_dir)
        sniper_run = inst.sandbox_path(inst.sniper_dir / "run")
        script_in = inst.sandbox_path(script)
        game_cwd = inst.sandbox_path(inst.game_root)
        # Flatpak's portal spawns sniper's subsandbox with unrestricted CPU affinity; re-apply ours inside it.
        cpus = _restricted_cpus()
        inner_cmd = (["taskset", "-c", cpus] if cpus else []) + [str(script_in), *game_args]
        pass_vars = sorted({*env.keys(), *UNSET_ENV})
        argv = [
            str(client),
            f"--bus-name={bus}",
            f"--directory={game_cwd}",
            *[f"--pass-env={key}" for key in pass_vars],
            "--",
            str(sniper_run),
            f"--filesystem={session_in}",
            *extra_fs,
            "--",
            *inner_cmd,
        ]
        return LaunchPlan(argv, env, unset=UNSET_ENV, cwd=inst.game_root, marker=str(overlay_in))
    argv = [str(inst.sniper_dir / "run"), f"--filesystem={session_dir}", *extra_fs, "--", str(script), *game_args]
    # tf.sh picks the 64-bit binary by looking for tf/bin/linux64 relative to the working directory.
    return LaunchPlan(argv, env, unset=UNSET_ENV, cwd=inst.game_root, marker=str(overlay_in))


def _process_table() -> dict[int, tuple[int, str]]:
    """pid -> (parent pid, state) for every process visible in /proc."""
    table = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdecimal():
            continue
        try:
            fields = (entry / "stat").read_text().rsplit(")", 1)[1].split()
            table[int(entry.name)] = (int(fields[1]), fields[0])
        except (OSError, ValueError, IndexError):
            continue
    return table


def descendants(root: int) -> list[int]:
    """Every live process below ``root`` in the process tree (Linux)."""
    table = _process_table()
    found, frontier = [], [root]
    while frontier:
        parent = frontier.pop()
        for pid, (ppid, state) in table.items():
            if ppid == parent and state not in ("Z", "X", "x"):
                found.append(pid)
                frontier.append(pid)
    return found


def _alive(pid: int) -> bool:
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        return False
    return state not in ("Z", "X", "x")


def _signal_all(pids: Sequence[int], signum: int) -> None:
    for pid in pids:
        try:
            os.kill(pid, signum)
        except (ProcessLookupError, PermissionError):
            pass


def _launch_pids(marker: str) -> list[int]:
    """Live processes belonging to a tf2bench launch identified by ``marker`` in its argv (Linux)."""
    if steam.IS_WINDOWS or not marker:
        return []
    self_pid = os.getpid()
    roots: list[int] = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdecimal():
            continue
        pid = int(entry.name)
        if pid == self_pid or not _alive(pid):
            continue
        try:
            args = (entry / "cmdline").read_bytes().decode("utf-8", "replace").split("\0")
        except OSError:
            continue
        if "-insert_search_path" in args and any(marker in arg for arg in args):
            roots.append(pid)
    if not roots:
        return []
    found = set(roots)
    for pid in roots:
        found.update(descendants(pid))
    found.discard(self_pid)
    return sorted(p for p in found if _alive(p))


class GameProcess:
    """One running game launch."""

    def __init__(self, plan: LaunchPlan, inst: steam.Installation, stdout_path: Path, stderr_path: Path):
        self.inst = inst
        self._marker = plan.marker
        env = {**os.environ, **plan.env}
        for name in plan.unset:
            env.pop(name, None)
        self._stdout = open(stdout_path, "wb")
        self._stderr = open(stderr_path, "wb")
        self.started = time.monotonic()
        try:
            self.process = subprocess.Popen(plan.argv, stdin=subprocess.DEVNULL, stdout=self._stdout,
                                            stderr=self._stderr, env=env, cwd=plan.cwd)
        except OSError as exc:
            self._close_logs()
            raise ConfigError(f"Could not start the game: {exc.strerror or exc}") from exc

    def _close_logs(self) -> None:
        self._stdout.close()
        self._stderr.close()

    def poll(self) -> int | None:
        return self.process.poll()

    def stop(self, grace: float = 8.0) -> float:
        """Stop the game and every process below it; returns how long that took."""
        began = time.monotonic()
        try:
            if steam.IS_WINDOWS:
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(self.process.pid)], capture_output=True)
                self.process.wait(timeout=grace)
                return time.monotonic() - began
            # Collect the tree first: once the top process dies its children are re-parented.
            # Under Flatpak, sniper's subsandbox is parented to flatpak-portal, so also track by marker.
            tree = [self.process.pid, *descendants(self.process.pid)]
            for signum, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, 3.0)):
                signaled: set[int] = set()
                deadline = time.monotonic() + wait
                while True:
                    self.process.poll()
                    tree = [p for p in {*tree, *descendants(self.process.pid)} if _alive(p)]
                    marked = _launch_pids(self._marker)
                    games = steam.game_pids(self.inst.game_root)
                    # Signal the subsandbox/game before the outer flatpak wrapper so portal teardown runs cleanly.
                    ordered = list(dict.fromkeys([*games, *marked, *tree]))
                    alive = [p for p in ordered if _alive(p)]
                    if not alive and self.process.poll() is not None:
                        break
                    fresh = [p for p in alive if p not in signaled]
                    if fresh:
                        _signal_all(fresh, signum)
                        signaled.update(fresh)
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(0.05)
                else:
                    continue
                if not alive and self.process.poll() is not None:
                    break
            try:
                self.process.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                pass
            return time.monotonic() - began
        finally:
            self._close_logs()


def stale_benchmark_games(inst: steam.Installation) -> list[int]:
    """Game or subsandbox processes left behind by an earlier tf2bench launch that was killed outright."""
    stale = set(_launch_pids(OVERLAY_MARK))
    for pid in steam.game_pids(inst.game_root):
        try:
            command = Path(f"/proc/{pid}/cmdline").read_bytes().decode("utf-8", "replace")
        except OSError:
            continue
        if OVERLAY_MARK in command:
            stale.add(pid)
    return sorted(stale)


def kill_stale(inst: steam.Installation, grace: float = 8.0) -> int:
    """Terminate leftover benchmark games; returns how many were found."""
    pids = stale_benchmark_games(inst)
    for signum, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, 3.0)):
        alive = [p for p in pids if _alive(p)]
        if not alive:
            break
        _signal_all(alive, signum)
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline and any(_alive(p) for p in alive):
            time.sleep(0.05)
    return len(pids)
