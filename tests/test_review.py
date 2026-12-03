import json
import os
import stat
from datetime import datetime, timedelta, timezone

import pytest

from basking_shark import review
from basking_shark.cleaner import DELETED, REVIEW, WORKTREE, Policy, clean_repo

from .conftest import git

WEEK = timedelta(days=7)


def now():
    return datetime.now(timezone.utc)


class FakeReviewer:
    def __init__(self, answer="Work: something\nRecommendation: KEEP - still going"):
        self.answer = answer
        self.calls = []

    def __call__(self, **kwargs):
        self.calls.append(kwargs)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def reviews(sandbox, reviewer, policy=Policy(review=WEEK)):
    return [o for o in clean_repo(sandbox.repo, policy, now(), reviewer=reviewer) if o.status == REVIEW]


# --- which worktrees get reviewed -------------------------------------------------------


def test_reviews_old_worktree_with_uncommitted_changes(sandbox):
    wt = sandbox.branch("forgotten")
    sandbox.opened("forgotten", number=9)
    (wt / "half-done.txt").write_text("wip")
    sandbox.age_worktree(wt, 10)
    reviewer = FakeReviewer()

    [o] = reviews(sandbox, reviewer)

    assert (o.kind, o.branch) == (WORKTREE, "forgotten")
    assert o.detail.startswith(f"{wt}; created 10d ago\nWork: something")
    [call] = reviewer.calls
    assert call["worktree"] == wt and call["branch"] == "forgotten" and call["default"] == "master"
    assert call["pr"].number == 9


def test_young_or_clean_worktrees_are_not_reviewed(sandbox):
    young = sandbox.branch("young")
    (young / "wip.txt").write_text("wip")
    old_clean = sandbox.branch("old-clean")
    sandbox.age_worktree(old_clean, 10)
    reviewer = FakeReviewer()

    assert reviews(sandbox, reviewer) == []
    assert reviewer.calls == []


def test_worktrees_deleted_in_the_same_run_are_not_reviewed(sandbox):
    wt = sandbox.branch("done")
    sandbox.merged("done", "2026-01-01T00:00:00Z")
    sandbox.age_worktree(wt, 10)
    reviewer = FakeReviewer()

    out = clean_repo(sandbox.repo, Policy(worktree=WEEK, review=WEEK), now(), reviewer=reviewer)

    assert [o.status for o in out] == [DELETED]
    assert reviewer.calls == []


def test_a_failed_review_is_reported_not_raised(sandbox):
    wt = sandbox.branch("broken")
    (wt / "x.txt").write_text("x")
    sandbox.age_worktree(wt, 10)

    [o] = reviews(sandbox, FakeReviewer(RuntimeError("claude timed out")))

    assert "couldn't review: claude timed out" in o.detail


# --- what Claude is given ----------------------------------------------------------


def test_git_context_shows_diff_untracked_files_and_drift(sandbox):
    wt = sandbox.branch("feature")
    (wt / "README").write_text("changed in the worktree")
    (wt / "notes.md").write_text("plan: finish the thing")
    sandbox.commit(sandbox.repo, "README", "changed on master too")
    sandbox.commit(sandbox.repo, "other.txt", "unrelated")

    ctx = review.git_context(wt, "master", now())

    assert "changed in the worktree" in ctx
    assert "Untracked file notes.md:\nplan: finish the thing" in ctx
    assert "master has 2 commits since this branch started from it." in ctx
    assert "also changed on master: README" in ctx
    assert "add feature.txt" in ctx  # the branch's own commit


def _session(path, entries):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(e) for e in entries) + "\n")


def _user(text, cwd, **extra):
    return {"type": "user", "cwd": cwd, "timestamp": "2026-11-20T10:00:00Z", "message": {"content": text}, **extra}


def _assistant(blocks, cwd):
    return {"type": "assistant", "cwd": cwd, "timestamp": "2026-11-20T10:01:00Z", "message": {"content": blocks}}


def test_chat_history_keeps_sessions_that_worked_in_the_worktree(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    projects = tmp_path / "claude" / "projects"
    wt = tmp_path / "repo" / ".claude" / "worktrees" / "feature"
    main = str(tmp_path / "repo")
    _session(projects / "main-repo" / "worked.jsonl", [
        _user("unrelated earlier chat", main),
        _user("please reorganise the settings page", main),
        _assistant([{"type": "text", "text": "Making a worktree."},
                    {"type": "tool_use", "name": "Bash", "input": {"command": f"cd {wt}"}}], main),
        _assistant([{"type": "thinking", "thinking": "secret thoughts"},
                    {"type": "tool_use", "name": "Edit", "input": {"file_path": f"{wt}/settings.rb"}}], str(wt)),
        _user([{"type": "tool_result", "content": "huge tool output"}], str(wt)),
        _user("<system-reminder>noise</system-reminder>looks good, stop for today", str(wt)),
        _user("sidechain chatter", str(wt), isSidechain=True),
        _assistant([{"type": "text", "text": "Back in the main checkout."}], main),
    ])
    _session(projects / "main-repo" / "only-mentions.jsonl", [
        _user(f"list worktrees, e.g. {wt}", main),
    ])

    history = review.chat_history(wt)

    assert "--- session worked started" in history
    assert "USER: please reorganise the settings page" in history
    assert "[Bash] cd " in history and "[Edit] " in history
    assert "USER: looks good, stop for today" in history
    assert "secret thoughts" not in history and "huge tool output" not in history
    assert "noise" not in history and "sidechain" not in history
    assert "Back in the main checkout" not in history  # after the last message inside the worktree
    assert "only-mentions" not in history


def test_chat_history_is_clipped_to_the_most_recent_part(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    wt = tmp_path / "wt"
    _session(tmp_path / "claude" / "projects" / "p" / "s.jsonl",
             [_user(f"message {i} " + "x" * 1000, str(wt)) for i in range(60)])

    history = review.chat_history(wt)

    assert len(history) <= review.HISTORY_BUDGET + 100
    assert "message 59" in history and "message 0 " not in history


# --- calling claude ----------------------------------------------------------------


@pytest.fixture
def fake_claude(tmp_path, monkeypatch):
    bin_dir = tmp_path / "claude-bin"
    bin_dir.mkdir()
    script = bin_dir / "claude"
    script.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$@" > {tmp_path}/claude-args\n'
        f"cat > {tmp_path}/claude-prompt\n"
        'echo "Work: settings page"\n'
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return tmp_path


def test_ask_claude_runs_without_tools_or_saved_sessions(fake_claude):
    assert review.ask_claude("the prompt", model="sonnet") == "Work: settings page"

    args = (fake_claude / "claude-args").read_text().split("\n")
    assert args[:2] == ["-p", "--tools"] and args[2] == ""
    assert "--no-session-persistence" in args and ["--model", "sonnet"] == args[-3:-1]
    assert (fake_claude / "claude-prompt").read_text() == "the prompt"


def test_review_worktree_end_to_end(sandbox, fake_claude, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(sandbox.root / "no-claude-history"))
    wt = sandbox.branch("feature")
    (wt / "feature.txt").write_text("edited but not committed")

    answer = review.review_worktree(
        worktree=wt, branch="feature", main_wt=sandbox.repo, default="master", pr=None,
        created=now() - timedelta(days=9), now=now(),
    )

    assert answer == "Work: settings page"
    prompt = (fake_claude / "claude-prompt").read_text()
    assert "branch feature) was created 9d ago" in prompt
    assert "The branch has no pull request." in prompt
    assert "edited but not committed" in prompt
    assert "no Claude Code sessions found" in prompt
