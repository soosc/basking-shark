from datetime import datetime, timedelta, timezone

import pytest

from basking_shark.cli import main


def _iso(td: timedelta) -> str:
    return (datetime.now(timezone.utc) - td).strftime("%Y-%m-%dT%H:%M:%SZ")


def test_deletes_what_is_due_and_hides_waiting(sandbox, capsys):
    sandbox.branch("old")
    sandbox.merged("old", _iso(timedelta(days=4)), number=1)
    sandbox.branch("new")
    sandbox.merged("new", _iso(timedelta(hours=12)), number=2)

    code = main([str(sandbox.repo), "--worktrees", "1d", "--local-branches", "1d", "--remote-branches", "1d"])

    out = capsys.readouterr().out
    assert code == 0
    assert "repo: deleted worktree old" in out
    assert "repo: deleted local branch old" in out
    assert "repo: deleted remote branch old" in out
    assert "new" not in out
    assert sandbox.local_branches() == {"master", "new"}


def test_verbose_lists_waiting(sandbox, capsys):
    sandbox.branch("new")
    sandbox.merged("new", _iso(timedelta(hours=12)))

    assert main([str(sandbox.repo), "--local-branches", "1d", "-v"]) == 0

    assert "repo: waiting local branch new" in capsys.readouterr().out


def test_dry_run(sandbox, capsys):
    sandbox.branch("old", worktree=False)
    sandbox.merged("old", _iso(timedelta(days=4)))

    assert main([str(sandbox.repo), "--local-branches", "1d", "--dry-run"]) == 0

    assert "repo: would delete local branch old" in capsys.readouterr().out
    assert "old" in sandbox.local_branches()


def test_needs_at_least_one_kind(sandbox, capsys):
    with pytest.raises(SystemExit) as e:
        main([str(sandbox.repo)])
    assert e.value.code == 2
    assert "say what to delete" in capsys.readouterr().err


def test_bad_age(sandbox, capsys):
    with pytest.raises(SystemExit) as e:
        main([str(sandbox.repo), "--worktrees", "soon"])
    assert e.value.code == 2
    assert "bad duration" in capsys.readouterr().err


def test_unreadable_repo_exits_1(tmp_path, capsys):
    assert main([str(tmp_path / "missing"), "--worktrees", "1d"]) == 1
    assert "missing: error" in capsys.readouterr().err


def test_repo_without_remote_is_fine(sandbox, capsys):
    import subprocess

    subprocess.run(["git", "remote", "remove", "origin"], cwd=sandbox.repo, check=True)
    assert main([str(sandbox.repo), "--worktrees", "1d"]) == 0
