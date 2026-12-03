from datetime import timedelta

import pytest

from basking_shark.config import ConfigError, format_duration, parse, parse_duration


@pytest.mark.parametrize(
    "text,expected",
    [
        ("7d", timedelta(days=7)),
        ("36h", timedelta(hours=36)),
        ("1w2d", timedelta(days=9)),
        ("90m", timedelta(minutes=90)),
        ("0s", timedelta(0)),
        (" 1D 12H ", timedelta(days=1, hours=12)),
    ],
)
def test_parse_duration(text, expected):
    assert parse_duration(text) == expected


@pytest.mark.parametrize("text", ["", "7", "seven days", "7d!", "d7", "1y"])
def test_parse_duration_rejects(text):
    with pytest.raises(ConfigError):
        parse_duration(text)


def test_format_duration():
    assert format_duration(timedelta(days=6, hours=23, minutes=5)) == "6d23h"
    assert format_duration(timedelta(minutes=4, seconds=3)) == "4m"
    assert format_duration(timedelta(seconds=45)) == "45s"
    assert format_duration(timedelta(seconds=-5)) == "0s"


def test_default_delay_is_one_week(tmp_path):
    cfg = parse({"repos": [str(tmp_path)]})
    assert cfg.delay == timedelta(days=7)
    assert cfg.repos[0].delay == timedelta(days=7)


def test_per_repo_delay_and_glob_override(tmp_path):
    for name in ("a", "b", "not-git"):
        (tmp_path / name).mkdir()
    (tmp_path / "a" / ".git").mkdir()
    (tmp_path / "b" / ".git").write_text("gitdir: elsewhere")  # a worktree or submodule checkout

    cfg = parse({"delay": "3d", "repos": [f"{tmp_path}/*", {"path": str(tmp_path / "b"), "delay": "12h"}]})

    delays = {r.path.name: r.delay for r in cfg.repos}
    assert delays == {"a": timedelta(days=3), "b": timedelta(hours=12)}


def test_plain_path_is_kept_even_if_missing(tmp_path):
    cfg = parse({"repos": [str(tmp_path / "typo")]})
    assert [r.path.name for r in cfg.repos] == ["typo"]


@pytest.mark.parametrize(
    "data",
    [{"dely": "7d"}, {"repos": [{"path": "/x", "delay": "1d", "extra": 1}]}, {"repos": [42]}, {"delay": "soon"}],
)
def test_bad_config(data):
    with pytest.raises(ConfigError):
        parse(data)
