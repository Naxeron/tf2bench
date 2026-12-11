"""Frame-time capture on Windows through Intel's PresentMon. Not wired up and not tested.

What exists: locating the tool, the command line for a capture of one process, and a parser
that turns its CSV into the same per-frame timestamps the MangoHud backend produces. What is
missing is the part ``bench.run_launch`` does for MangoHud: starting a capture at a pass's
``PRE`` marker and ending it after ``END``. PresentMon has no control socket, so that means
starting one ``--timed`` capture per pass and anchoring its clock to the launch time of the
capture process. Until someone can test that on Windows, benchmark launches there are refused
with an explanation rather than attempted.
"""

from __future__ import annotations

import csv
import shutil
from pathlib import Path

from ..errors import MeasurementError
from .mangohud import FrameLog


def installed() -> str | None:
    """Path of the PresentMon console application, if it is on PATH."""
    return shutil.which("PresentMon") or shutil.which("presentmon")


def command(executable: str, process_id: int, output: Path, seconds: float) -> list[str]:
    """Capture one process for a fixed time and exit. Flags as documented for PresentMon 2.x."""
    return [executable, "--process_id", str(process_id), "--output_file", str(output), "--timed", f"{seconds:.0f}",
            "--terminate_after_timed", "--no_console_stats", "--stop_existing_session"]


def parse_log(path: Path) -> FrameLog:
    """Read a PresentMon CSV: cumulative ``MsBetweenPresents`` gives each frame's time since the first."""
    path = Path(path)
    with path.open(newline="", encoding="utf-8", errors="replace") as handle:
        reader = csv.DictReader(handle)
        column = next((name for name in (reader.fieldnames or [])
                       if name in ("MsBetweenPresents", "FrameTime", "msBetweenPresents")), None)
        if column is None:
            raise MeasurementError(f"{path.name} is not a PresentMon frame log (no frame-time column)")
        elapsed, total = [], 0.0
        for row in reader:
            try:
                total += float(row[column]) / 1000.0
            except (TypeError, ValueError):
                continue
            elapsed.append(total)
    return FrameLog(path, elapsed)
