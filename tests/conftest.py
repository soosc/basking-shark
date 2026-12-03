"""Fixtures: a real git checkout with a local bare "origin", plus fake gh and
docker on PATH that answer from JSON files the test writes."""

from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path

import pytest

FAKE_GH = r"""#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
prs = json.load(open(os.environ["FAKE_GH_PRS"]))
open(os.environ["FAKE_GH_PRS"] + ".calls", "a").write(" ".join(args[:2]) + "\n")
if args[:2] == ["api", "graphql"]:
    fields = dict(a.split("=", 1) for a in args[3::2])
    repo = {"defaultBranchRef": {"name": "master"}}
    for key, branch in fields.items():
        if key.startswith("b") and key[1:].isdigit():
            pr = prs.get(branch)
            repo[key] = {"nodes": [pr] if pr else []}
    print(json.dumps({"data": {"repository": repo}})); sys.exit(0)
print("fake gh: unexpected " + " ".join(args), file=sys.stderr); sys.exit(2)
"""

FAKE_DOCKER = r"""#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
containers = json.load(open(os.environ["FAKE_DOCKER"]))
log = os.environ["FAKE_DOCKER"] + ".log"
if args[:2] == ["ps", "-aq"]:
    print("\n".join(c["Id"] for c in containers)); sys.exit(0)
if args[:1] == ["inspect"]:
    print(json.dumps([c for c in containers if c["Id"] in args[1:]])); sys.exit(0)
if args[:2] == ["compose", "-p"]:
    open(log, "a").write(" ".join(args) + "\n"); sys.exit(0)
sys.exit(2)
"""


def git(*args: str, cwd: Path) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def _script(path: Path, body: str) -> None:
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


class Sandbox:
    def __init__(self, root: Path):
        self.root = root
        self.origin = root / "origin.git"
        self.repo = root / "repo"
        self.prs_file = root / "prs.json"
        self.docker_file = root / "docker.json"
        self.prs: dict[str, dict] = {}
        self.containers: list[dict] = []
        self.save()

        git("init", "-q", "--bare", "-b", "master", str(self.origin), cwd=root)
        git("init", "-q", "-b", "master", str(self.repo), cwd=root)
        for k, v in (("user.name", "Test"), ("user.email", "test@example.com"), ("commit.gpgsign", "false")):
            git("config", k, v, cwd=self.repo)
        # A GitHub-looking URL (that's what basking-shark reads) that git rewrites to the bare repo.
        git("remote", "add", "origin", "https://github.com/test/repo.git", cwd=self.repo)
        git("config", f"url.{self.origin}.insteadOf", "https://github.com/test/repo.git", cwd=self.repo)
        self.commit(self.repo, "README", "hello")
        git("push", "-q", "-u", "origin", "master", cwd=self.repo)

    def save(self) -> None:
        self.prs_file.write_text(json.dumps(self.prs))
        self.docker_file.write_text(json.dumps(self.containers))

    def commit(self, where: Path, name: str, text: str) -> str:
        (where / name).write_text(text)
        git("add", name, cwd=where)
        git("commit", "-q", "-m", f"add {name}", cwd=where)
        return git("rev-parse", "HEAD", cwd=where)

    def branch(self, name: str, worktree: bool = True, push: bool = True) -> Path:
        """A pushed branch with one commit, in its own worktree (or not)."""
        if worktree:
            path = self.repo / ".claude" / "worktrees" / name
            git("worktree", "add", "-q", "-b", name, str(path), "master", cwd=self.repo)
        else:
            git("branch", name, "master", cwd=self.repo)
            path = self.root / f"tmp-{name}"
            git("worktree", "add", "-q", str(path), name, cwd=self.repo)
        self.commit(path, f"{name}.txt", name)
        if push:
            git("push", "-q", "-u", "origin", name, cwd=path)
        if not worktree:
            git("worktree", "remove", str(path), cwd=self.repo)
        return path

    def merged(self, branch: str, merged_at: str, number: int = 1, oid: str | None = None) -> None:
        oid = oid or git("rev-parse", f"refs/heads/{branch}", cwd=self.repo)
        self.prs[branch] = {"number": number, "state": "MERGED", "headRefOid": oid, "mergedAt": merged_at}
        self.save()

    def closed(self, branch: str, closed_at: str, number: int = 1, oid: str | None = None) -> None:
        oid = oid or git("rev-parse", f"refs/heads/{branch}", cwd=self.repo)
        self.prs[branch] = {"number": number, "state": "CLOSED", "headRefOid": oid, "title": f"try {branch}",
                            "mergedAt": None, "closedAt": closed_at}
        self.save()

    def opened(self, branch: str, number: int = 1) -> None:
        oid = git("rev-parse", f"refs/heads/{branch}", cwd=self.repo)
        self.prs[branch] = {"number": number, "state": "OPEN", "headRefOid": oid, "mergedAt": None, "closedAt": None}
        self.save()

    def age_worktree(self, path: Path, days: float) -> None:
        """Make the worktree look like it was added days ago."""
        gitdir = Path(git("rev-parse", "--absolute-git-dir", cwd=path))
        t = (gitdir / "commondir").stat().st_mtime - days * 86400
        os.utime(gitdir / "commondir", (t, t))

    def gh_calls(self) -> int:
        calls = self.root / "prs.json.calls"
        return len(calls.read_text().splitlines()) if calls.exists() else 0

    def local_branches(self) -> set[str]:
        return set(git("for-each-ref", "--format=%(refname:short)", "refs/heads", cwd=self.repo).split())

    def remote_branches(self) -> set[str]:
        return set(git("for-each-ref", "--format=%(refname:short)", "refs/heads", cwd=self.origin).split())


@pytest.fixture
def sandbox(tmp_path, monkeypatch) -> Sandbox:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _script(bin_dir / "gh", FAKE_GH)
    _script(bin_dir / "docker", FAKE_DOCKER)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_GH_PRS", str(tmp_path / "prs.json"))
    monkeypatch.setenv("FAKE_DOCKER", str(tmp_path / "docker.json"))
    for var in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    return Sandbox(tmp_path)
