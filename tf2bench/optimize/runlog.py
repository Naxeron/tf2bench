"""Persistent state of an optimization run.

Three files in the run directory:

``run.json``         fixed header: parameters, search space, what was being measured
``launches.jsonl``   one line per finished launch, appended and flushed as each completes
``decisions.jsonl``  one line per decision or warning, appended the first time it is reached

Only the first two are inputs. Every decision is recomputed from the launch log by
``strategy.evaluate``, so resuming an interrupted run and regenerating a report are the same
operation: replay the log.
"""

from __future__ import annotations

import json
import math
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path

from ..errors import ConfigError

SCHEMA = 1
PRIMARY = "avg_fps"
SECONDARY = "low_1pct_fps"


@dataclass
class LaunchRecord:
    id: int
    key: str                              # which planned launch this fulfils, e.g. "screen/1/probe/lod=ultra/1"
    stage: str
    config: dict[str, str] | None         # level of every searched module; None = the user's own config
    passes: int
    ok: bool
    error: str | None = None
    started: float = 0.0                  # seconds since the epoch
    duration: float = 0.0
    pass_metrics: list[dict[str, float]] = field(default_factory=list)
    telemetry: dict[str, float] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    def y(self, metric: str = PRIMARY, passes: int | None = None) -> float | None:
        """Launch statistic: mean of ln(metric) over the first ``passes`` measured passes."""
        values = [p[metric] for p in self.pass_metrics[:passes] if p.get(metric, 0) > 0]
        if not values or (passes is not None and len(values) < passes):
            return None
        return math.fsum(math.log(v) for v in values) / len(values)

    def pass_logs(self, metric: str = PRIMARY) -> list[float]:
        return [math.log(p[metric]) for p in self.pass_metrics if p.get(metric, 0) > 0]


def config_key(config: dict[str, str] | None) -> str:
    return "current" if config is None else ",".join(f"{m}={lv}" for m, lv in sorted(config.items()))


class RunLog:
    def __init__(self, directory: Path, header: dict, launches: list[LaunchRecord], decisions: list[dict]):
        self.directory = Path(directory)
        self.header = header
        self.launches = launches
        self.decisions = decisions

    @classmethod
    def create(cls, directory: Path, header: dict) -> "RunLog":
        directory = Path(directory).resolve()
        if (directory / "run.json").exists():
            raise ConfigError(f"{directory} already holds a run; use --resume to continue it")
        directory.mkdir(parents=True, exist_ok=True)
        header = {"schema": SCHEMA, **header}
        temporary = directory / "run.json.tmp"
        temporary.write_text(json.dumps(header, indent=1), encoding="utf-8")
        os.replace(temporary, directory / "run.json")
        (directory / "launches.jsonl").touch()
        (directory / "decisions.jsonl").touch()
        return cls(directory, header, [], [])

    @classmethod
    def open(cls, directory: Path) -> "RunLog":
        directory = Path(directory).resolve()
        try:
            header = json.loads((directory / "run.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            raise ConfigError(f"{directory} is not an optimization run (no run.json)") from None
        if header.get("schema") != SCHEMA:
            raise ConfigError(f"{directory} was written by an incompatible tf2bench version")
        launches = [LaunchRecord(**row) for row in _read_lines(directory / "launches.jsonl")]
        return cls(directory, header, launches, _read_lines(directory / "decisions.jsonl"))

    def append(self, record: LaunchRecord) -> None:
        _append_line(self.directory / "launches.jsonl", asdict(record))
        self.launches.append(record)

    def record_decisions(self, events: list[dict]) -> list[dict]:
        """Append the events that have not been written before; returns those new ones."""
        seen = {event["id"] for event in self.decisions}
        fresh = [event for event in events if event["id"] not in seen]
        for event in fresh:
            _append_line(self.directory / "decisions.jsonl", event)
            self.decisions.append(event)
        return fresh

    def next_id(self) -> int:
        return len(self.launches) + 1


def _read_lines(path: Path) -> list[dict]:
    rows = []
    if not path.exists():
        return rows
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except ValueError:
            break            # a line cut short by a crash; everything before it is intact
    return rows


def _append_line(path: Path, row: dict) -> None:
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, separators=(",", ":"), default=str) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
