"""Shared validation and ASCII table helpers for dhcp-sim."""

from __future__ import annotations

import re
from typing import Sequence

MAX_CLIENTS = 1000
MAX_CLIENT_INDEX = 0xFFFFFF
MAX_RELEASE_REPEAT = 1000


def mac_to_int(text: str) -> int:
    parts = text.split(":")
    if len(parts) != 6 or any(re.fullmatch(r"[0-9A-Fa-f]{2}", part) is None for part in parts):
        raise ValueError(f"invalid MAC address: {text!r}")
    value = 0
    for part in parts:
        value = (value << 8) | int(part, 16)
    return value


def int_to_mac(value: int) -> str:
    return ":".join(f"{(value >> shift) & 0xFF:02x}" for shift in (40, 32, 24, 16, 8, 0))


def client_mac(base_mac: str, index: int) -> str:
    if not 1 <= index <= MAX_CLIENT_INDEX:
        raise ValueError("client index must be between 1 and 16777215")
    base = mac_to_int(base_mac)
    first = (base >> 40) & 0xFF
    if first & 0x01:
        raise ValueError("base MAC must be unicast")
    if not first & 0x02:
        raise ValueError("base MAC must be locally administered (for example 02:00:00:00:00:00)")
    value = base + index
    if value >= 1 << 48:
        raise ValueError("MAC range overflows 48 bits")
    result_first = (value >> 40) & 0xFF
    if result_first & 0x03 != 0x02:
        raise ValueError("generated MAC left the locally administered unicast range")
    return int_to_mac(value)


def format_table(
    headers: Sequence[str],
    rows: Sequence[Sequence[object]],
    align: str | None = None,
) -> list[str]:
    """Return an aligned ASCII table as lines with no trailing spaces."""
    if align is None:
        align = "<" * len(headers)
    widths = [len(str(header)) for header in headers]
    for row in rows:
        for column, cell in enumerate(row):
            widths[column] = max(widths[column], len(str(cell)))

    def render(cells: Sequence[object]) -> str:
        parts: list[str] = []
        for column, cell in enumerate(cells):
            spec = ">" if align[column] == ">" else "<"
            parts.append(f"{str(cell):{spec}{widths[column]}}")
        return "  ".join(parts).rstrip()

    lines = [render(headers), "  ".join("-" * width for width in widths)]
    lines.extend(render(row) for row in rows)
    return lines
