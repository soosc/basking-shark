"""One pass over one repo: find local branches whose PR is merged and, once the
delay since the merge has passed, delete the worktree, local branch and remote
branch.

Skips, and leaves for a person to look at:
- branches with commits that never made it into the merged PR
- worktrees with uncommitted or untracked files
- locked worktrees (an agent is probably using them)
- worktrees bind-mounted by a docker container that isn't part of a compose
  project (compose projects are taken down first, otherwise they keep running
  against an empty directory)
- remote branches that have moved since the merge (the local side is still cleaned)
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .config import RepoConfig, format_duration

CLEANED = "cleaned"
WOULD_CLEAN = "would clean"
WAITING = "waiting"
SKIP = "skip"
WARNING = "warning"


@dataclass(frozen=True)
class Outcome:
    branch: str
    status: str
    detail: str = ""


class RepoError(Exception):
    """The repo can't be checked at all (missing, not git, gh can't read it)."""


class NoRemote(Exception):
    """The repo has no remote, so it has no PRs to wait for."""


def _run(args: list[str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(args, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, text=True)


def _out(args: list[str], cwd: Path) -> str | None:
    p = _run(args, cwd)
    return p.stdout.strip() if p.returncode == 0 else None


@dataclass(frozen=True)
class Worktree:
    path: Path
    branch: str | None
    locked: bool


def list_worktrees(repo: Path) -> list[Worktree]:
    out = _out(["git", "worktree", "list", "--porcelain"], repo) or ""
    trees, cur = [], {}
    for line in [*out.splitlines(), ""]:
        if not line:
            if cur:
                trees.append(Worktree(Path(cur["worktree"]), cur.get("branch"), cur.get("locked", False)))
            cur = {}
        elif line.startswith("worktree "):
            cur["worktree"] = line[len("worktree "):]
        elif line.startswith("branch refs/heads/"):
            cur["branch"] = line[len("branch refs/heads/"):]
        elif line == "locked" or line.startswith("locked "):
            cur["locked"] = True
    return trees


@dataclass(frozen=True)
class MergedPR:
    number: int
    head_oid: str
    merged_at: datetime


def merged_pr(repo: Path, branch: str) -> MergedPR | None:
    """The branch's latest PR, if it was merged. gh picks the most recent PR
    for a head branch, so a branch reused for a newer, open PR isn't touched."""
    out = _out(["gh", "pr", "view", branch, "--json", "number,state,headRefOid,mergedAt"], repo)
    if not out:
        return None
    pr = json.loads(out)
    if pr.get("state") != "MERGED" or not pr.get("mergedAt"):
        return None
    return MergedPR(pr["number"], pr["headRefOid"], datetime.fromisoformat(pr["mergedAt"]))


def containers_using(path: Path) -> tuple[set[str], set[str]]:
    """Compose projects and standalone containers, running or stopped, with a
    bind mount of path or anything inside it."""
    projects: set[str] = set()
    loose: set[str] = set()
    if not shutil.which("docker"):
        return projects, loose
    ids = _out(["docker", "ps", "-aq"], path.parent)
    if not ids:
        return projects, loose
    out = _out(["docker", "inspect", *ids.split()], path.parent)
    if not out:
        return projects, loose
    targets = {str(path).rstrip("/"), os.path.realpath(path).rstrip("/")}
    for c in json.loads(out):
        for m in c.get("Mounts") or []:
            src = (m.get("Source") or "").rstrip("/")
            if m.get("Type") == "bind" and any(src == t or src.startswith(t + "/") for t in targets):
                project = ((c.get("Config") or {}).get("Labels") or {}).get("com.docker.compose.project")
                if project:
                    projects.add(project)
                else:
                    loose.add(c.get("Name", "").lstrip("/"))
                break
    return projects, loose


