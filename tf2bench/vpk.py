"""Read-only access to Valve VPK archives (directory versions 1 and 2).

Enough to pull config files out of a mastercomfig VPK. Entries stored in numbered sibling
archives (``name_000.vpk``) are supported; checksums are not verified.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from pathlib import Path

_SIGNATURE = 0x55AA1234
_EMBEDDED = 0x7FFF


@dataclass(frozen=True)
class _Entry:
    preload: bytes
    archive: int
    offset: int
    length: int


class VpkFile:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        data = self.path.read_bytes()
        if len(data) < 12:
            raise ValueError(f"{self.path} is too small to be a VPK")
        signature, version, tree_size = struct.unpack_from("<III", data, 0)
        if signature != _SIGNATURE or version not in (1, 2):
            raise ValueError(f"{self.path} is not a version 1 or 2 VPK directory")
        tree_start = 12 if version == 1 else 28
        self._data = data
        self._data_start = tree_start + tree_size
        self._entries: dict[str, _Entry] = {}
        self._read_tree(tree_start)

    def _cstring(self, offset: int) -> tuple[str, int]:
        end = self._data.index(b"\0", offset)
        return self._data[offset:end].decode("utf-8", "replace"), end + 1

    def _read_tree(self, offset: int) -> None:
        while True:
            extension, offset = self._cstring(offset)
            if not extension:
                return
            while True:
                directory, offset = self._cstring(offset)
                if not directory:
                    break
                while True:
                    name, offset = self._cstring(offset)
                    if not name:
                        break
                    _crc, preload_len, archive, entry_offset, entry_length, _term = struct.unpack_from(
                        "<IHHIIH", self._data, offset)
                    offset += 18
                    preload = self._data[offset:offset + preload_len]
                    offset += preload_len
                    full = name if extension == " " else f"{name}.{extension}"
                    if directory != " ":
                        full = f"{directory}/{full}"
                    self._entries[full.lower()] = _Entry(preload, archive, entry_offset, entry_length)

    def names(self) -> list[str]:
        return sorted(self._entries)

    def __contains__(self, name: str) -> bool:
        return name.lower() in self._entries

    def read(self, name: str) -> bytes:
        entry = self._entries.get(name.lower())
        if entry is None:
            raise KeyError(f"{name} is not in {self.path.name}")
        if entry.length == 0:
            return entry.preload
        if entry.archive == _EMBEDDED:
            start = self._data_start + entry.offset
            return entry.preload + self._data[start:start + entry.length]
        stem = self.path.name
        if not stem.endswith("_dir.vpk"):
            raise ValueError(f"{name} lives in a sibling archive but {stem} is not a _dir.vpk")
        sibling = self.path.with_name(f"{stem[:-len('_dir.vpk')]}_{entry.archive:03d}.vpk")
        with sibling.open("rb") as handle:
            handle.seek(entry.offset)
            return entry.preload + handle.read(entry.length)

    def read_text(self, name: str) -> str:
        return self.read(name).decode("utf-8", "replace")
