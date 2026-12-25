"""A person puts a shipment's events right (docs/design-shipments.md §7,
Corrections): states what happened, disregards an event, or counts one again.
The carrier's rows never change; `mor.shipments.tracking` derives from what is
then in force, and sends the milestones that reaches as it does for a carrier's
event.

    preview_correction: what it would change, shown to the person
    correct: under the shipment's lock, only if it would still change that

What was shown holds the correction's number, so a form sent twice corrects once.
"""

import random
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from conventions_core.dates import rfc3339_seconds

from mor.audit import Actor
from mor.carriers.port import ShipmentEventKind
from mor.db.connect import Connection
from mor.ids import CorrectionNumber, ShipmentId
from mor.shipments.correction_store import insert_correction, shipment_corrections
from mor.shipments.polling import poll_after_correction, polled_after_correction
from mor.shipments.records import (
    BookingState,
    CarrierTarget,
    Change,
    Correction,
    CountAgain,
    Disregard,
    EventInForce,
    Shipment,
    ShipmentEvent,
    ShipmentMilestone,
    State,
    StatedEvent,
    StatedTarget,
    Target,
    TrackingStatus,
)
from mor.shipments.store import lock_shipment, return_window_days, shipment_events
from mor.shipments.tracking import (
    derive_return_window_end,
    derive_status,
    events_in_force,
    milestones_reached,
    move_tracking,
)


# What a person may state. The rest the other actions cover: a withdrawal
# disregards the delivery, a customs release is a parcel in transit again.
STATABLE = (
    ShipmentEventKind.PICKED_UP,
    ShipmentEventKind.IN_TRANSIT,
    ShipmentEventKind.HELD_AT_CUSTOMS,
    ShipmentEventKind.DELIVERED,
    ShipmentEventKind.RETURNING,
    ShipmentEventKind.RETURNED,
    ShipmentEventKind.LOST,
)

type NotCorrectableReason = Literal[
    "not_labelled",
    "not_statable",
    "in_the_future",
    "before_the_shipment",
    "no_such_event",
    "disregarded_already",
    "counts_already",
    "outcome_changed",
]


@dataclass(frozen=True)
class NotCorrectable:
    reason: NotCorrectableReason


@dataclass(frozen=True)
class Corrected:
    number: CorrectionNumber


@dataclass(frozen=True, kw_only=True)
class Outcome:
    """What a correction changes, if nothing else happens first."""

    number: CorrectionNumber
    status_before: TrackingStatus
    status: TrackingStatus
    window_ends_at_before: datetime | None
    window_ends_at: datetime | None
    milestones: tuple[ShipmentMilestone, ...]  # sent, in this order
    polls_now: bool


def shown_as(outcome: Outcome) -> str:
    """The outcome in one line, which the form brings back: what the person
    agreed to."""
    parts = [str(outcome.number), outcome.status_before.value, outcome.status.value]
    for moment in (outcome.window_ends_at_before, outcome.window_ends_at):
        parts.append("" if moment is None else rfc3339_seconds(moment))
    for milestone in outcome.milestones:
        parts.append(milestone.value)
    parts.append("polls" if outcome.polls_now else "")
    return "|".join(parts)


def target_of(event: EventInForce) -> Target:
    match event:
        case ShipmentEvent(carrier_event_id=carrier_event_id):
            return CarrierTarget(carrier_event_id)
        case StatedEvent(number=number):
            return StatedTarget(number)


def _targets(
    events: list[ShipmentEvent], corrections: list[Correction]
) -> frozenset[Target]:
    """Every event there is, counted or not."""
    targets: set[Target] = set()
    for event in events:
        targets.add(CarrierTarget(event.carrier_event_id))
    for correction in corrections:
        if isinstance(correction.change, State):
            targets.add(StatedTarget(correction.number))
    return frozenset(targets)


