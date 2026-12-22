from datetime import UTC, datetime

from mor.dates import parse_instant


def test_an_instant_with_an_offset_is_read_in_utc() -> None:
    moment = parse_instant("2026-11-18T16:30:00+07:00")
    assert moment == datetime(2026, 11, 18, 9, 30, tzinfo=UTC)
    assert moment is not None and moment.tzinfo == UTC


def test_an_instant_without_an_offset_is_refused() -> None:
    assert parse_instant("2026-11-18T16:30:00") is None
    assert parse_instant("yesterday") is None
