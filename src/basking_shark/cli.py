"""basking-shark: delete worktrees and branches a set time after their PR merges."""

from __future__ import annotations

import argparse
import fcntl
import os
import plistlib
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from . import config as cfgmod
from .cleaner import WAITING, NoRemote, RepoError, clean_repo

LABEL = "local.basking-shark"
AGENT_PATH = Path("~/Library/LaunchAgents").expanduser() / f"{LABEL}.plist"
LOG_PATH = Path("~/Library/Logs/basking-shark.log").expanduser()
AGENT_PATH_ENV = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"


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


def _sweep(args, dry_run: bool, show_waiting: bool) -> int:
    cfg = _load(args)
    if not cfg.repos:
        print("no repos configured", file=sys.stderr)
        return 1
    stamp = "" if sys.stdout.isatty() else datetime.now().strftime("%Y-%m-%d %H:%M:%S ")
    now = datetime.now(timezone.utc)
    failed = False
    for repo in cfg.repos:
        name = repo.path.name
        try:
            outcomes = clean_repo(repo, now, dry_run=dry_run)
        except NoRemote:
            if show_waiting:
                print(f"{stamp}{name}: no remote")
            continue
        except RepoError as e:
            print(f"{stamp}{name}: error: {e}", flush=True)
            failed = True
            continue
        for o in outcomes:
            if o.status == WAITING and not show_waiting:
                continue
            branch = f" {o.branch}" if o.branch else ""
            print(f"{stamp}{name}: {o.status}{branch}  ({o.detail})", flush=True)
        if show_waiting and not outcomes:
            print(f"{stamp}{name}: no merged branches")
    return 1 if failed else 0


def cmd_run(args) -> int:
    lock = open(_state_dir() / "lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("another basking-shark run is in progress", file=sys.stderr)
        return 0
    return _sweep(args, dry_run=args.dry_run, show_waiting=args.verbose)


def cmd_status(args) -> int:
    return _sweep(args, dry_run=True, show_waiting=True)


def cmd_install(args) -> int:
    if sys.platform != "darwin":
        print("install sets up a launchd agent, which needs macOS; run `basking-shark run` from cron instead", file=sys.stderr)
        return 1
    config_path = Path(args.config).expanduser().resolve()
    cfgmod.load(config_path)  # refuse to install a schedule that can't run
    interval = int(cfgmod.parse_duration(args.every).total_seconds())
    if interval < 60:
        print("--every must be at least 1m", file=sys.stderr)
        return 1
    plist = {
        "Label": LABEL,
        "ProgramArguments": [sys.executable, "-m", "basking_shark", "run", "--config", str(config_path)],
        "StartInterval": interval,
        "RunAtLoad": True,
        "ProcessType": "Background",
        "LowPriorityIO": True,
        "EnvironmentVariables": {"PATH": AGENT_PATH_ENV, "HOME": str(Path.home())},
        "StandardOutPath": str(LOG_PATH),
        "StandardErrorPath": str(LOG_PATH),
    }
    AGENT_PATH.parent.mkdir(parents=True, exist_ok=True)
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    domain = f"gui/{os.getuid()}"
    subprocess.run(["launchctl", "bootout", domain, str(AGENT_PATH)], capture_output=True)
    AGENT_PATH.write_bytes(plistlib.dumps(plist))
    p = subprocess.run(["launchctl", "bootstrap", domain, str(AGENT_PATH)], capture_output=True, text=True)
    if p.returncode != 0:
        print(f"launchctl bootstrap failed: {p.stderr.strip()}", file=sys.stderr)
        return 1
    print(f"installed {AGENT_PATH}\nruns every {cfgmod.format_duration(cfgmod.parse_duration(args.every))}; log: {LOG_PATH}")
    return 0


def cmd_uninstall(args) -> int:
    subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}", str(AGENT_PATH)], capture_output=True)
    if AGENT_PATH.exists():
        AGENT_PATH.unlink()
        print(f"removed {AGENT_PATH}")
    else:
        print("not installed")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="basking-shark", description=__doc__)
    parser.add_argument("--config", default=str(cfgmod.default_config_path()), help="config file (default: %(default)s)")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="clean up every merged branch whose delay has passed")
    run.add_argument("--dry-run", action="store_true", help="say what would be cleaned without changing anything")
    run.add_argument("-v", "--verbose", action="store_true", help="also list merged branches still waiting")
    run.add_argument("--repo", action="append", help="only this repo (repeatable)")
    run.set_defaults(func=cmd_run)

    status = sub.add_parser("status", help="list merged branches, when each will be cleaned, and what would be skipped")
    status.add_argument("--repo", action="append", help="only this repo (repeatable)")
    status.set_defaults(func=cmd_status)

    install = sub.add_parser("install", help="install a launchd agent that runs `run` on a schedule")
    install.add_argument("--every", default="1h", help="how often to run (default: %(default)s)")
    install.set_defaults(func=cmd_install)

    uninstall = sub.add_parser("uninstall", help="remove the launchd agent")
    uninstall.set_defaults(func=cmd_uninstall)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except cfgmod.ConfigError as e:
        print(f"config: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
