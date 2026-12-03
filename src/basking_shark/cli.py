"""basking-shark: delete worktrees and branches a set time after their PR merges."""

from __future__ import annotations

import argparse
import fcntl
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from . import config as cfgmod
from .cleaner import NoRemote, RepoError, clean_repo


def _state_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or "~/.local/state"
    d = Path(base).expanduser() / "basking-shark"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _load(args) -> cfgmod.Config:
    cfg = cfgmod.load(Path(args.config).expanduser())
    if args.repo:
        wanted = {Path(r).expanduser().resolve() for r in args.repo}
        known = {r.path: r for r in cfg.repos}
        cfg = cfgmod.Config(cfg.delay, [known.get(p) or cfgmod.RepoConfig(p, cfg.delay) for p in sorted(wanted)])
    return cfg


def _sweep(args, dry_run: bool) -> int:
    cfg = _load(args)
    if not cfg.repos:
        print("no repos configured", file=sys.stderr)
        return 1
    now = datetime.now(timezone.utc)
    failed = False
    for repo in cfg.repos:
        name = repo.path.name
        try:
            outcomes = clean_repo(repo, now, dry_run=dry_run)
        except NoRemote:
            print(f"{name}: no remote")
            continue
        except RepoError as e:
            print(f"{name}: error: {e}", flush=True)
            failed = True
            continue
        for o in outcomes:
            branch = f" {o.branch}" if o.branch else ""
            print(f"{name}: {o.status}{branch}  ({o.detail})", flush=True)
        if not outcomes:
            print(f"{name}: no merged branches")
    return 1 if failed else 0


def cmd_run(args) -> int:
    lock = open(_state_dir() / "lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("another basking-shark run is in progress", file=sys.stderr)
        return 0
    return _sweep(args, dry_run=args.dry_run)


def cmd_status(args) -> int:
    return _sweep(args, dry_run=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="basking-shark", description=__doc__)
    parser.add_argument("--config", default=str(cfgmod.default_config_path()), help="config file (default: %(default)s)")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="clean up every merged branch whose delay has passed")
    run.add_argument("--dry-run", action="store_true", help="say what would be cleaned without changing anything")
    run.add_argument("--repo", action="append", help="only this repo (repeatable)")
    run.set_defaults(func=cmd_run)

    status = sub.add_parser("status", help="same as run --dry-run: list merged branches and when each will be cleaned")
    status.add_argument("--repo", action="append", help="only this repo (repeatable)")
    status.set_defaults(func=cmd_status)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except cfgmod.ConfigError as e:
        print(f"config: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
