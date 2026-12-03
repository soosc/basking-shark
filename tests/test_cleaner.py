from datetime import datetime, timedelta, timezone

import pytest

from basking_shark.cleaner import CLEANED, SKIP, WAITING, WOULD_CLEAN, NoRemote, RepoError, clean_repo
from basking_shark.config import RepoConfig

from .conftest import git

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
WEEK = timedelta(days=7)
EIGHT_DAYS_AGO = "2026-11-24T12:00:00Z"
TWO_DAYS_AGO = "2026-11-30T12:00:00Z"


def run(sandbox, delay=WEEK, dry_run=False):
    return {o.branch: o for o in clean_repo(RepoConfig(sandbox.repo, delay), NOW, dry_run=dry_run)}


def test_cleans_branch_merged_longer_ago_than_the_delay(sandbox):
    wt = sandbox.branch("done")
    sandbox.merged("done", EIGHT_DAYS_AGO, number=12)

    out = run(sandbox)

    assert out["done"].status == CLEANED
    assert "PR #12" in out["done"].detail and "origin/done" in out["done"].detail
    assert not wt.exists()
    assert "done" not in sandbox.local_branches()
    assert "done" not in sandbox.remote_branches()


def test_waits_until_the_delay_has_passed(sandbox):
    wt = sandbox.branch("recent")
    sandbox.merged("recent", TWO_DAYS_AGO)

    out = run(sandbox)

    assert out["recent"].status == WAITING
    assert "cleans in 5d" in out["recent"].detail
    assert wt.exists() and "recent" in sandbox.local_branches()


def test_delay_is_configurable(sandbox):
    sandbox.branch("recent")
    sandbox.merged("recent", TWO_DAYS_AGO)

    assert run(sandbox, delay=timedelta(days=1))["recent"].status == CLEANED


def test_zero_delay_cleans_immediately(sandbox):
    sandbox.branch("now")
    sandbox.merged("now", NOW.isoformat())

    assert run(sandbox, delay=timedelta(0))["now"].status == CLEANED


def test_ignores_branches_without_a_merged_pr(sandbox):
    sandbox.branch("open-work")
    sandbox.prs["closed"] = {"number": 3, "state": "CLOSED", "headRefOid": "x", "mergedAt": None}
    sandbox.branch("closed")
    sandbox.save()

    assert run(sandbox) == {}
    assert {"open-work", "closed"} <= sandbox.local_branches()


def test_branch_without_worktree(sandbox):
    sandbox.branch("plain", worktree=False)
    sandbox.merged("plain", EIGHT_DAYS_AGO)

    assert run(sandbox)["plain"].status == CLEANED
    assert "plain" not in sandbox.local_branches()


def test_dry_run_changes_nothing(sandbox):
    wt = sandbox.branch("done")
    sandbox.merged("done", EIGHT_DAYS_AGO)

    assert run(sandbox, dry_run=True)["done"].status == WOULD_CLEAN
    assert wt.exists() and "done" in sandbox.local_branches() and "done" in sandbox.remote_branches()


def test_skips_uncommitted_changes(sandbox):
    wt = sandbox.branch("dirty")
    sandbox.merged("dirty", EIGHT_DAYS_AGO)
    (wt / "scratch.txt").write_text("not committed")

    out = run(sandbox)

    assert out["dirty"].status == SKIP and "uncommitted" in out["dirty"].detail
    assert wt.exists()


def test_ignored_files_do_not_block(sandbox):
    wt = sandbox.branch("ignored")
    sandbox.merged("ignored", EIGHT_DAYS_AGO)
    (sandbox.root / "excludes").write_text(".env\n")
    git("config", "core.excludesFile", str(sandbox.root / "excludes"), cwd=sandbox.repo)
    (wt / ".env").write_text("SECRET=1")

    assert run(sandbox)["ignored"].status == CLEANED
    assert not wt.exists()


def test_skips_commits_not_in_the_pr(sandbox):
    wt = sandbox.branch("more")
    sandbox.merged("more", EIGHT_DAYS_AGO)
    sandbox.commit(wt, "later.txt", "after the merge")

    out = run(sandbox)

    assert out["more"].status == SKIP and "aren't in merged PR" in out["more"].detail
    assert wt.exists()


