"""A changed rule run again in the shipment fuzzers (docs/design-shipments.md §7,
A changed rule). The rule itself never changes in a run, so an older one is
played: a run that reads one event as its bytes do not say, through the code a
true one takes. The next run then puts that event right."""

from dataclasses import dataclass
from datetime import datetime, timedelta

from mor.carriers.port import ShipmentEventKind
from mor.db.connect import Connection
from mor.ids import ShipmentId
from mor.shipments.history import recorded_events
from mor.shipments.records import Reading
from mor.shipments.rule_run import Changes, Unchanged, moves, rule_outcome
from mor.shipments.store import labelled_shipments, read_shipment


RULE_RUN_REACHED = (
    "a changed rule changed a status or a window",
    "an event read otherwise and nothing changed",
)
KINDS = tuple(ShipmentEventKind)
# How far off an older rule dates an event: not at all, or a time zone misread.
MISDATED = (timedelta(), timedelta(hours=-7), timedelta(hours=7))


@dataclass(frozen=True)
class Misreading:
    shipment_id: ShipmentId
    reading: Reading


async def misreadings(
    conn: Connection, kind: ShipmentEventKind, off: timedelta, now: datetime
) -> list[Misreading]:
    """Each event recorded, read as `kind` and dated `off`, but for those it
    would leave as they are. No date falls outside the run."""
    found: list[Misreading] = []
    for shipment_id in await labelled_shipments(conn):
        shipment = await read_shipment(conn, shipment_id)
        assert shipment is not None
        for event in await recorded_events(conn, shipment_id):
            occurred_at = event.occurred_at
            if off < timedelta():
                occurred_at = min(
                    occurred_at, max(occurred_at + off, shipment.created_at)
                )
            if off > timedelta():
                occurred_at = max(occurred_at, min(occurred_at + off, now))
            if kind == event.kind and occurred_at == event.occurred_at:
                continue
            reading = Reading(
                carrier_event_id=event.carrier_event_id,
                kind=kind,
                occurred_at=occurred_at,
            )
            found.append(Misreading(shipment_id, reading))
    return found


async def check_rule_unchanged(
    conn: Connection, misread: frozenset[ShipmentId]
) -> None:
    """The rule is the one the events were read with, so running it again
    changes no shipment, but for those `misread`."""
    for shipment_id in await labelled_shipments(conn):
        if shipment_id in misread:
            continue
        shipment = await read_shipment(conn, shipment_id)
        assert shipment is not None
        found = await rule_outcome(conn, shipment)
        assert found == Unchanged(), (shipment, found)


async def check_put_right(
    conn: Connection, misreading: Misreading, found: object
) -> set[str]:
    """In the run's own transaction: it read the one event again, what it said
    it changes is what happened, and nothing is left to change."""
    assert isinstance(found, Changes), (misreading, found)
    ids = [reading.carrier_event_id for reading in found.readings]
    assert ids == [misreading.reading.carrier_event_id], (misreading, found)
    after = await read_shipment(conn, misreading.shipment_id)
    assert after is not None
    assert after.tracking_status == found.outcome.status, (after, found)
    assert after.return_window_ends_at == found.outcome.window_ends_at, (after, found)
    assert await rule_outcome(conn, after) == Unchanged(), after
    if moves(found.outcome):
        return {"a changed rule changed a status or a window"}
    return {"an event read otherwise and nothing changed"}
