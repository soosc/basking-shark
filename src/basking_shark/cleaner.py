"""One repo: look at each local branch's latest PR and act on what was asked for.

- merged PRs: delete the worktree, local branch and/or remote branch once each
  kind's delay since the merge has passed
- PRs closed without merging (opt-in): delete all three once the delay since
  the close has passed, but only when everything local was pushed to the PR,
  which GitHub keeps under refs/pull/<n>/head, so the work can be fetched back
- branches with no PR (opt-in): list those with no commit for a while; never
  deleted, because their commits may exist nowhere else
- old worktrees with uncommitted changes (opt-in): ask Claude what the work
  was and what to do with it; report only

Skips, and reports for a person to look at:
- worktrees and local branches with commits that aren't in the PR
- worktrees with uncommitted or untracked files (ignored files don't count)
- locked worktrees (an agent is probably using them)
- worktrees bind-mounted by a docker container that isn't part of a compose
  project (compose projects are taken down first, otherwise they keep running
  against an empty directory)
- local branches still checked out in a worktree
- remote branches with commits pushed after the PR's last commit
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from .duration import format_duration

DELETED = "deleted"
WOULD_DELETE = "would delete"
WAITING = "waiting"
SKIP = "skip"
STALE = "stale"
REVIEW = "review"

WORKTREE = "worktree"
LOCAL = "local branch"
REMOTE = "remote branch"
BRANCH = "branch"


@dataclass(frozen=True)
class Policy:
    """What to act on, each with how long to wait; None leaves it alone."""

    worktree: timedelta | None = None  # merged PRs
    local: timedelta | None = None  # merged PRs
    remote: timedelta | None = None  # merged PRs
    closed: timedelta | None = None  # PRs closed without merging: all three kinds
    stale: timedelta | None = None  # branches with no PR: list only
    review: timedelta | None = None  # worktrees with uncommitted changes: ask Claude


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
class PR:
    number: int
    state: str  # OPEN, CLOSED or MERGED
    head_oid: str
    title: str = ""
    merged_at: datetime | None = None
    closed_at: datetime | None = None


def _time(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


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


def latest_prs(repo: Path, owner: str, name: str, branches: list[str]) -> tuple[str, dict[str, PR]]:
    """The default branch, and each branch's latest PR (branches without one are
    left out). Only the latest PR for a head branch counts, so a branch reused
    for a newer, open PR is treated as open. One gh call per 50 branches."""
    default = ""
    prs: dict[str, PR] = {}
    for start in range(0, len(branches), _BATCH):
        chunk = branches[start:start + _BATCH]
        decls = "".join(f", $b{i}: String!" for i in range(len(chunk)))
        fields = " ".join(
            f"b{i}: pullRequests(headRefName: $b{i}, first: 1, orderBy: {{field: CREATED_AT, direction: DESC}})"
            " { nodes { number state headRefOid title mergedAt closedAt } }"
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
            if nodes:
                n = nodes[0]
                prs[br] = PR(
                    n["number"], n["state"], n["headRefOid"], n.get("title") or "",
                    _time(n.get("mergedAt")), _time(n.get("closedAt")),
                )
    return default, prs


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


def worktree_created(wt: Path) -> datetime | None:
    """When the worktree was added: git writes <gitdir>/commondir once, at `git
    worktree add`, and never touches it again."""
    gitdir = _out(["git", "rev-parse", "--absolute-git-dir"], wt)
    if not gitdir:
        return None
    try:
        return datetime.fromtimestamp((Path(gitdir) / "commondir").stat().st_mtime, timezone.utc)
    except OSError:
        return None


# --- the clean-up ---------------------------------------------------------------

Reviewer = Callable[..., str]


def clean_repo(
    repo: Path,
    policy: Policy,
    now: datetime,
    dry_run: bool = False,
    reviewer: Reviewer | None = None,
) -> list[Outcome]:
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

    default, prs = latest_prs(main_wt, owner, name, candidates)
    cleaner = _Cleaner(main_wt, trees, policy, now, dry_run)
    outcomes: list[Outcome] = []
    for br in candidates:
        if br == default:
            continue
        pr = prs.get(br)
        if pr and pr.state == "MERGED" and pr.merged_at:
            merged = Policy(worktree=policy.worktree, local=policy.local, remote=policy.remote)
            outcomes += cleaner.clean_branch(br, pr, merged, pr.merged_at, "merged")
        elif pr and pr.state == "CLOSED" and pr.closed_at and policy.closed is not None:
            closed = Policy(worktree=policy.closed, local=policy.closed, remote=policy.closed)
            outcomes += cleaner.clean_branch(br, pr, closed, pr.closed_at, "closed without merging")
        elif pr is None and policy.stale is not None:
            outcomes += cleaner.stale(br)

    if policy.review is not None:
        if reviewer is None:
            from .review import review_worktree as reviewer
        outcomes += cleaner.review(default, prs, reviewer)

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
    _removed: set[Path] = field(default_factory=set)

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

    def _remote_of(self, br: str) -> tuple[str, str]:
        remote = _out(["git", "config", f"branch.{br}.remote"], self.main_wt) or "origin"
        merge_ref = _out(["git", "config", f"branch.{br}.merge"], self.main_wt) or ""
        return remote, merge_ref.removeprefix("refs/heads/") or br

    def _worktree_of(self, br: str) -> Worktree | None:
        return next((t for t in self.trees if t.branch == br and t.path != self.main_wt), None)

    def clean_branch(self, br: str, pr: PR, delays: Policy, ended_at: datetime, how: str) -> list[Outcome]:
        age = self.now - ended_at
        done = WOULD_DELETE if self.dry_run else DELETED
        note = f"PR #{pr.number} {how} {format_duration(age)} ago"
        remote, rbr = self._remote_of(br)
        if pr.state == "CLOSED":
            note += f"; to get it back: git fetch {remote} pull/{pr.number}/head:{br}"
        out: list[Outcome] = []

        def due(delay: timedelta | None, kind: str) -> bool:
            if delay is None:
                return False
            if age >= delay:
                return True
            out.append(Outcome(WAITING, kind, br, f"PR #{pr.number} {how} {format_duration(age)} ago; due in {format_duration(delay - age)}"))
            return False

        wt = self._worktree_of(br)
        checked_out = wt is not None
        local_work = self._unpushed_commits(br, pr)

        # Worktree first: a local branch can't be deleted while it's checked out.
        if wt and due(delays.worktree, WORKTREE):
            reason = local_work or self._worktree_blocker(wt)
            stopped = None if reason else self._stop_compose(wt)
            if reason:
                out.append(Outcome(SKIP, WORKTREE, br, f"{reason}; {wt.path}"))
            elif stopped is None:
                out.append(Outcome(SKIP, WORKTREE, br, f"docker compose down failed; {wt.path}"))
            elif not self.dry_run and _run(["git", "worktree", "remove", "--force", str(wt.path)], self.main_wt).returncode:
                out.append(Outcome(SKIP, WORKTREE, br, f"git worktree remove failed; {wt.path}"))
            else:
                extra = f"; stopped docker: {', '.join(stopped)}" if stopped else ""
                out.append(Outcome(done, WORKTREE, br, f"{wt.path}; {note}{extra}"))
                self._removed.add(wt.path)
                checked_out = False

        if due(delays.local, LOCAL):
            if local_work:
                out.append(Outcome(SKIP, LOCAL, br, local_work))
            elif checked_out:
                out.append(Outcome(SKIP, LOCAL, br, f"still checked out in {wt.path}"))
            elif not self.dry_run and _run(["git", "branch", "-D", "-q", br], self.main_wt).returncode:
                out.append(Outcome(SKIP, LOCAL, br, "git branch -D failed"))
            else:
                out.append(Outcome(done, LOCAL, br, note))

        if delays.remote is not None:
            rsha = self.remote_heads(remote).get(rbr)
            if rsha and due(delays.remote, REMOTE):
                if rsha != pr.head_oid:
                    out.append(Outcome(SKIP, REMOTE, br, f"{remote}/{rbr} has commits pushed after PR #{pr.number}'s last commit"))
                elif not self.dry_run and _run(["git", "push", "--quiet", remote, "--delete", rbr], self.main_wt).returncode:
                    out.append(Outcome(SKIP, REMOTE, br, f"git push --delete {remote} {rbr} failed"))
                else:
                    out.append(Outcome(done, REMOTE, br, f"{remote}/{rbr}; {note}"))
        return out

    def stale(self, br: str) -> list[Outcome]:
        """A branch with no PR, listed if it hasn't had a commit for policy.stale."""
        ts = _out(["git", "log", "-1", "--format=%ct", f"refs/heads/{br}"], self.main_wt)
        if not ts:
            return []
        idle = self.now - datetime.fromtimestamp(int(ts), timezone.utc)
        if idle < self.policy.stale:
            return []
        remote, rbr = self._remote_of(br)
        rsha = self.remote_heads(remote).get(rbr)
        tip = _out(["git", "rev-parse", f"refs/heads/{br}"], self.main_wt)
        if not rsha:
            where = "local only"
        elif rsha == tip:
            where = f"same as {remote}/{rbr}"
        else:
            where = f"differs from {remote}/{rbr}"
        parts = [f"no PR; last commit {format_duration(idle)} ago", where]
        wt = self._worktree_of(br)
        if wt:
            dirty = _out(["git", "status", "--porcelain"], wt.path) if wt.path.is_dir() else ""
            parts.append(f"worktree {wt.path}" + (" with uncommitted changes" if dirty else ""))
        return [Outcome(STALE, BRANCH, br, "; ".join(parts))]

    def review(self, default: str, prs: dict[str, PR], reviewer: Reviewer) -> list[Outcome]:
        """Worktrees older than policy.review that still have uncommitted changes."""
        out = []
        for wt in self.trees[1:]:
            if wt.path in self._removed or not wt.path.is_dir():
                continue
            status = _out(["git", "status", "--porcelain"], wt.path)
            if not status:
                continue
            created = worktree_created(wt.path)
            if created is None or self.now - created < self.policy.review:
                continue
            branch = wt.branch or "(detached)"
            try:
                summary = reviewer(
                    worktree=wt.path, branch=branch, main_wt=self.main_wt, default=default,
                    pr=prs.get(wt.branch or ""), created=created, now=self.now,
                )
            except Exception as e:  # a failed review shouldn't stop the rest
                summary = f"couldn't review: {e}"
            age = format_duration(self.now - created)
            out.append(Outcome(REVIEW, WORKTREE, branch, f"{wt.path}; created {age} ago\n{summary.strip()}"))
        return out

    def _unpushed_commits(self, br: str, pr: PR) -> str:
        """A reason to keep the local side, if the branch has commits the PR
        doesn't have (for a merged PR: commits that weren't merged)."""
        tip = _out(["git", "rev-parse", f"refs/heads/{br}"], self.main_wt)
        if tip == pr.head_oid:
            return ""
        if _run(["git", "cat-file", "-e", f"{pr.head_oid}^{{commit}}"], self.main_wt).returncode:
            # Commits someone else pushed to the PR; GitHub keeps them under the PR's ref.
            remote, _ = self._remote_of(br)
            _run(["git", "fetch", "--quiet", remote, f"refs/pull/{pr.number}/head"], self.main_wt)
        if tip and _run(["git", "merge-base", "--is-ancestor", tip, pr.head_oid], self.main_wt).returncode == 0:
            return ""
        if pr.state == "MERGED":
            return f"has commits that aren't in merged PR #{pr.number}"
        return f"has commits that were never pushed to PR #{pr.number}"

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
