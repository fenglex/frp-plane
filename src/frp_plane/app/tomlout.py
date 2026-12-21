"""Minimal, strict TOML *writer* for the shape frp-plane produces.

Why not tomli-w: it inlines small arrays-of-tables by a line-width heuristic, so the
same proxy could be rendered as `proxies = [{...}]` or as a `[[proxies]]` section
depending on its size. frp-plane needs one stable, diff-friendly layout:

    serverAddr = "..."
    auth.method = "token"
    ...
    [[proxies]]
    name = "ssh"
    type = "tcp"
    transport.useEncryption = true

Only the value types frp configs need are supported (str/int/float/bool, lists of
those, and nested dicts flattened to dotted keys). Anything else is a TypeError —
a wrong type must never silently produce a config frp would interpret differently.
"""
from __future__ import annotations

import re
from typing import Any, Iterator

_BARE_KEY = re.compile(r"^[A-Za-z0-9_-]+$")


def dump_string(s: str) -> str:
    out = ['"']
    for ch in s:
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\t":
            out.append("\\t")
        elif ch == "\r":
            out.append("\\r")
        elif ord(ch) < 0x20 or ord(ch) == 0x7F:
            out.append("\\u%04X" % ord(ch))
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def dump_key(k: str) -> str:
    if not isinstance(k, str) or k == "":
        raise TypeError(f"invalid TOML key: {k!r}")
    return k if _BARE_KEY.match(k) else dump_string(k)


def dump_value(v: Any) -> str:
    if isinstance(v, bool):  # before int: bool is a subclass of int
        return "true" if v else "false"
    if v is None:
        raise TypeError("None cannot be rendered; omit the key instead")
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        if v != v or v in (float("inf"), float("-inf")):
            raise ValueError("non-finite float cannot be rendered")
        return repr(v)
    if isinstance(v, str):
        return dump_string(v)
    if isinstance(v, (list, tuple)):
        return "[" + ", ".join(dump_value(x) for x in v) + "]"
    if isinstance(v, dict):
        return "{ " + ", ".join(f"{dump_key(k)} = {dump_value(x)}" for k, x in v.items()) + " }"
    raise TypeError(f"cannot render value of type {type(v).__name__}: {v!r}")


def flatten(d: dict[str, Any], prefix: str = "") -> Iterator[tuple[str, Any]]:
    """{"transport": {"useEncryption": True}} -> ("transport.useEncryption", True)."""
    for k, v in d.items():
        key = f"{prefix}.{dump_key(k)}" if prefix else dump_key(k)
        if isinstance(v, dict):
            if not v:
                continue
            yield from flatten(v, key)
        else:
            yield key, v


def dump_table(d: dict[str, Any]) -> str:
    return "".join(f"{k} = {dump_value(v)}\n" for k, v in flatten(d))


def dump_document(cold: dict[str, Any], arrays: list[tuple[str, list[dict[str, Any]]]]) -> str:
    """Top-level scalars/tables first, then arrays of tables ([[name]])."""
    parts = [dump_table(cold).rstrip("\n")]
    for arr_name, sections in arrays:
        for sec in sections:
            body = dump_table(sec).rstrip("\n")
            parts.append(f"[[{arr_name}]]\n{body}")
    return "\n\n".join(parts) + "\n"
