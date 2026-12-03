"""One repo: find local branches whose latest PR is merged and, for each kind of
thing asked for (worktree, local branch, remote branch), delete it once its
delay since the merge has passed.

Skips, and reports for a person to look at:
- worktrees and local branches with commits that never made it into the PR
- worktrees with uncommitted or untracked files (ignored files don't count)
- locked worktrees (an agent is probably using them)
- worktrees bind-mounted by a docker container that isn't part of a compose
  project (compose projects are taken down first, otherwise they keep running
  against an empty directory)
- local branches still checked out in a worktree
- remote branches that moved after the merge
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from .duration import format_duration

DELETED = "deleted"
WOULD_DELETE = "would delete"
WAITING = "waiting"
SKIP = "skip"

WORKTREE = "worktree"
LOCAL = "local branch"
REMOTE = "remote branch"


@dataclass(frozen=True)
class Policy:
    """How long after the merge to delete each kind; None leaves that kind alone."""

    worktree: timedelta | None = None
    local: timedelta | None = None
    remote: timedelta | None = None


@dataclass(frozen=True)
class Outcome:
    status: str
    kind: str
    branch: str
    detail: str = ""


class RepoError(Exception):
    """The repo can't be checked (missing, not git, gh can't read it)."""


class NoRemote(Exception):
    """The repo has no remote, so it has no PRs."""


def _run(args: list[str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(args, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, text=True)


def _out(args: list[str], cwd: Path) -> str | None:
    p = _run(args, cwd)
    return p.stdout.strip() if p.returncode == 0 else None


# --- git and GitHub lookups ---------------------------------------------------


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


_GITHUB_URL = re.compile(
    r"^(?:https?://(?:[^@/]+@)?|ssh://(?:[^@/]+@)?|[^@/:]+@)github\.com[:/]([^/]+)/([^/]+?)(?:\.git)?/?$"
)
_BATCH = 50  # branches per GraphQL query


def github_repo(repo: Path) -> tuple[str, str]:
    """owner and name of the repo's GitHub remote: origin, else the first remote.
    Reads the configured URL, not one rewritten by url.*.insteadOf."""
    remotes = (_out(["git", "remote"], repo) or "").split()
    if not remotes:
        raise NoRemote(f"{repo} has no remote")
    remote = "origin" if "origin" in remotes else remotes[0]
    url = _out(["git", "config", f"remote.{remote}.url"], repo) or ""
    m = _GITHUB_URL.match(url)
    if not m:
        raise RepoError(f"remote {remote} isn't on GitHub ({url})")
    return m.group(1), m.group(2)


def latest_prs(repo: Path, owner: str, name: str, branches: list[str]) -> tuple[str, dict[str, MergedPR]]:
    """The default branch, and for each branch whose latest PR was merged, that
    PR. Only the latest PR for a head branch counts, so a branch reused for a
    newer, open PR isn't touched. One gh call per 50 branches."""
    default = ""
    merged: dict[str, MergedPR] = {}
    for start in range(0, len(branches), _BATCH):
        chunk = branches[start:start + _BATCH]
        decls = "".join(f", $b{i}: String!" for i in range(len(chunk)))
        fields = " ".join(
            f"b{i}: pullRequests(headRefName: $b{i}, first: 1, orderBy: {{field: CREATED_AT, direction: DESC}})"
            " { nodes { number state headRefOid mergedAt } }"
            for i in range(len(chunk))
        )
        query = (
            f"query($owner: String!, $name: String!{decls}) "
            f"{{ repository(owner: $owner, name: $name) {{ defaultBranchRef {{ name }} {fields} }} }}"
        )
        # -f, not -F: -F would turn a branch named "123" or "true" into a number or boolean.
        args = ["gh", "api", "graphql", "-f", f"query={query}", "-f", f"owner={owner}", "-f", f"name={name}"]
        for i, br in enumerate(chunk):
            args += ["-f", f"b{i}={br}"]
        p = _run(args, repo)
        if p.returncode != 0:
            err = (p.stderr.strip().splitlines() or ["no output"])[0]
            raise RepoError(f"gh couldn't read {owner}/{name}: {err}")
        data = (json.loads(p.stdout).get("data") or {}).get("repository")
        if not data:
            raise RepoError(f"gh couldn't read {owner}/{name}")
        default = default or ((data.get("defaultBranchRef") or {}).get("name") or "")
        for i, br in enumerate(chunk):
            nodes = (data.get(f"b{i}") or {}).get("nodes") or []
            pr = nodes[0] if nodes else None
            if pr and pr.get("state") == "MERGED" and pr.get("mergedAt"):
                merged[br] = MergedPR(pr["number"], pr["headRefOid"], datetime.fromisoformat(pr["mergedAt"]))
    return default, merged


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


