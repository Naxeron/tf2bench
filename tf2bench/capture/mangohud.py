"""Frame-time capture through MangoHud's Vulkan layer.

tf2bench gives the game its own MangoHud config (hidden HUD, one log row per presented frame)
and starts and stops logging over MangoHud's control socket, an abstract Unix socket named by
the ``control`` option. Rows carry ``elapsed`` nanoseconds since logging began; anchoring that
to the moment the start command was sent places every frame on tf2bench's own clock.
"""

from __future__ import annotations

import shutil
import socket
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from ..errors import MeasurementError

LAYER_MANIFESTS = (
    Path("/usr/share/vulkan/implicit_layer.d"),
    Path("/etc/vulkan/implicit_layer.d"),
    Path.home() / ".local/share/vulkan/implicit_layer.d",
)
FLATPAK_MANGOHUD_EXT = "org.freedesktop.Platform.VulkanLayer.MangoHud"
FLATPAK_INSTALLATIONS = (
    Path("/var/lib/flatpak"),
    Path.home() / ".local/share/flatpak",
)
FLATPAK_SANDBOX_MANIFESTS = (
    Path("/usr/lib/extensions/vulkan/share/vulkan/implicit_layer.d"),
    Path("/usr/lib/extensions/vulkan/MangoHud/share/vulkan/implicit_layer.d"),
)
TELEMETRY_COLUMNS = ("cpu_load", "gpu_load", "cpu_temp", "gpu_temp", "cpu_power", "gpu_power", "gpu_vram_used")


def _has_manifest(directory: Path) -> bool:
    return directory.is_dir() and any(directory.glob("MangoHud*.json"))


def installed(*, flatpak: bool = False, runtime_branch: tuple[str, str] | None = None,
              flatpak_roots: tuple[Path, ...] = FLATPAK_INSTALLATIONS) -> bool:
    """Whether MangoHud's implicit Vulkan layer is present (on the host, or in Flatpak)."""
    if flatpak:
        if any(_has_manifest(directory) for directory in FLATPAK_SANDBOX_MANIFESTS):
            return True
        for root in flatpak_roots:
            ext_root = root / "runtime" / FLATPAK_MANGOHUD_EXT
            if not ext_root.is_dir():
                continue
            if runtime_branch is not None:
                arch, branch = runtime_branch
                if _has_manifest(ext_root / arch / branch / "active" / "files" / "share/vulkan/implicit_layer.d"):
                    return True
            else:
                if any(ext_root.glob("*/*/active/files/share/vulkan/implicit_layer.d/MangoHud*.json")):
                    return True
        return False
    if shutil.which("mangohud"):
        return True
    return any(_has_manifest(directory) for directory in LAYER_MANIFESTS)


