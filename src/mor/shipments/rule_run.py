"""A changed rule run again over the shipments there are
(docs/design-shipments.md §7, A changed rule): how we read a carrier's events, how
a status follows from them, or how long the return window is open.

    rule_outcome: what it would change of one shipment
    run_rule: under the shipment's lock, changes it

The stored bytes are decoded again, as the likelier mistakes are in the decoding
(a code we did not know, a time zone). An event read otherwise gets a row in
`shipment_event_reading`, also when nothing else changes yet: beside events the
new rule read, one left misdated would give a wrong status later. The run is a
row among the shipment's corrections, so each milestone it reaches keeps a cause.

A run that finds nothing to change writes nothing, so one that was stopped halfway
is run again.
"""

import random
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from mor.audit import Actor
from mor.carriers import registry
from mor.carriers.accounts import read_carrier_account
from mor.carriers.port import CarrierEvent
from mor.db.connect import Connection
from mor.ids import CarrierEventId, CarrierInboxId, CorrectionNumber, ShipmentId
from mor.shipments.correction_store import (
    insert_correction,
    insert_reading,
    shipment_corrections,
)
from mor.shipments.corrections import Outcome, outcome_of
from mor.shipments.history import RecordedEvent, recorded_events, stored_bodies
from mor.shipments.polling import poll_after_correction
from mor.shipments.records import (
    BookingState,
    Correction,
    LockedShipment,
    Reading,
    RuleRun,
    Shipment,
    ShipmentEvent,
)
from mor.shipments.store import lock_shipment, shipment_events
from mor.shipments.tracking import events_in_force, move_tracking
from mor.vendor_failures import UndecodableBody


@dataclass(frozen=True)
class Changes:
    """What a run changes. The outcome's status and window may be as they were:
    then events are read otherwise, and nothing follows from it yet."""

    outcome: Outcome
    readings: tuple[Reading, ...]


@dataclass(frozen=True)
class Unchanged:
    """The rule gives what is stored."""


@dataclass(frozen=True)
class Unreadable:
    """The rule no longer reads an event from the bytes it came from, so it is
    wrong about them: the shipment stays as it is."""

    inbox_id: CarrierInboxId
    detail: str


def moves(outcome: Outcome) -> bool:
    """Whether the status or the return window changes. The milestones follow
    from the status."""
    return (
        outcome.status != outcome.status_before
        or outcome.window_ends_at != outcome.window_ends_at_before
    )


def _event_in(
    page: Sequence[CarrierEvent], shipment: Shipment, event_id: CarrierEventId
) -> CarrierEvent | None:
    """The shipment's event among those of its bytes, which may hold others."""
    for event in page:
        if (
            event.carrier_event_id == event_id
            and event.tracking_number == shipment.tracking_number
        ):
            return event
    return None


async def _read_again(
    conn: Connection, shipment: Shipment, recorded: Sequence[RecordedEvent]
) -> tuple[Reading, ...] | Unreadable:
    """The events the rule reads otherwise than they were last read."""
    assert shipment.carrier_account_id is not None  # labelled: `shipment`'s CHECK
    account = await read_carrier_account(conn, shipment.carrier_account_id)
    assert account is not None  # the shipment's foreign key
    pages: dict[CarrierInboxId, tuple[CarrierEvent, ...]] = {}
    for stored in await stored_bodies(conn, shipment.id):
        decoded = registry.decode_events(account, stored.body)
        if isinstance(decoded, UndecodableBody):
            return Unreadable(stored.id, decoded.detail)
        pages[stored.id] = decoded
    readings: list[Reading] = []
    for event in recorded:
        again = _event_in(pages[event.inbox_id], shipment, event.carrier_event_id)
        if again is None:
            return Unreadable(event.inbox_id, f"no event {event.carrier_event_id}")
        if again.kind != event.kind or again.occurred_at != event.occurred_at:
            readings.append(
                Reading(
                    carrier_event_id=event.carrier_event_id,
                    kind=again.kind,
                    occurred_at=again.occurred_at,
                )
            )
    return tuple(readings)


def _as_read(
    recorded: Sequence[RecordedEvent], readings: Sequence[Reading]
) -> list[ShipmentEvent]:
    read: dict[CarrierEventId, Reading] = {}
    for reading in readings:
        read[reading.carrier_event_id] = reading
    events: list[ShipmentEvent] = []
    for event in recorded:
        said = read.get(event.carrier_event_id, event)
        events.append(
            ShipmentEvent(
                carrier_event_id=event.carrier_event_id,
                kind=said.kind,
                occurred_at=said.occurred_at,
                received_at=event.received_at,
            )
        )
    return events


async def rule_outcome(
    conn: Connection, shipment: Shipment
) -> Changes | Unchanged | Unreadable:
    """What the rule as it is now changes of a labelled shipment. Writes nothing
    and locks nothing: `run_rule` decides again."""
    assert shipment.booking_state == BookingState.LABELLED  # and it stays so
    recorded = await recorded_events(conn, shipment.id)
    readings = await _read_again(conn, shipment, recorded)
    if isinstance(readings, Unreadable):
        return readings
    corrections = await shipment_corrections(conn, shipment.id)
    outcome = await outcome_of(
        conn,
        shipment,
        CorrectionNumber(len(corrections) + 1),
        events_in_force(_as_read(recorded, readings), corrections),
    )
    if not readings and not moves(outcome):
        return Unchanged()
    return Changes(outcome, readings)


async def record_run(
    conn: Connection,
    shipment: LockedShipment,
    readings: Sequence[Reading],
    reason: str,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> None:
    """A run that reads events as `readings` say, and what follows from it: the
    status, the window and the milestones, and a poll where polling had ended."""
    corrections = await shipment_corrections(conn, shipment.id)
    number = CorrectionNumber(len(corrections) + 1)
    run = Correction(
        number=number, change=RuleRun(), reason=reason, actor=actor, created_at=now
    )
    await insert_correction(conn, shipment, run)
    for reading in readings:
        await insert_reading(conn, shipment, number, reading)
    in_force = events_in_force(await shipment_events(conn, shipment.id), corrections)
    await move_tracking(conn, shipment, in_force, number, now, actor, now, rng)
    await poll_after_correction(conn, shipment, actor, now, rng)


async def run_rule(
    conn: Connection,
    shipment_id: ShipmentId,
    reason: str,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> Changes | Unchanged | Unreadable:
    """What the rule changes, done. `reason` is not blank. Never commits."""
    shipment = await lock_shipment(conn, shipment_id)
    found = await rule_outcome(conn, shipment)
    match found:
        case Changes(readings=readings):
            await record_run(conn, shipment, readings, reason, actor, now, rng)
        case Unchanged() | Unreadable():
            pass
    return found
