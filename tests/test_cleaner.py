from datetime import datetime, timedelta, timezone

import pytest

from basking_shark.cleaner import (
    DELETED,
    LOCAL,
    REMOTE,
    SKIP,
    WAITING,
    WORKTREE,
    WOULD_DELETE,
    NoRemote,
    Policy,
    RepoError,
    clean_repo,
    github_repo,
)

from .conftest import git

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
DAY = timedelta(days=1)
WEEK = timedelta(days=7)
EIGHT_DAYS_AGO = "2026-11-24T12:00:00Z"
TWO_DAYS_AGO = "2026-11-30T12:00:00Z"
ALL_WEEK = Policy(worktree=WEEK, local=WEEK, remote=WEEK)


def run(sandbox, policy=ALL_WEEK, dry_run=False):
    """{(kind, branch): outcome}"""
    return {(o.kind, o.branch): o for o in clean_repo(sandbox.repo, policy, NOW, dry_run=dry_run)}


def statuses(out):
    return {key: o.status for key, o in out.items()}


def test_deletes_all_three_once_due(sandbox):
    wt = sandbox.branch("done")
    sandbox.merged("done", EIGHT_DAYS_AGO, number=12)

    out = run(sandbox)

    assert statuses(out) == {(WORKTREE, "done"): DELETED, (LOCAL, "done"): DELETED, (REMOTE, "done"): DELETED}
    assert "PR #12 merged 8d ago" in out[(LOCAL, "done")].detail
    assert not wt.exists()
    assert "done" not in sandbox.local_branches()
    assert "done" not in sandbox.remote_branches()


def test_waits_until_due(sandbox):
    wt = sandbox.branch("recent")
    sandbox.merged("recent", TWO_DAYS_AGO)

    out = run(sandbox)

    assert set(statuses(out).values()) == {WAITING}
    assert "due in 5d" in out[(WORKTREE, "recent")].detail
    assert wt.exists() and "recent" in sandbox.local_branches() and "recent" in sandbox.remote_branches()


def test_each_kind_has_its_own_delay(sandbox):
    wt = sandbox.branch("mixed")
    sandbox.merged("mixed", TWO_DAYS_AGO)

    out = run(sandbox, Policy(worktree=DAY, local=DAY, remote=WEEK))

    assert statuses(out) == {(WORKTREE, "mixed"): DELETED, (LOCAL, "mixed"): DELETED, (REMOTE, "mixed"): WAITING}
    assert not wt.exists() and "mixed" not in sandbox.local_branches() and "mixed" in sandbox.remote_branches()


def test_kinds_left_out_are_never_touched(sandbox):
    wt = sandbox.branch("only-wt")
    sandbox.merged("only-wt", EIGHT_DAYS_AGO)

    out = run(sandbox, Policy(worktree=DAY))

    assert statuses(out) == {(WORKTREE, "only-wt"): DELETED}
    assert not wt.exists()
    assert "only-wt" in sandbox.local_branches() and "only-wt" in sandbox.remote_branches()


def test_remote_only(sandbox):
    wt = sandbox.branch("only-remote")
    sandbox.merged("only-remote", EIGHT_DAYS_AGO)

    out = run(sandbox, Policy(remote=DAY))

    assert statuses(out) == {(REMOTE, "only-remote"): DELETED}
    assert wt.exists() and "only-remote" not in sandbox.remote_branches()


def test_local_branch_kept_while_its_worktree_stays(sandbox):
    wt = sandbox.branch("in-use")
    sandbox.merged("in-use", EIGHT_DAYS_AGO)

    out = run(sandbox, Policy(worktree=timedelta(days=30), local=DAY))

    assert out[(WORKTREE, "in-use")].status == WAITING
    assert out[(LOCAL, "in-use")].status == SKIP and "still checked out" in out[(LOCAL, "in-use")].detail
    assert wt.exists() and "in-use" in sandbox.local_branches()


def test_zero_delay(sandbox):
    sandbox.branch("now")
    sandbox.merged("now", NOW.isoformat())

    assert set(statuses(run(sandbox, Policy(worktree=timedelta(0)))).values()) == {DELETED}


def test_ignores_branches_without_a_merged_pr(sandbox):
    sandbox.branch("open-work")
    sandbox.branch("closed")
    sandbox.prs["closed"] = {"number": 3, "state": "CLOSED", "headRefOid": "x", "mergedAt": None}
    sandbox.save()

    assert run(sandbox) == {}
    assert {"open-work", "closed"} <= sandbox.local_branches()


def test_branch_without_worktree(sandbox):
    sandbox.branch("plain", worktree=False)
    sandbox.merged("plain", EIGHT_DAYS_AGO)

    assert statuses(run(sandbox)) == {(LOCAL, "plain"): DELETED, (REMOTE, "plain"): DELETED}


def test_dry_run_changes_nothing(sandbox):
    wt = sandbox.branch("done")
    sandbox.merged("done", EIGHT_DAYS_AGO)

    out = run(sandbox, dry_run=True)

    assert set(statuses(out).values()) == {WOULD_DELETE}
    assert wt.exists() and "done" in sandbox.local_branches() and "done" in sandbox.remote_branches()


def test_skips_uncommitted_changes(sandbox):
    wt = sandbox.branch("dirty")
    sandbox.merged("dirty", EIGHT_DAYS_AGO)
    (wt / "scratch.txt").write_text("not committed")

    out = run(sandbox)

    assert out[(WORKTREE, "dirty")].status == SKIP and "uncommitted" in out[(WORKTREE, "dirty")].detail
    assert out[(LOCAL, "dirty")].status == SKIP
    assert out[(REMOTE, "dirty")].status == DELETED  # the remote side is the merged commit, so it's safe
    assert wt.exists() and "dirty" in sandbox.local_branches()