def flatpak_mounted(launch_client: Path, bus_name: str) -> bool:
    """Whether MangoHud's Vulkan layer is actually mounted inside the running Flatpak Steam instance."""
    probe = " ".join(f"{directory}/MangoHud*.json" for directory in FLATPAK_SANDBOX_MANIFESTS)
    try:
        proc = subprocess.run(
            [str(launch_client), f"--bus-name={bus_name}", "--", "/bin/sh", "-c", f"ls {probe} >/dev/null 2>&1"],
            capture_output=True, timeout=5.0,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def config_text(output_dir: Path, control_name: str) -> str:
    """A complete MangoHud config: nothing drawn, every frame logged, no limiter."""
    return "\n".join([
        "no_display",
        "log_interval=0",
        f"control={control_name}",
        f"output_folder={output_dir}",
        "fps_limit=0",
        # Sensors are sampled only for elements that are enabled, hidden HUD or not.
        "cpu_stats", "cpu_temp", "cpu_power", "gpu_stats", "gpu_temp", "gpu_power", "vram", "ram",
    ]) + "\n"


def environment(config_path: Path) -> dict[str, str]:
    return {"MANGOHUD": "1", "MANGOHUD_CONFIGFILE": str(config_path)}


class Control:
    """Client for one game's MangoHud control socket."""

    def __init__(self, name: str, clock: Callable[[], float] = time.monotonic, connect_timeout: float = 2.0):
        self.name = name
        self.clock = clock
        self._connect_timeout = connect_timeout
        self._socket: socket.socket | None = None
        self.greeting = ""

    def connect(self, timeout: float | None = None) -> None:
        if self._socket is not None:
            return
        wait = self._connect_timeout if timeout is None else timeout
        deadline = time.monotonic() + max(0.0, wait)
        last_exc: OSError | None = None
        connection: socket.socket | None = None
        while True:
            attempt = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            attempt.settimeout(max(0.1, deadline - time.monotonic()))
            try:
                attempt.connect("\0" + self.name)
                connection = attempt
                break
            except OSError as exc:
                attempt.close()
                last_exc = exc
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.05)
        if connection is None:
            detail = last_exc.strerror or str(last_exc) if last_exc is not None else "timed out"
            raise MeasurementError(
                f"MangoHud's control socket is not reachable ({detail}); is the layer loaded in the game (with -vulkan)?"
            ) from last_exc
        try:
            connection.settimeout(0.3)
            self.greeting = connection.recv(4096).decode("utf-8", "replace")
        except (socket.timeout, OSError):
            self.greeting = ""
        self._socket = connection

    def _drain(self) -> None:
        """Discard any buffered responses from an earlier command so they cannot satisfy a later wait."""
        if self._socket is None:
            return
        try:
            self._socket.settimeout(0.0)
            while self._socket.recv(4096):
                pass
        except (BlockingIOError, socket.timeout, OSError):
            pass

    def start_logging(self) -> float:
        """Ask MangoHud to begin a log; returns the clock reading just after the request left."""
        self.connect()
        assert self._socket is not None
        self._drain()
        self._socket.settimeout(2.0)
        self._socket.sendall(b":logging=1;")
        return self.clock()

    def stop_logging(self, timeout: float = 5.0) -> float | None:
        """Ask MangoHud to finish its log; returns when it confirmed, or None if it never did."""
        if self._socket is None:
            return None
        try:
            self._drain()
            deadline = time.monotonic() + timeout
            self._socket.settimeout(timeout)
            self._socket.sendall(b":logging=0;")
            received = b""
            while b"LoggingFinished" not in received:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._socket.settimeout(remaining)
                chunk = self._socket.recv(4096)
                if not chunk:
                    return None
                received += chunk
            return self.clock()
        except (socket.timeout, OSError):
            return None

    def close(self) -> None:
        if self._socket is not None:
            try:
                self._socket.close()
            finally:
                self._socket = None


@dataclass
class FrameLog:
    """One MangoHud log: when each frame was presented, and sampled sensors."""

    path: Path
    elapsed: list[float]                                  # seconds since logging began, one per frame
    telemetry: dict[str, list[float]] = field(default_factory=dict)   # sampled every ``telemetry_step`` rows
    telemetry_step: int = 1
    system: dict[str, str] = field(default_factory=dict)


def frame_log_files(directory: Path) -> list[Path]:
    """Per-frame logs in a MangoHud output folder, oldest first (summary files excluded)."""
    files = [p for p in Path(directory).glob("*.csv") if not p.name.endswith("_summary.csv")]
    return sorted(files, key=lambda p: (p.stat().st_mtime_ns, p.name))


def parse_log(path: Path, telemetry_step: int = 100) -> FrameLog:
    """Read a MangoHud per-frame log.

    Layout: a system-info header line and its values, then a column header beginning with
    ``fps,`` and one row per frame whose last column is ``elapsed`` in nanoseconds.
    """
    path = Path(path)
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    header = next((i for i, line in enumerate(lines) if line.startswith("fps,")), None)
    if header is None:
        raise MeasurementError(f"{path.name} is not a MangoHud frame log (no column header)")
    columns = lines[header].split(",")
    if "elapsed" not in columns:
        raise MeasurementError(f"{path.name} has no 'elapsed' column; unsupported MangoHud version")
    system: dict[str, str] = {}
    if header >= 2 and lines[header - 2].startswith("os,"):
        system = dict(zip(lines[header - 2].split(","), lines[header - 1].split(",")))
    elapsed_at = columns.index("elapsed")
    wanted = [(name, columns.index(name)) for name in TELEMETRY_COLUMNS if name in columns]
    elapsed: list[float] = []
    telemetry: dict[str, list[float]] = {name: [] for name, _ in wanted}
    width = len(columns)
    for line in lines[header + 1:]:
        fields = line.split(",")
        if len(fields) != width:
            continue                                      # a row cut short when the game was stopped
        try:
            value = int(fields[elapsed_at]) / 1e9
        except ValueError:
            continue
        if len(elapsed) % telemetry_step == 0:
            for name, index in wanted:
                try:
                    telemetry[name].append(float(fields[index]))
                except ValueError:
                    telemetry[name].append(float("nan"))
        elapsed.append(value)
    return FrameLog(path, elapsed, telemetry, telemetry_step, system)
