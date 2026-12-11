"""Source demo files: header facts and the action files that script their playback.

A demo ``name.dem`` may be accompanied by ``name.vdm``, a KeyValues list of actions the engine
runs at exact playback ticks. tf2bench uses ``PlayCommands`` actions to print markers at the
edges of the measured window and to chain one pass into the next, so the engine itself keeps
time and no external seeking is needed.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from pathlib import Path

from .errors import ConfigError

_MAGIC = b"HL2DEMO\0"
_HEADER_SIZE = 1072


@dataclass(frozen=True)
class DemoHeader:
    demo_protocol: int
    network_protocol: int
    server_name: str
    client_name: str
    map_name: str
    game_directory: str
    playback_seconds: float
    ticks: int
    frames: int

    @property
    def tick_interval(self) -> float:
        """Seconds per tick as recorded; 0.015 on a standard 66.67-tick TF2 server."""
        return self.playback_seconds / self.ticks if self.ticks > 0 else 0.0

    @property
    def is_pov(self) -> bool:
        """SourceTV demos have no local player, so class configs never run during them."""
        return "sourcetv" not in self.client_name.lower() and "sourcetv" not in self.server_name.lower()


def read_header(path: Path | str) -> DemoHeader:
    path = Path(path)
    try:
        with path.open("rb") as handle:
            raw = handle.read(_HEADER_SIZE)
    except OSError as exc:
        raise ConfigError(f"Cannot read demo {path}: {exc.strerror or exc}") from exc
    if len(raw) < _HEADER_SIZE or raw[:8] != _MAGIC:
        raise ConfigError(f"{path} is not a Source demo file")

    def text(offset: int) -> str:
        return raw[offset:offset + 260].split(b"\0", 1)[0].decode("utf-8", "replace")

    demo_protocol, network_protocol = struct.unpack_from("<ii", raw, 8)
    seconds, ticks, frames, _signon = struct.unpack_from("<fiii", raw, 1056)
    return DemoHeader(demo_protocol, network_protocol, text(16), text(276), text(536), text(796),
                      seconds, ticks, frames)


@dataclass(frozen=True)
class Action:
    """Console commands the engine runs when playback reaches ``tick``."""

    tick: int
    commands: str


def render_actions(actions: list[Action]) -> str:
    """Serialize actions as a ``.vdm`` file. Commands must not contain double quotes."""
    blocks = []
    for index, action in enumerate(sorted(actions, key=lambda a: a.tick), 1):
        if '"' in action.commands or "\n" in action.commands:
            raise ValueError(f"Demo action commands cannot contain quotes or newlines: {action.commands!r}")
        if action.tick < 1:
            raise ValueError("Demo actions need a tick of at least 1")
        blocks.append(
            f'\t"{index}"\n\t{{\n\t\tfactory "PlayCommands"\n\t\tname "tf2bench{index}"\n'
            f'\t\tstarttick "{action.tick}"\n\t\tcommands "{action.commands}"\n\t}}')
    return "demoactions\n{\n" + "\n".join(blocks) + "\n}\n"
