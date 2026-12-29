"""Moments that come in. Inside the process every moment is aware and in
UTC: inbound ones are converted where they are decoded (`AwareDatetime`,
`parse_instant`), and the database hands them back in UTC (`mor.db.connect`).
Days, and what a person or a machine reads, are `conventions_core.dates`."""

from datetime import UTC, date, datetime, time
from typing import Annotated

import msgspec


# For a datetime field of a record decoded at the edge: msgspec refuses one
# without an offset, so a vendor's local time is never taken for ours. The
# decoder then converts it with `to_utc`.
type AwareDatetime = Annotated[datetime, msgspec.Meta(tz=True)]


def start_of_day(day: date) -> datetime:
    """The start of a calendar day, in UTC."""
    return datetime.combine(day, time(), UTC)


def to_utc(moment: datetime) -> datetime:
    """An aware moment, in UTC. A naive one is a bug: it would be read in
    the process's local zone without saying so."""
    assert moment.tzinfo is not None, "a naive datetime inside the process"
    return moment.astimezone(UTC)


def parse_utc_minute(text: str) -> datetime | None:
    """What a person typed into a form's date and time field, which asks for
    UTC, or None if it is no such moment. The browser sends no offset; one sent
    by hand is refused."""
    try:
        typed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if typed.tzinfo is not None:
        return None
    return typed.replace(tzinfo=UTC)


def utc_minute_text(moment: datetime) -> str:
    """A moment as a form's date and time field holds it, in UTC: what
    `parse_utc_minute` reads."""
    return to_utc(moment).replace(tzinfo=None).isoformat(timespec="minutes")


def parse_instant(text: str) -> datetime | None:
    """An ISO 8601 moment from text a vendor wrote (a CSV cell), in UTC, or
    None if it is not one or names no offset."""
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        return None
    return moment.astimezone(UTC)
