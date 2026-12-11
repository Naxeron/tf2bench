"""Markers the game prints into its console log, timestamped as they reach disk.

The engine writes each ``echo`` argument as a separate console message, and the log does not
keep those in order or on one line when other output arrives at the same moment. Every marker
is therefore a single token (``TF2BENCH_START_2``) and is found by scanning the raw text, not
by splitting lines. Measured against tick spacing, a marker reaches the log within about 2 ms.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

PREFIX = "TF2BENCH_"
_MARKER = re.compile(r"TF2BENCH_([A-Z]+)(?:_(\d+))?(?=\s)")
_PLAYBACK = re.compile(r"Demo playback finished \(\s*([0-9.]+) seconds, (\d+) render frames, ([0-9.]+) fps\)")
_ASSIGNMENT = re.compile(r"(?<![\w.])([a-z0-9_]+)=([A-Za-z0-9_.\-]+)(?=\s)")

# Console lines that mean the demo will never play; seeing one ends the launch at once.
FATAL_PATTERNS = (
    "couldn't open file",
    "Missing map",
    "demo file protocol",
    "demo network protocol",
    "Unable to load demo",
    "not a valid demo file",
)


def token(kind: str, index: int | None = None) -> str:
    """The exact text a marker is printed as."""
    return f"{PREFIX}{kind}" if index is None else f"{PREFIX}{kind}_{index}"


@dataclass(frozen=True)
class Marker:
    kind: str
    index: int | None
    seen: float                # clock reading when the marker was first read from the log


class LogTail:
    """Incrementally read a growing console log and report new markers."""

    def __init__(self, path: Path, clock: Callable[[], float] = time.monotonic):
        self.path = Path(path)
        self.clock = clock
        self.text = ""
        self._offset = 0
        self._scanned = 0
        self._fatal_pos = 0
        self._fatal_hit: str | None = None
        self.markers: list[Marker] = []

    def poll(self) -> list[Marker]:
        try:
            size = self.path.stat().st_size
        except FileNotFoundError:
            return []
        if size <= self._offset:
            return []
        with self.path.open("rb") as handle:
            handle.seek(self._offset)
            chunk = handle.read()
        seen = self.clock()
        self._offset += len(chunk)
        self.text += chunk.decode("utf-8", "replace")
        fresh = []
        for match in _MARKER.finditer(self.text, self._scanned):
            fresh.append(Marker(match.group(1), int(match.group(2)) if match.group(2) else None, seen))
            self._scanned = match.end()
        self.markers += fresh
        return fresh

    def first(self, kind: str, index: int | None = None) -> Marker | None:
        return next((m for m in self.markers if m.kind == kind and m.index == index), None)

    def count(self, kind: str) -> int:
        return sum(1 for m in self.markers if m.kind == kind)

    def fatal(self) -> str | None:
        """The first console line that shows the demo cannot play, if any."""
        if self._fatal_hit is not None:
            return self._fatal_hit
        chunk = self.text[self._fatal_pos:]
        if not chunk:
            return None
        last_nl = chunk.rfind("\n")
        complete = chunk[:last_nl + 1] if last_nl >= 0 else ""
        tail = chunk[last_nl + 1:]
        for line in complete.splitlines():
            if any(pattern in line for pattern in FATAL_PATTERNS):
                self._fatal_hit = line.strip()[:200]
                return self._fatal_hit
        self._fatal_pos += len(complete)
        if tail and any(pattern in tail for pattern in FATAL_PATTERNS):
            return tail.strip()[:200]
        return None

    def between(self, opening: tuple[str, int | None], closing: tuple[str, int | None]) -> str | None:
        """Console text printed between two markers, or None until both are present."""
        match = re.search(re.escape(token(*opening)) + r"\s(.*?)" + re.escape(token(*closing)) + r"\s", self.text, re.S)
        return match.group(1) if match else None


def parse_assignments(text: str) -> dict[str, str]:
    """``name=value`` tokens anywhere in a block of console text (mastercomfig's level echo)."""
    return dict(_ASSIGNMENT.findall(text + "\n"))


def engine_playback_reports(text: str) -> list[tuple[float, int, float]]:
    """The engine's own (seconds, render frames, fps) summaries, one per finished playback.

    Printed only while ``developer`` is on, and covering playback from tick 100 to the stop.
    """
    return [(float(a), int(b), float(c)) for a, b, c in _PLAYBACK.findall(text)]