def test_skips_locked_worktree(sandbox):
    wt = sandbox.branch("busy")
    sandbox.merged("busy", EIGHT_DAYS_AGO)
    git("worktree", "lock", str(wt), cwd=sandbox.repo)

    out = run(sandbox)

    assert out["busy"].status == SKIP and "locked" in out["busy"].detail


def test_leaves_remote_branch_that_moved(sandbox):
    wt = sandbox.branch("moved")
    sandbox.merged("moved", EIGHT_DAYS_AGO)
    other = sandbox.root / "other"
    git("clone", "-q", "-b", "moved", str(sandbox.origin), str(other), cwd=sandbox.root)
    git("config", "user.email", "o@example.com", cwd=other)
    git("config", "user.name", "Other", cwd=other)
    sandbox.commit(other, "theirs.txt", "someone else")
    git("push", "-q", "origin", "moved", cwd=other)

    out = run(sandbox)

    assert out["moved"].status == CLEANED and "has new commits; left it" in out["moved"].detail
    assert not wt.exists() and "moved" in sandbox.remote_branches()


def test_remote_branch_already_deleted(sandbox):
    sandbox.branch("gone")
    sandbox.merged("gone", EIGHT_DAYS_AGO)
    git("push", "-q", "origin", "--delete", "gone", cwd=sandbox.repo)

    out = run(sandbox)

    assert out["gone"].status == CLEANED and "origin/" not in out["gone"].detail


def test_never_touches_default_or_current_branch(sandbox):
    sandbox.merged("master", EIGHT_DAYS_AGO)
    git("checkout", "-q", "-b", "checked-out", cwd=sandbox.repo)
    sandbox.merged("checked-out", EIGHT_DAYS_AGO)

    assert run(sandbox) == {}


def test_stops_compose_project_mounting_the_worktree(sandbox):
    wt = sandbox.branch("dockerized")
    sandbox.merged("dockerized", EIGHT_DAYS_AGO)
    sandbox.containers = [
        {
            "Id": "abc",
            "Name": "/dockerized-web-1",
            "Config": {"Labels": {"com.docker.compose.project": "dockerized"}},
            "Mounts": [{"Type": "bind", "Source": str(wt / "app")}],
        }
    ]
    sandbox.save()

    out = run(sandbox)

    assert out["dockerized"].status == CLEANED and "stopped docker: dockerized" in out["dockerized"].detail
    assert (sandbox.root / "docker.json.log").read_text().strip() == "compose -p dockerized down"


def test_skips_standalone_container_mounting_the_worktree(sandbox):
    wt = sandbox.branch("loose")
    sandbox.merged("loose", EIGHT_DAYS_AGO)
    sandbox.containers = [
        {"Id": "def", "Name": "/hand-made", "Config": {"Labels": {}}, "Mounts": [{"Type": "bind", "Source": str(wt)}]}
    ]
    sandbox.save()

    out = run(sandbox)

    assert out["loose"].status == SKIP and "hand-made" in out["loose"].detail
    assert wt.exists()


def test_container_mounting_a_sibling_path_is_ignored(sandbox):
    wt = sandbox.branch("sib")
    sandbox.merged("sib", EIGHT_DAYS_AGO)
    sandbox.containers = [
        {"Id": "ghi", "Name": "/x", "Config": {"Labels": {}}, "Mounts": [{"Type": "bind", "Source": f"{wt}-other"}]}
    ]
    sandbox.save()

    assert run(sandbox)["sib"].status == CLEANED


def test_missing_repo(tmp_path):
    with pytest.raises(RepoError):
        clean_repo(RepoConfig(tmp_path / "nope", WEEK), NOW)


def test_repo_without_remote(sandbox):
    git("remote", "remove", "origin", cwd=sandbox.repo)
    with pytest.raises(NoRemote):
        clean_repo(RepoConfig(sandbox.repo, WEEK), NOW)
