"""Keep the user's game files exactly as they were.

A benchmark launch makes the game rewrite a few files it owns (``config.cfg`` on exit, the
video config whenever mastercomfig calls ``mat_savechanges``). The guard copies them aside,
records a journal, and puts them back afterwards. The journal lives outside the results
directory, so a run that was killed outright is repaired by the next tf2bench invocation.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
from pathlib import Path
from typing import Sequence

from .errors import ConfigError

_JOURNAL = "guard.json"


def state_dir() -> Path:
    override = os.environ.get("TF2BENCH_STATE_DIR")
    if override:
        return Path(override)
    if sys.platform.startswith("win"):
        return Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")) / "tf2bench"
    return Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state")) / "tf2bench"


_GUARDED_RELPATHS: tuple[Path, ...] = (
    Path("cfg") / "config.cfg",
    Path("videoconfig_linux.cfg"),
    Path("cfg") / "video.txt",
    Path("videoconfig.cfg"),
)


def guarded_files(tf_dir: Path) -> list[Path]:
    """Files a launch may rewrite. Listed even when absent, so files the game creates are removed again."""
    return [tf_dir / rel for rel in _GUARDED_RELPATHS]


def sync_game_dir_configs(tf_dir: Path, game_dir: Path | None) -> list[Path]:
    """Mirror live ``tf_dir`` user/video configs into an alternate ``-game`` directory.

    Call inside a ``Guard`` that already tracks ``guarded_files(game_dir)`` so copied or
    removed files are cleanly restored when the launch exits or crashes. Without this, Source
    reads/writes a fresh default ``config.cfg`` under ``game_dir``'s ``default_write_path``,
    silently dropping ``cl_hud_minmode``, ``viewmodel_fov_demo``, ``hud_fastswitch``,
    ``hud_freezecamhide``, ``tf_use_match_hud``, and video settings.
    """
    if game_dir is None or game_dir.resolve() == tf_dir.resolve():
        return []
    synced: list[Path] = []
    for rel in _GUARDED_RELPATHS:
        src = tf_dir / rel
        dst = game_dir / rel
        if src.is_file():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            synced.append(dst)
        elif dst.is_file():
            dst.unlink(missing_ok=True)
    return synced


def _digest(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except FileNotFoundError:
        return None


def _process_token(pid: int) -> str | None:
    """Identify a live process beyond its PID (start time), or None when it is gone."""
    if sys.platform.startswith("linux"):
        try:
            return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
        except (OSError, IndexError):
            return None
    try:
        os.kill(pid, 0)
    except OSError:
        return None
    return "alive"


def _atomic_copy(source: Path, target: Path) -> None:
    temporary = target.with_name(target.name + ".tf2bench-restore")
    shutil.copy2(source, temporary)
    os.replace(temporary, target)


class Guard:
    """Context manager that snapshots files on entry and restores them on exit."""

    def __init__(self, files: list[Path], directory: Path | None = None, temp_dirs: Sequence[Path] = ()):
        self.files = [Path(f) for f in files]
        self.temp_dirs = [Path(d) for d in temp_dirs]
        self.directory = Path(directory) if directory else state_dir()
        self.journal_path = self.directory / _JOURNAL
        self.active = False

    def __enter__(self) -> "Guard":
        self.directory.mkdir(parents=True, exist_ok=True)
        if self.journal_path.exists():
            owner = recover(self.directory)
            if owner == "busy":
                raise ConfigError("Another tf2bench run is active on this machine (it owns the file guard).")
        backups = self.directory / "backup"
        if backups.exists():
            shutil.rmtree(backups)
        backups.mkdir()
        entries = []
        for index, path in enumerate(self.files):
            digest = _digest(path)
            backup = backups / f"{index}-{path.name}"
            if digest is not None:
                shutil.copy2(path, backup)
            entries.append({"path": str(path), "backup": str(backup), "sha256": digest})
        journal = {
            "pid": os.getpid(),
            "token": _process_token(os.getpid()),
            "files": entries,
            "temp_dirs": [str(path) for path in self.temp_dirs],
        }
        temporary = self.journal_path.with_suffix(".tmp")
        with temporary.open("w", encoding="utf-8") as handle:
            json.dump(journal, handle, indent=1)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, self.journal_path)
        self.active = True
        return self

    def __exit__(self, *_exc) -> None:
        self.restore()

    def restore(self) -> list[str]:
        if not self.active:
            return []
        self.active = False
        return _restore(self.directory)


def _restore(directory: Path) -> list[str]:
    journal_path = directory / _JOURNAL
    try:
        journal = json.loads(journal_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    restored = []
    for entry in journal.get("files", []):
        path, backup, digest = Path(entry["path"]), Path(entry["backup"]), entry["sha256"]
        if _digest(path) == digest:
            continue
        if digest is None:
            path.unlink(missing_ok=True)          # the game created it; it did not exist before
        elif backup.is_file():
            _atomic_copy(backup, path)
        else:
            continue                              # nothing to restore from; leave the file alone
        restored.append(str(path))
    for path_str in journal.get("temp_dirs", []):
        temp_dir = Path(path_str)
        if temp_dir.exists():
            shutil.rmtree(temp_dir, ignore_errors=True)
            restored.append(str(temp_dir))
    journal_path.unlink(missing_ok=True)
    shutil.rmtree(directory / "backup", ignore_errors=True)
    return restored


def recover(directory: Path | None = None) -> str | list[str]:
    """Repair after a run that never restored its files.

    Returns "busy" when the journal belongs to a tf2bench process that is still alive,
    otherwise the list of files that were put back (empty when there was nothing to do).
    """
    directory = Path(directory) if directory else state_dir()
    journal_path = directory / _JOURNAL
    try:
        journal = json.loads(journal_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, ValueError):
        journal_path.unlink(missing_ok=True)
        return []
    pid = int(journal.get("pid", 0))
    if pid and pid != os.getpid() and _process_token(pid) == journal.get("token") and journal.get("token") is not None:
        return "busy"
    return _restore(directory)
