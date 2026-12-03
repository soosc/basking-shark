"""Durations like 7d, 36h or 1w2d."""

from __future__ import annotations

import re
from datetime import timedelta

_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
_PART = re.compile(r"(\d+)([smhdw])")


def parse_duration(text: str) -> timedelta:
    """Parse durations like "7d", "36h", "1w2d" or "0s"."""
    s = str(text).strip().lower().replace(" ", "")
    if not s or _PART.sub("", s):
        raise ValueError(f"bad duration {text!r}: use a number and a unit (s, m, h, d, w), like 7d, 36h or 1w2d")
    return timedelta(seconds=sum(int(n) * _UNITS[u] for n, u in _PART.findall(s)))


def format_duration(td: timedelta) -> str:
    """Short human form, at most two units: 6d23h, 4h10m, 45s."""
    secs = int(td.total_seconds())
    if secs <= 0:
        return "0s"
    out = []
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if secs >= size:
            out.append(f"{secs // size}{unit}")
            secs %= size
    if not out:
        out.append(f"{secs}s")
    return "".join(out[:2])
