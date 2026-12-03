"""Config file loading: which repos to watch and how long to wait after a merge."""

from __future__ import annotations

import glob
import os
import re
import tomllib
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

DEFAULT_DELAY = timedelta(days=7)


def default_config_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or "~/.config"
    return Path(base).expanduser() / "basking-shark" / "config.toml"


class ConfigError(Exception):
    pass


_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
_PART = re.compile(r"(\d+)([smhdw])")


def parse_duration(text: str) -> timedelta:
    """Parse durations like "7d", "36h", "1w2d" or "0s"."""
    s = str(text).strip().lower().replace(" ", "")
    if not s or _PART.sub("", s):
        raise ConfigError(f"bad duration {text!r}: use a number and a unit, like 7d, 36h or 1w2d")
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


@dataclass(frozen=True)
class RepoConfig:
    path: Path
    delay: timedelta


@dataclass(frozen=True)
class Config:
    delay: timedelta
    repos: list[RepoConfig]


def _expand(pattern: str) -> list[Path]:
    """Expand ~, $VARS and globs. A glob keeps only directories that are git
    checkouts; a plain path is kept as given, so a typo gets reported rather
    than silently ignored."""
    expanded = os.path.expanduser(os.path.expandvars(pattern))
    if not glob.has_magic(expanded):
        return [Path(expanded)]
    return [
        Path(p)
        for p in sorted(glob.glob(expanded))
        if os.path.isdir(p) and os.path.exists(os.path.join(p, ".git"))
    ]


def load(path: Path) -> Config:
    try:
        data = tomllib.loads(path.read_text())
    except FileNotFoundError:
        raise ConfigError(f"no config file at {path} (see config.example.toml)") from None
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: {e}") from None
    return parse(data)


def parse(data: dict) -> Config:
    unknown = set(data) - {"delay", "repos"}
    if unknown:
        raise ConfigError(f"unknown config keys: {', '.join(sorted(unknown))}")
    delay = parse_duration(data["delay"]) if "delay" in data else DEFAULT_DELAY

    repos: dict[Path, RepoConfig] = {}
    for entry in data.get("repos", []):
        if isinstance(entry, str):
            pattern, repo_delay = entry, delay
        elif isinstance(entry, dict) and isinstance(entry.get("path"), str):
            extra = set(entry) - {"path", "delay"}
            if extra:
                raise ConfigError(f"unknown keys in repo {entry['path']!r}: {', '.join(sorted(extra))}")
            pattern = entry["path"]
            repo_delay = parse_duration(entry["delay"]) if "delay" in entry else delay
        else:
            raise ConfigError(f"each repo must be a path or a table with a path, got {entry!r}")
        for p in _expand(pattern):
            # Later entries win, so a specific repo can override a glob above it.
            p = p.resolve()
            repos.pop(p, None)
            repos[p] = RepoConfig(p, repo_delay)
    return Config(delay=delay, repos=list(repos.values()))
