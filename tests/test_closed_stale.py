from datetime import datetime, timedelta, timezone

from basking_shark.cleaner import (
    BRANCH,
    DELETED,
    LOCAL,
    REMOTE,
    SKIP,
    STALE,
    WAITING,
    WORKTREE,
    Policy,
    clean_repo,
)

from .conftest import git

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
DAY = timedelta(days=1)
EIGHT_DAYS_AGO = "2026-11-24T12:00:00Z"
TWO_DAYS_AGO = "2026-11-30T12:00:00Z"


def run(sandbox, policy, now=NOW):
    return {(o.kind, o.branch): o for o in clean_repo(sandbox.repo, policy, now)}


def statuses(out):
    return {key: o.status for key, o in out.items()}


# --- --closed -------------------------------------------------------------------


def test_closed_pr_deletes_all_three_with_a_way_back(sandbox):
    wt = sandbox.branch("abandoned")
    sandbox.closed("abandoned", EIGHT_DAYS_AGO, number=211)

    out = run(sandbox, Policy(closed=timedelta(days=7)))

    assert statuses(out) == {(WORKTREE, "abandoned"): DELETED, (LOCAL, "abandoned"): DELETED, (REMOTE, "abandoned"): DELETED}
    assert "closed without merging 8d ago" in out[(LOCAL, "abandoned")].detail
    assert "git fetch origin pull/211/head:abandoned" in out[(LOCAL, "abandoned")].detail
    assert not wt.exists() and "abandoned" not in sandbox.local_branches() | sandbox.remote_branches()


def test_closed_pr_waits_for_its_age(sandbox):
    sandbox.branch("recent")
    sandbox.closed("recent", TWO_DAYS_AGO)

    assert set(statuses(run(sandbox, Policy(closed=timedelta(days=7)))).values()) == {WAITING}


def test_closed_pr_keeps_local_commits_that_were_never_pushed(sandbox):
    wt = sandbox.branch("unpushed")
    sandbox.closed("unpushed", EIGHT_DAYS_AGO, number=5)
    sandbox.commit(wt, "local-only.txt", "never pushed")

    out = run(sandbox, Policy(closed=DAY))

    assert out[(WORKTREE, "unpushed")].status == SKIP
    assert "never pushed to PR #5" in out[(WORKTREE, "unpushed")].detail
    assert out[(LOCAL, "unpushed")].status == SKIP
    assert out[(REMOTE, "unpushed")].status == DELETED  # it's the PR's last commit, kept by GitHub
    assert wt.exists() and "unpushed" in sandbox.local_branches()


def test_closed_prs_are_left_alone_without_the_flag(sandbox):
    sandbox.branch("abandoned")
    sandbox.closed("abandoned", EIGHT_DAYS_AGO)

    assert run(sandbox, Policy(worktree=DAY, local=DAY, remote=DAY)) == {}


def test_merged_flags_do_not_touch_closed_and_closed_flag_does_not_touch_open(sandbox):
    sandbox.branch("open-pr")
    sandbox.opened("open-pr")

    assert run(sandbox, Policy(worktree=DAY, local=DAY, remote=DAY, closed=timedelta(0))) == {}
    assert "open-pr" in sandbox.local_branches()


# --- --stale --------------------------------------------------------------------

LATER = datetime.now(timezone.utc) + timedelta(days=10, hours=1)


def test_stale_lists_old_branches_without_a_pr_and_deletes_nothing(sandbox):
    wt = sandbox.branch("pushed-idea")
    sandbox.branch("local-idea", worktree=False, push=False)

    out = run(sandbox, Policy(stale=timedelta(days=7)), now=LATER)

    assert statuses(out) == {(BRANCH, "pushed-idea"): STALE, (BRANCH, "local-idea"): STALE}
    assert "no PR; last commit 10d" in out[(BRANCH, "local-idea")].detail
    assert "local only" in out[(BRANCH, "local-idea")].detail
    assert "same as origin/pushed-idea" in out[(BRANCH, "pushed-idea")].detail
    assert f"worktree {wt}" in out[(BRANCH, "pushed-idea")].detail
    assert {"pushed-idea", "local-idea"} <= sandbox.local_branches()
    assert wt.exists()


def test_stale_notes_uncommitted_changes_and_unpushed_commits(sandbox):
    wt = sandbox.branch("wip")
    sandbox.commit(wt, "more.txt", "not pushed")
    (wt / "scratch.txt").write_text("dirty")

    detail = run(sandbox, Policy(stale=timedelta(days=7)), now=LATER)[(BRANCH, "wip")].detail

    assert "differs from origin/wip" in detail and "with uncommitted changes" in detail


def test_recent_branches_are_not_stale(sandbox):
    sandbox.branch("fresh", worktree=False)

    assert run(sandbox, Policy(stale=timedelta(days=7)), now=datetime.now(timezone.utc)) == {}


def test_branches_with_a_pr_are_not_stale(sandbox):
    sandbox.branch("has-pr", worktree=False)
    sandbox.opened("has-pr")

    assert run(sandbox, Policy(stale=DAY), now=LATER) == {}


def test_stale_with_a_detached_remote_tracking_name(sandbox):
    wt = sandbox.branch("renamed")
    git("branch", "-m", "renamed", "renamed-locally", cwd=wt)

    out = run(sandbox, Policy(stale=DAY), now=LATER)

    assert "same as origin/renamed" in out[(BRANCH, "renamed-locally")].detail
