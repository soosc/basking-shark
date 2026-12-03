from datetime import timedelta

import pytest

from basking_shark.duration import format_duration, parse_duration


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
    with pytest.raises(ValueError):
        parse_duration(text)


def test_format_duration():
    assert format_duration(timedelta(days=6, hours=23, minutes=5)) == "6d23h"
    assert format_duration(timedelta(minutes=4, seconds=3)) == "4m"
    assert format_duration(timedelta(seconds=45)) == "45s"
    assert format_duration(timedelta(seconds=-5)) == "0s"