def clean_repo(cfg: RepoConfig, now: datetime, dry_run: bool = False) -> list[Outcome]:
    repo = cfg.path
    if not repo.is_dir():
        raise RepoError(f"{repo} doesn't exist")
    if _out(["git", "rev-parse", "--git-dir"], repo) is None:
        raise RepoError(f"{repo} isn't a git repository")
    if not _out(["git", "remote"], repo):
        raise NoRemote(f"{repo} has no remote")
    default = _out(["gh", "repo", "view", "--json", "defaultBranchRef", "-q", ".defaultBranchRef.name"], repo)
    if not default:
        raise RepoError(f"gh couldn't read {repo} (signed in? GitHub remote?)")

    trees = list_worktrees(repo)
    main_wt = trees[0].path
    current = _out(["git", "branch", "--show-current"], main_wt) or ""

    fetch_warning = None
    if _run(["git", "fetch", "--prune", "--quiet"], main_wt).returncode != 0:
        fetch_warning = Outcome("", WARNING, "fetch failed; using local state")

    branches = (_out(["git", "for-each-ref", "--format=%(refname:short)", "refs/heads"], main_wt) or "").splitlines()
    outcomes = [fetch_warning] if fetch_warning else []
    for br in branches:
        if br in (default, current):
            continue
        pr = merged_pr(main_wt, br)
        if pr is None:
            continue
        outcome = _clean_branch(cfg, main_wt, trees, br, pr, now, dry_run)
        if outcome:
            outcomes.append(outcome)

    if not dry_run:
        _run(["git", "worktree", "prune"], main_wt)
    return outcomes


def _clean_branch(
    cfg: RepoConfig,
    main_wt: Path,
    trees: list[Worktree],
    br: str,
    pr: MergedPR,
    now: datetime,
    dry_run: bool,
) -> Outcome | None:
    due = pr.merged_at + cfg.delay
    if now < due:
        return Outcome(br, WAITING, f"PR #{pr.number} merged {format_duration(now - pr.merged_at)} ago; cleans in {format_duration(due - now)}")

    tip = _out(["git", "rev-parse", f"refs/heads/{br}"], main_wt)
    if tip != pr.head_oid and _run(["git", "merge-base", "--is-ancestor", tip or "", pr.head_oid], main_wt).returncode != 0:
        return Outcome(br, SKIP, f"has commits that aren't in merged PR #{pr.number}")

    wt = next((t for t in trees if t.branch == br), None)
    if wt and wt.path == main_wt:
        return None
    stopped: list[str] = []
    if wt:
        if wt.locked:
            return Outcome(br, SKIP, f"worktree is locked, probably in use: {wt.path}")
        if wt.path.is_dir():
            status = _out(["git", "status", "--porcelain"], wt.path)
            if status is None or status:
                return Outcome(br, SKIP, f"uncommitted changes in {wt.path}")
            projects, loose = containers_using(wt.path)
            if loose:
                return Outcome(br, SKIP, f"docker container {', '.join(sorted(loose))} mounts {wt.path}; remove it first")
            for proj in sorted(projects):
                if not dry_run and _run(["docker", "compose", "-p", proj, "down"], main_wt).returncode != 0:
                    return Outcome(br, SKIP, f"docker compose -p {proj} down failed")
                stopped.append(proj)
        # --force: status is clean, so this only gets past ignored files (.env, node_modules, ...).
        if not dry_run and _run(["git", "worktree", "remove", "--force", str(wt.path)], main_wt).returncode != 0:
            return Outcome(br, SKIP, f"couldn't remove {wt.path}")

    remote = _out(["git", "config", f"branch.{br}.remote"], main_wt) or "origin"
    merge_ref = _out(["git", "config", f"branch.{br}.merge"], main_wt) or ""
    rbr = merge_ref.removeprefix("refs/heads/") or br

    if not dry_run and _run(["git", "branch", "-D", "-q", br], main_wt).returncode != 0:
        return Outcome(br, SKIP, "couldn't delete the local branch")

    notes = [f"PR #{pr.number}"]
    if wt:
        notes.append(f"worktree {wt.path}")
    ls = _out(["git", "ls-remote", remote, f"refs/heads/{rbr}"], main_wt)
    rsha = ls.split()[0] if ls else ""
    if rsha == pr.head_oid:
        if dry_run or _run(["git", "push", "--quiet", remote, "--delete", rbr], main_wt).returncode == 0:
            notes.append(f"{remote}/{rbr}")
        else:
            notes.append(f"couldn't delete {remote}/{rbr}")
    elif rsha:
        notes.append(f"{remote}/{rbr} has new commits; left it")
    if stopped:
        notes.append(f"stopped docker: {', '.join(stopped)}")
    return Outcome(br, WOULD_CLEAN if dry_run else CLEANED, "; ".join(notes))