def _refused(
    shipment: Shipment,
    change: Change,
    targets: frozenset[Target],
    in_force: frozenset[EventInForce],
    now: datetime,
) -> NotCorrectableReason | None:
    match shipment.booking_state:
        case BookingState.LABELLED:
            pass
        case (
            BookingState.BOOKING
            | BookingState.DEDUPLICATING
            | BookingState.LABEL_FAILED
            | BookingState.NEEDS_PERSON
        ):
            return "not_labelled"
    counted: set[Target] = set()
    for event in in_force:
        counted.add(target_of(event))
    match change:
        case State(kind=kind, occurred_at=occurred_at):
            if kind not in STATABLE:
                return "not_statable"
            if occurred_at > now:
                return "in_the_future"
            if occurred_at < shipment.created_at.replace(second=0, microsecond=0):
                return "before_the_shipment"  # a person names a minute
        case Disregard(target=target):
            if target not in targets:
                return "no_such_event"
            if target not in counted:
                return "disregarded_already"
        case CountAgain(target=target):
            if target not in targets:
                return "no_such_event"
            if target in counted:
                return "counts_already"
    return None


async def outcome_of(
    conn: Connection,
    shipment: Shipment,
    number: CorrectionNumber,
    in_force: frozenset[EventInForce],
) -> Outcome:
    """What the shipment's correction `number` changes, once it leaves `in_force`."""
    status = derive_status(in_force)
    return Outcome(
        number=number,
        status_before=shipment.tracking_status,
        status=status,
        window_ends_at_before=shipment.return_window_ends_at,
        window_ends_at=derive_return_window_end(
            in_force, await return_window_days(conn, shipment)
        ),
        milestones=milestones_reached(shipment.tracking_status, status),
        polls_now=polled_after_correction(shipment.polling_state),
    )


@dataclass(frozen=True)
class _Considered:
    correction: Correction
    outcome: Outcome
    in_force: frozenset[EventInForce]  # with the correction


async def _consider(
    conn: Connection,
    shipment: Shipment,
    change: Change,
    reason: str,
    actor: Actor,
    now: datetime,
) -> _Considered | NotCorrectable:
    events = await shipment_events(conn, shipment.id)
    corrections = await shipment_corrections(conn, shipment.id)
    refused = _refused(
        shipment,
        change,
        _targets(events, corrections),
        events_in_force(events, corrections),
        now,
    )
    if refused is not None:
        return NotCorrectable(refused)
    correction = Correction(
        number=CorrectionNumber(len(corrections) + 1),
        change=change,
        reason=reason,
        actor=actor,
        created_at=now,
    )
    in_force = events_in_force(events, [*corrections, correction])
    outcome = await outcome_of(conn, shipment, correction.number, in_force)
    return _Considered(correction, outcome, in_force)


async def preview_correction(
    conn: Connection, shipment: Shipment, change: Change, actor: Actor, now: datetime
) -> Outcome | NotCorrectable:
    """Writes nothing and locks nothing: `correct` decides again."""
    considered = await _consider(conn, shipment, change, "", actor, now)
    match considered:
        case NotCorrectable():
            return considered
        case _Considered(outcome=outcome):
            return outcome


async def correct(
    conn: Connection,
    shipment_id: ShipmentId,
    change: Change,
    reason: str,
    shown: str,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> Corrected | NotCorrectable:
    """The correction, if its outcome is still the one `shown` (`shown_as`).
    `reason` is not blank. Never commits."""
    shipment = await lock_shipment(conn, shipment_id)
    considered = await _consider(conn, shipment, change, reason, actor, now)
    match considered:
        case NotCorrectable():
            return considered
        case _Considered(correction=correction, outcome=outcome, in_force=in_force):
            pass
    if shown_as(outcome) != shown:
        return NotCorrectable("outcome_changed")
    await insert_correction(conn, shipment, correction)
    await move_tracking(
        conn, shipment, in_force, correction.number, now, actor, now, rng
    )
    await poll_after_correction(conn, shipment, actor, now, rng)
    return Corrected(correction.number)
