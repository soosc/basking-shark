import fcntl
from datetime import datetime, timedelta, timezone

import pytest

from basking_shark.cli import main


def _iso(td: timedelta) -> str:
    return (datetime.now(timezone.utc) - td).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture
def config(sandbox, tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    path = tmp_path / "config.toml"
    path.write_text(f'delay = "3d"\nrepos = ["{sandbox.repo}"]\n')
    return path


def test_run_cleans_only_what_is_due_and_stays_quiet_about_the_rest(sandbox, config, capsys):
    sandbox.branch("old")
    sandbox.merged("old", _iso(timedelta(days=4)), number=1)
    sandbox.branch("new")
    sandbox.merged("new", _iso(timedelta(days=1)), number=2)

    assert main(["--config", str(config), "run"]) == 0

    out = capsys.readouterr().out
    assert "repo: cleaned old" in out and "new" not in out
    assert sandbox.local_branches() == {"master", "new"}


def test_status_lists_waiting_branches_and_changes_nothing(sandbox, config, capsys):
    sandbox.branch("old")
    sandbox.merged("old", _iso(timedelta(days=4)))
    sandbox.branch("new")
    sandbox.merged("new", _iso(timedelta(days=1)))

    assert main(["--config", str(config), "status"]) == 0

    out = capsys.readouterr().out
    assert "would clean old" in out and "waiting new" in out and "cleans in 1d23h" in out
    assert sandbox.local_branches() == {"master", "old", "new"}


def test_second_run_backs_off_while_one_is_in_progress(sandbox, config, tmp_path, capsys):
    lock_path = tmp_path / "state" / "basking-shark" / "lock"
    lock_path.parent.mkdir(parents=True)
    with open(lock_path, "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert main(["--config", str(config), "run"]) == 0
    assert "in progress" in capsys.readouterr().err


def test_bad_config_exits_2(tmp_path, capsys):
    path = tmp_path / "config.toml"
    path.write_text('delay = "soon"\n')
    assert main(["--config", str(path), "run"]) == 2
    assert "bad duration" in capsys.readouterr().err


def test_unreadable_repo_is_reported_and_others_still_run(sandbox, config, tmp_path, capsys):
    config.write_text(f'repos = ["{tmp_path / "missing"}", "{sandbox.repo}"]\n')
    sandbox.branch("old")
    sandbox.merged("old", _iso(timedelta(days=8)))

    assert main(["--config", str(config), "run"]) == 1

    out = capsys.readouterr().out
    assert "missing: error" in out and "cleaned old" in out
