"""Minimal reader and writer for Valve's text KeyValues format (.vdf, .acf, .vdm).

Only what Steam's config files and demo action files need: quoted and bare tokens, nested
blocks, ``//`` comments and ``[$COND]`` suffixes (skipped). Duplicate keys keep the last value.
"""

from __future__ import annotations

from typing import Any, Iterator

_ESCAPES = {"n": "\n", "t": "\t", "\\": "\\", '"': '"'}


def _tokens(text: str) -> Iterator[str | tuple[str]]:
    """Yield structural tokens as plain strings and string values wrapped in a 1-tuple."""
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c.isspace():
            i += 1
        elif c == "/" and text.startswith("//", i):
            end = text.find("\n", i)
            i = n if end < 0 else end
        elif c in "{}":
            yield c
            i += 1
        elif c == '"':
            i += 1
            out = []
            while i < n and text[i] != '"':
                if text[i] == "\\" and i + 1 < n and text[i + 1] in _ESCAPES:
                    out.append(_ESCAPES[text[i + 1]])
                    i += 2
                else:
                    out.append(text[i])
                    i += 1
            if i >= n:
                raise ValueError("Unterminated quoted string in KeyValues text")
            i += 1
            yield ("".join(out),)
        else:
            start = i
            while i < n and not text[i].isspace() and text[i] not in '{}"':
                i += 1
            word = text[start:i]
            if not (word.startswith("[") and word.endswith("]")):  # platform conditional
                yield (word,)


def loads(text: str) -> dict[str, Any]:
    """Parse KeyValues text into nested dicts of strings."""
    root: dict[str, Any] = {}
    stack = [root]
    key: str | None = None
    for token in _tokens(text.lstrip("﻿")):
        if token == "{":
            if key is None:
                raise ValueError("KeyValues block opened without a name")
            child: dict[str, Any] = {}
            stack[-1][key] = child
            stack.append(child)
            key = None
        elif token == "}":
            if key is not None or len(stack) == 1:
                raise ValueError("Unbalanced '}' in KeyValues text")
            stack.pop()
        elif key is None:
            key = token[0]
        else:
            stack[-1][key] = token[0]
            key = None
    if key is not None or len(stack) != 1:
        raise ValueError("KeyValues text ended inside a block or after a lone key")
    return root


def _quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def dumps(data: dict[str, Any], indent: int = 0) -> str:
    """Serialize nested dicts back to KeyValues text."""
    pad = "\t" * indent
    lines = []
    for key, value in data.items():
        if isinstance(value, dict):
            lines += [f"{pad}{_quote(str(key))}", f"{pad}{{", dumps(value, indent + 1).rstrip("\n"), f"{pad}}}"]
        else:
            lines.append(f"{pad}{_quote(str(key))}\t\t{_quote(str(value))}")
    return "\n".join(line for line in lines if line != "") + "\n"


def get(data: dict[str, Any], *path: str, default: Any = None) -> Any:
    """Case-insensitive nested lookup; Steam is not consistent about key case."""
    node: Any = data
    for part in path:
        if not isinstance(node, dict):
            return default
        match = next((k for k in node if k.lower() == part.lower()), None)
        if match is None:
            return default
        node = node[match]
    return node