# --- the clean-up ---------------------------------------------------------------


def clean_repo(repo: Path, policy: Policy, now: datetime, dry_run: bool = False) -> list[Outcome]:
    if not repo.is_dir():
        raise RepoError(f"{repo} doesn't exist")
    if _out(["git", "rev-parse", "--git-dir"], repo) is None:
        raise RepoError(f"{repo} isn't a git repository")
    owner, name = github_repo(repo)

    trees = list_worktrees(repo)
    main_wt = trees[0].path
    current = _out(["git", "branch", "--show-current"], main_wt) or ""
    branches = (_out(["git", "for-each-ref", "--format=%(refname:short)", "refs/heads"], main_wt) or "").splitlines()

    # Decide locally whether there's anything to ask GitHub about: most repos
    # have nothing but their default branch most of the time.
    candidates = [b for b in branches if b != current and b not in _likely_defaults(main_wt)]
    if not candidates:
        return []

    default, merged = latest_prs(main_wt, owner, name, candidates)
    cleaner = _Cleaner(main_wt, trees, policy, now, dry_run)
    outcomes: list[Outcome] = []
    for br in candidates:
        pr = merged.get(br)
        if br != default and pr is not None:
            outcomes += cleaner.clean_branch(br, pr)

    if not dry_run:
        _run(["git", "worktree", "prune"], main_wt)
    return outcomes


def _likely_defaults(repo: Path) -> set[str]:
    head = _out(["git", "symbolic-ref", "--short", "refs/remotes/origin/HEAD"], repo)
    return {head.split("/", 1)[1]} if head and "/" in head else {"master", "main"}