def test_ignored_files_do_not_block(sandbox):
    wt = sandbox.branch("ignored")
    sandbox.merged("ignored", EIGHT_DAYS_AGO)
    (sandbox.root / "excludes").write_text(".env\n")
    git("config", "core.excludesFile", str(sandbox.root / "excludes"), cwd=sandbox.repo)
    (wt / ".env").write_text("SECRET=1")

    assert run(sandbox)[(WORKTREE, "ignored")].status == DELETED
    assert not wt.exists()


def test_skips_commits_not_in_the_pr(sandbox):
    wt = sandbox.branch("more")
    sandbox.merged("more", EIGHT_DAYS_AGO)
    sandbox.commit(wt, "later.txt", "after the merge")

    out = run(sandbox)

    assert out[(WORKTREE, "more")].status == SKIP and "aren't in merged PR" in out[(WORKTREE, "more")].detail
    assert out[(LOCAL, "more")].status == SKIP
    assert wt.exists() and "more" in sandbox.local_branches()


def test_skips_locked_worktree(sandbox):
    wt = sandbox.branch("busy")
    sandbox.merged("busy", EIGHT_DAYS_AGO)
    git("worktree", "lock", str(wt), cwd=sandbox.repo)

    out = run(sandbox)

    assert out[(WORKTREE, "busy")].status == SKIP and "locked" in out[(WORKTREE, "busy")].detail
    assert out[(LOCAL, "busy")].status == SKIP and "still checked out" in out[(LOCAL, "busy")].detail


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

    assert out[(REMOTE, "moved")].status == SKIP and "pushed after the merge" in out[(REMOTE, "moved")].detail
    assert out[(LOCAL, "moved")].status == DELETED
    assert not wt.exists() and "moved" in sandbox.remote_branches()


def test_remote_branch_already_deleted(sandbox):
    sandbox.branch("gone")
    sandbox.merged("gone", EIGHT_DAYS_AGO)
    git("push", "-q", "origin", "--delete", "gone", cwd=sandbox.repo)

    assert statuses(run(sandbox)) == {(WORKTREE, "gone"): DELETED, (LOCAL, "gone"): DELETED}


def test_never_touches_default_or_current_branch(sandbox):
    sandbox.merged("master", EIGHT_DAYS_AGO)
    git("checkout", "-q", "-b", "checked-out", cwd=sandbox.repo)
    sandbox.merged("checked-out", EIGHT_DAYS_AGO)

    assert run(sandbox) == {}


def test_no_github_call_when_only_the_default_branch_exists(sandbox):
    assert run(sandbox) == {}
    assert sandbox.gh_calls() == 0


def test_one_github_call_for_many_branches(sandbox):
    for i in range(5):
        sandbox.branch(f"b{i}", worktree=False)
        sandbox.merged(f"b{i}", EIGHT_DAYS_AGO, number=i)

    out = run(sandbox, Policy(local=DAY))

    assert len(out) == 5 and set(statuses(out).values()) == {DELETED}
    assert sandbox.gh_calls() == 1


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

    assert out[(WORKTREE, "dockerized")].status == DELETED
    assert "stopped docker: dockerized" in out[(WORKTREE, "dockerized")].detail
    assert (sandbox.root / "docker.json.log").read_text().strip() == "compose -p dockerized down"


def test_skips_standalone_container_mounting_the_worktree(sandbox):
    wt = sandbox.branch("loose")
    sandbox.merged("loose", EIGHT_DAYS_AGO)
    sandbox.containers = [
        {"Id": "def", "Name": "/hand-made", "Config": {"Labels": {}}, "Mounts": [{"Type": "bind", "Source": str(wt)}]}
    ]
    sandbox.save()

    out = run(sandbox)

    assert out[(WORKTREE, "loose")].status == SKIP and "hand-made" in out[(WORKTREE, "loose")].detail
    assert wt.exists()


def test_container_mounting_a_sibling_path_is_ignored(sandbox):
    sandbox.branch("sib")
    wt = sandbox.repo / ".claude" / "worktrees" / "sib"
    sandbox.merged("sib", EIGHT_DAYS_AGO)
    sandbox.containers = [
        {"Id": "ghi", "Name": "/x", "Config": {"Labels": {}}, "Mounts": [{"Type": "bind", "Source": f"{wt}-other"}]}
    ]
    sandbox.save()

    assert run(sandbox)[(WORKTREE, "sib")].status == DELETED


def test_repo_without_remote(sandbox):
    git("remote", "remove", "origin", cwd=sandbox.repo)
    with pytest.raises(NoRemote):
        clean_repo(sandbox.repo, ALL_WEEK, NOW)


def test_missing_repo(tmp_path):
    with pytest.raises(RepoError):
        clean_repo(tmp_path / "nope", ALL_WEEK, NOW)


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/soosc/nurse-shark.git",
        "https://github.com/soosc/nurse-shark",
        "git@github.com:soosc/nurse-shark.git",
        "ssh://git@github.com/soosc/nurse-shark.git",
        "https://user@github.com/soosc/nurse-shark/",
    ],
)
def test_github_repo_url_forms(sandbox, url):
    git("remote", "set-url", "origin", url, cwd=sandbox.repo)
    assert github_repo(sandbox.repo) == ("soosc", "nurse-shark")


def test_non_github_remote(sandbox):
    git("remote", "set-url", "origin", "https://gitlab.com/a/b.git", cwd=sandbox.repo)
    with pytest.raises(RepoError):
        github_repo(sandbox.repo)