@dataclass
class _Cleaner:
    main_wt: Path
    trees: list[Worktree]
    policy: Policy
    now: datetime
    dry_run: bool
    _remote_heads: dict[str, dict[str, str]] = field(default_factory=dict)

    def remote_heads(self, remote: str) -> dict[str, str]:
        """branch -> sha on the remote, one ls-remote per remote."""
        if remote not in self._remote_heads:
            out = _out(["git", "ls-remote", "--heads", remote], self.main_wt) or ""
            heads = {}
            for line in out.splitlines():
                sha, _, ref = line.partition("\t")
                heads[ref.removeprefix("refs/heads/")] = sha
            self._remote_heads[remote] = heads
        return self._remote_heads[remote]

    def clean_branch(self, br: str, pr: MergedPR) -> list[Outcome]:
        age = self.now - pr.merged_at
        done = WOULD_DELETE if self.dry_run else DELETED
        merged_note = f"PR #{pr.number} merged {format_duration(age)} ago"
        out: list[Outcome] = []

        def due(delay: timedelta | None, kind: str) -> bool:
            if delay is None:
                return False
            if age >= delay:
                return True
            out.append(Outcome(WAITING, kind, br, f"{merged_note}; due in {format_duration(delay - age)}"))
            return False

        wt = next((t for t in self.trees if t.branch == br and t.path != self.main_wt), None)
        checked_out = wt is not None
        local_work = self._unmerged_commits(br, pr)

        # Worktree first: a local branch can't be deleted while it's checked out.
        if wt and due(self.policy.worktree, WORKTREE):
            reason = local_work or self._worktree_blocker(wt)
            stopped = None if reason else self._stop_compose(wt)
            if reason:
                out.append(Outcome(SKIP, WORKTREE, br, f"{reason}; {wt.path}"))
            elif stopped is None:
                out.append(Outcome(SKIP, WORKTREE, br, f"docker compose down failed; {wt.path}"))
            elif not self.dry_run and _run(["git", "worktree", "remove", "--force", str(wt.path)], self.main_wt).returncode:
                out.append(Outcome(SKIP, WORKTREE, br, f"git worktree remove failed; {wt.path}"))
            else:
                note = f"; stopped docker: {', '.join(stopped)}" if stopped else ""
                out.append(Outcome(done, WORKTREE, br, f"{wt.path}; {merged_note}{note}"))
                checked_out = False

        if due(self.policy.local, LOCAL):
            if local_work:
                out.append(Outcome(SKIP, LOCAL, br, local_work))
            elif checked_out:
                out.append(Outcome(SKIP, LOCAL, br, f"still checked out in {wt.path}"))
            elif not self.dry_run and _run(["git", "branch", "-D", "-q", br], self.main_wt).returncode:
                out.append(Outcome(SKIP, LOCAL, br, "git branch -D failed"))
            else:
                out.append(Outcome(done, LOCAL, br, merged_note))

        if self.policy.remote is not None:
            remote = _out(["git", "config", f"branch.{br}.remote"], self.main_wt) or "origin"
            merge_ref = _out(["git", "config", f"branch.{br}.merge"], self.main_wt) or ""
            rbr = merge_ref.removeprefix("refs/heads/") or br
            rsha = self.remote_heads(remote).get(rbr)
            if rsha and due(self.policy.remote, REMOTE):
                if rsha != pr.head_oid:
                    out.append(Outcome(SKIP, REMOTE, br, f"{remote}/{rbr} has commits pushed after the merge"))
                elif not self.dry_run and _run(["git", "push", "--quiet", remote, "--delete", rbr], self.main_wt).returncode:
                    out.append(Outcome(SKIP, REMOTE, br, f"git push --delete {remote} {rbr} failed"))
                else:
                    out.append(Outcome(done, REMOTE, br, f"{remote}/{rbr}; {merged_note}"))
        return out

    def _unmerged_commits(self, br: str, pr: MergedPR) -> str:
        """A reason to keep the local side, if the branch has commits the PR didn't merge."""
        tip = _out(["git", "rev-parse", f"refs/heads/{br}"], self.main_wt)
        if tip == pr.head_oid:
            return ""
        if _run(["git", "cat-file", "-e", f"{pr.head_oid}^{{commit}}"], self.main_wt).returncode:
            # Someone else added commits before the merge; GitHub keeps them under the PR's ref.
            remote = _out(["git", "config", f"branch.{br}.remote"], self.main_wt) or "origin"
            _run(["git", "fetch", "--quiet", remote, f"refs/pull/{pr.number}/head"], self.main_wt)
        if tip and _run(["git", "merge-base", "--is-ancestor", tip, pr.head_oid], self.main_wt).returncode == 0:
            return ""
        return f"has commits that aren't in merged PR #{pr.number}"

    def _worktree_blocker(self, wt: Worktree) -> str:
        if wt.locked:
            return "worktree is locked, probably in use"
        if not wt.path.is_dir():
            return ""
        status = _out(["git", "status", "--porcelain"], wt.path)
        if status is None or status:
            return "uncommitted changes"
        _, loose = containers_using(wt.path)
        if loose:
            return f"docker container {', '.join(sorted(loose))} mounts it; remove that first"
        return ""

    def _stop_compose(self, wt: Worktree) -> list[str] | None:
        """Take down compose projects that mount the worktree. None if one fails."""
        if not wt.path.is_dir():
            return []
        projects, _ = containers_using(wt.path)
        for proj in sorted(projects):
            if not self.dry_run and _run(["docker", "compose", "-p", proj, "down"], self.main_wt).returncode:
                return None
        return sorted(projects)
