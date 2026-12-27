"""Where a parcel is, from what its carrier said (docs/design-shipments.md §7).

`shipment_event_apply` records each carrier event once, by the carrier's id,
and derives the status from every event recorded for the shipment. The status
depends on the set of events alone, so one that arrives late, twice or out of
order changes nothing it should not, and a better rule can be run again
(mor.shipments.rule_run).

A person may put them right (mor.shipments.corrections): what counts is the
events in force, the carrier's and those a person stated, but for the ones a
person disregarded.

Each change of the status that enters a milestone is recorded with its number
and sent as a fact, in the same transaction.
"""

import random
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from messaging_kit.outcome import Applied, ConsumerOutcome, Stale

from mor.audit import Actor, ActorKind
from mor.carriers.port import ShipmentEventKind
from mor.db.connect import Connection
from mor.ids import ActorId, CarrierEventId, CorrectionNumber
from mor.messaging.facts import (
    CarrierEventReceivedV2,
    Fact,
    ReturnCloseDueV1,
    ReturnSentV1,
    ShipmentDeliveredV1,
    ShipmentDeliveryWithdrawnV1,
    ShipmentDestroyedV1,
    ShipmentHeldAtCustomsV1,
    ShipmentLostV1,
    ShipmentPickedUpV1,
    ShipmentReturnedV1,
    ShipmentReturningV1,
    ShipmentReturnWithdrawnV1,
)
from mor.messaging.store import append_fact
from mor.shipments.correction_store import shipment_corrections
from mor.shipments.records import (
    CarrierTarget,
    Correction,
    CountAgain,
    Disregard,
    EventInForce,
    LockedShipment,
    OfReturn,
    RuleRun,
    Shipment,
    ShipmentEvent,
    ShipmentMilestone,
    State,
    StatedEvent,
    StatedTarget,
    Target,
    ToBuyer,
    TrackingStatus,
    label_of,
)
from mor.shipments.store import (
    insert_event,
    insert_milestone,
    return_closes_at,
    return_window_days,
    set_tracking,
    shipment_events,
)


APPLIER = Actor(ActorKind.SYSTEM, ActorId("shipment_event_apply"))


def events_in_force(
    events: Sequence[ShipmentEvent], corrections: Sequence[Correction]
) -> frozenset[EventInForce]:
    """What the status is derived from. `corrections` in their order: the last
    one about an event decides whether it counts."""
    disregarded: set[Target] = set()
    stated: list[StatedEvent] = []
    for correction in corrections:
        match correction.change:
            case State(kind=kind, occurred_at=occurred_at):
                stated.append(
                    StatedEvent(
                        number=correction.number,
                        kind=kind,
                        occurred_at=occurred_at,
                        received_at=correction.created_at,
                    )
                )
            case Disregard(target=target):
                disregarded.add(target)
            case CountAgain(target=target):
                disregarded.discard(target)
            case RuleRun():
                pass  # what it read otherwise is in `events` already
    in_force: set[EventInForce] = set()
    for event in events:
        if CarrierTarget(event.carrier_event_id) not in disregarded:
            in_force.add(event)
    for event in stated:
        if StatedTarget(event.number) not in disregarded:
            in_force.add(event)
    return frozenset(in_force)


def counted_at(event: EventInForce) -> datetime:
    """When we take an event to have happened: the carrier's date, but never
    after we received it. A date ahead of its receipt is a mistake, most likely
    ours in reading the carrier's time zone; the staff page counts them."""
    return min(event.occurred_at, event.received_at)


@dataclass(frozen=True, order=True, kw_only=True)
class _Place:
    """Where an event stands among a shipment's, compared field by field.

    The carrier's own date breaks a tie of the counted ones: when all its dates
    are hours ahead, the events of one page all count from its receipt, and
    their own dates still say which came first. `step`, how far along its
    journey the parcel was, breaks a tie of coarse carrier dates."""

    counted_at: datetime
    occurred_at: datetime
    step: int


def _step(kind: ShipmentEventKind) -> int:
    match kind:
        case ShipmentEventKind.OTHER:
            return 0
        case ShipmentEventKind.PICKED_UP:
            return 1
        case ShipmentEventKind.IN_TRANSIT:
            return 2
        case ShipmentEventKind.HELD_AT_CUSTOMS:
            return 3
        case ShipmentEventKind.CUSTOMS_RELEASED:
            return 4
        case ShipmentEventKind.DELIVERED:
            return 5
        # After the delivery it corrects: when both carry one date the delivery
        # is void, which holds the merchant's money rather than releasing it.
        case ShipmentEventKind.DELIVERY_WITHDRAWN:
            return 6
        case ShipmentEventKind.RETURNING:
            return 7
        case ShipmentEventKind.RETURNED:
            return 8
        case ShipmentEventKind.LOST:
            return 9
        case ShipmentEventKind.DESTROYED:
            return 10


def _place(event: EventInForce) -> _Place:
    return _Place(
        counted_at=counted_at(event),
        occurred_at=event.occurred_at,
        step=_step(event.kind),
    )


def _status_while_moving(kind: ShipmentEventKind) -> TrackingStatus | None:
    """What an event says of a parcel still on its way: none for one that
    ends the journey, and for a code we do not know."""
    match kind:
        case ShipmentEventKind.PICKED_UP:
            return TrackingStatus.PICKED_UP
        case (
            ShipmentEventKind.IN_TRANSIT
            | ShipmentEventKind.CUSTOMS_RELEASED
            | ShipmentEventKind.DELIVERY_WITHDRAWN
        ):
            return TrackingStatus.IN_TRANSIT
        case ShipmentEventKind.HELD_AT_CUSTOMS:
            return TrackingStatus.HELD_AT_CUSTOMS
        case ShipmentEventKind.RETURNING:
            return TrackingStatus.RETURNING
        case (
            ShipmentEventKind.DELIVERED
            | ShipmentEventKind.RETURNED
            | ShipmentEventKind.LOST
            | ShipmentEventKind.DESTROYED
            | ShipmentEventKind.OTHER
        ):
            return None


def _standing_delivery(events: frozenset[EventInForce]) -> _Place | None:
    """The latest delivery, unless a withdrawal came after it."""
    delivered: _Place | None = None
    withdrawn: _Place | None = None
    for event in events:
        place = _place(event)
        if event.kind == ShipmentEventKind.DELIVERED:
            delivered = place if delivered is None else max(delivered, place)
        if event.kind == ShipmentEventKind.DELIVERY_WITHDRAWN:
            withdrawn = place if withdrawn is None else max(withdrawn, place)
    if delivered is None or (withdrawn is not None and delivered <= withdrawn):
        return None
    return delivered


def derive_return_window_end(
    events: frozenset[EventInForce], days: int
) -> datetime | None:
    """When the buyer's return window closes: none while no delivery stands.
    From the events, not from a milestone: a second delivery heard of before
    the withdrawal between them changes no status, yet moves the window. One
    day more than `days`, as a period in law runs to the end of its last
    calendar day where the buyer is, which is less than a day later."""
    delivered = _standing_delivery(events)
    if delivered is None:
        return None
    return delivered.counted_at + timedelta(days=days + 1)


@dataclass(frozen=True)
class Derived:
    """What the events in force say."""

    status: TrackingStatus
    since: datetime | None  # the date of the event that gives it; none for `none`


def _latest(
    events: frozenset[EventInForce], kind: ShipmentEventKind
) -> datetime | None:
    latest: _Place | None = None
    for event in events:
        if event.kind == kind:
            place = _place(event)
            latest = place if latest is None else max(latest, place)
    return None if latest is None else latest.counted_at


def derive(events: frozenset[EventInForce]) -> Derived:
    """A journey's end wins over any scan, whenever dated: returned, then
    destroyed, then a delivery that stands, then lost (a lost parcel may turn up
    and be delivered; the buyer of a destroyed one has nothing, whatever a scan
    said before). Otherwise the latest event decides, so a second customs hold
    shows after a release."""
    returned = _latest(events, ShipmentEventKind.RETURNED)
    if returned is not None:
        return Derived(TrackingStatus.RETURNED, returned)
    destroyed = _latest(events, ShipmentEventKind.DESTROYED)
    if destroyed is not None:
        return Derived(TrackingStatus.DESTROYED, destroyed)
    delivered = _standing_delivery(events)
    if delivered is not None:
        return Derived(TrackingStatus.DELIVERED, delivered.counted_at)
    lost = _latest(events, ShipmentEventKind.LOST)
    if lost is not None:
        return Derived(TrackingStatus.LOST, lost)
    status = TrackingStatus.NONE
    latest: _Place | None = None
    for event in events:
        moving = _status_while_moving(event.kind)
        place = _place(event)
        if moving is not None and (latest is None or place > latest):
            status = moving
            latest = place
    return Derived(status, None if latest is None else latest.counted_at)


def derive_status(events: frozenset[EventInForce]) -> TrackingStatus:
    return derive(events).status


def _milestone_entered(status: TrackingStatus) -> ShipmentMilestone | None:
    match status:
        case TrackingStatus.NONE | TrackingStatus.IN_TRANSIT:
            return None
        case TrackingStatus.PICKED_UP:
            return ShipmentMilestone.PICKED_UP
        case TrackingStatus.HELD_AT_CUSTOMS:
            return ShipmentMilestone.HELD_AT_CUSTOMS
        case TrackingStatus.DELIVERED:
            return ShipmentMilestone.DELIVERED
        case TrackingStatus.RETURNING:
            return ShipmentMilestone.RETURNING
        case TrackingStatus.RETURNED:
            return ShipmentMilestone.RETURNED
        case TrackingStatus.LOST:
            return ShipmentMilestone.LOST
        case TrackingStatus.DESTROYED:
            return ShipmentMilestone.DESTROYED


def milestones_reached(
    before: TrackingStatus, after: TrackingStatus
) -> tuple[ShipmentMilestone, ...]:
    """What a change of the status reaches: the new status, each time it is
    entered, and before it `delivery_withdrawn` when a delivery no longer
    stands, or `return_withdrawn` when a correction undid the return. A return
    after a delivery withdraws nothing: the parcel was delivered, then came
    back. One the carrier destroyed was not with its buyer, so that withdraws the
    delivery. A status that late events passed over is never reached."""
    if before == after:
        return ()
    reached: list[ShipmentMilestone] = []
    if before == TrackingStatus.DELIVERED and after != TrackingStatus.RETURNED:
        reached.append(ShipmentMilestone.DELIVERY_WITHDRAWN)
    if before == TrackingStatus.RETURNED:
        reached.append(ShipmentMilestone.RETURN_WITHDRAWN)
    entered = _milestone_entered(after)
    if entered is not None:
        reached.append(entered)
    return tuple(reached)


def _milestone_date(
    milestone: ShipmentMilestone, derived: Derived, caused_at: datetime
) -> datetime:
    """The date of the event that gives the status; a withdrawal's is that of
    what withdrew it."""
    match milestone:
        case ShipmentMilestone.DELIVERY_WITHDRAWN | ShipmentMilestone.RETURN_WITHDRAWN:
            return caused_at
        case (
            ShipmentMilestone.PICKED_UP
            | ShipmentMilestone.HELD_AT_CUSTOMS
            | ShipmentMilestone.DELIVERED
            | ShipmentMilestone.RETURNING
            | ShipmentMilestone.RETURNED
            | ShipmentMilestone.LOST
            | ShipmentMilestone.DESTROYED
        ):
            assert derived.since is not None  # only `none` has no event
            return derived.since


def _milestone_fact(
    shipment: LockedShipment, milestone: ShipmentMilestone, number: int
) -> Fact:
    match milestone:
        case ShipmentMilestone.PICKED_UP:
            return ShipmentPickedUpV1(
                shipment_id=shipment.id, order_id=shipment.order_id, number=number
            )
        case ShipmentMilestone.HELD_AT_CUSTOMS:
            return ShipmentHeldAtCustomsV1(
                shipment_id=shipment.id, order_id=shipment.order_id, number=number
            )
        case ShipmentMilestone.DELIVERED:
            return ShipmentDeliveredV1(
                shipment_id=shipment.id, order_id=shipment.order_id, number=number
            )
        case ShipmentMilestone.DELIVERY_WITHDRAWN:
            return ShipmentDeliveryWithdrawnV1(
                shipment_id=shipment.id, order_id=shipment.order_id, number=number
            )
        case ShipmentMilestone.RETURNING:
            return ShipmentReturningV1(
                shipment_id=shipment.id, order_id=shipment.order_id, number=number
            )
        case ShipmentMilestone.RETURNED:
            return ShipmentReturnedV1(
                shipment_id=shipment.id, order_id=shipment.order_id, number=number
            )
        case ShipmentMilestone.RETURN_WITHDRAWN:
            return ShipmentReturnWithdrawnV1(
                shipment_id=shipment.id, order_id=shipment.order_id, number=number
            )
        case ShipmentMilestone.LOST:
            return ShipmentLostV1(
                shipment_id=shipment.id, order_id=shipment.order_id, number=number
            )
        case ShipmentMilestone.DESTROYED:
            return ShipmentDestroyedV1(
                shipment_id=shipment.id, order_id=shipment.order_id, number=number
            )


async def window_end_of(
    conn: Connection, shipment: Shipment, events: frozenset[EventInForce]
) -> datetime | None:
    """The delivery of a return opens no window: nobody returns it."""
    match shipment.journey:
        case OfReturn():
            return None
        case ToBuyer():
            days = await return_window_days(conn, shipment)
            return derive_return_window_end(events, days)


async def move_tracking(
    conn: Connection,
    shipment: LockedShipment,
    events: frozenset[EventInForce],
    cause: CarrierEventId | CorrectionNumber,
    caused_at: datetime,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> None:
    """The status and the return window as the events in force now give them,
    and the milestones the status's change reaches, each with its fact."""
    derived = derive(events)
    window_end = await window_end_of(conn, shipment, events)
    if (
        derived.status != shipment.tracking_status
        or window_end != shipment.return_window_ends_at
    ):
        await set_tracking(conn, shipment, derived.status, window_end, now)
    for milestone in milestones_reached(shipment.tracking_status, derived.status):
        occurred_at = _milestone_date(milestone, derived, caused_at)
        number = await insert_milestone(
            conn, shipment, milestone, occurred_at, cause, now
        )
        fact = _milestone_fact(shipment, milestone, number)
        await append_fact(conn, fact, actor, now, rng)
    if isinstance(shipment.journey, OfReturn):
        await _return_sent_or_not(
            conn, shipment, shipment.journey, derived.status, actor, now, rng
        )


async def _return_sent_or_not(
    conn: Connection,
    shipment: LockedShipment,
    journey: OfReturn,
    after: TrackingStatus,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> None:
    """A return's first scan is a fact. One taken back leaves it unsent again: where its
    last day is past, its close came due while the scan stood, and is due once more."""
    was_sent = shipment.tracking_status != TrackingStatus.NONE
    is_sent = after != TrackingStatus.NONE
    if is_sent and not was_sent:
        sent = ReturnSentV1(return_id=journey.return_id, order_id=shipment.order_id)
        await append_fact(conn, sent, actor, now, rng)
    if was_sent and not is_sent:
        closes_at = await return_closes_at(conn, journey.return_id)
        if closes_at is not None and closes_at <= now:
            due = ReturnCloseDueV1(
                return_id=journey.return_id, order_id=shipment.order_id
            )
            await append_fact(conn, due, actor, now, rng)


async def apply_event(
    conn: Connection,
    shipment: LockedShipment,
    received: CarrierEventReceivedV2,
    now: datetime,
    rng: random.Random,
) -> ConsumerOutcome:
    """Consumer `shipment_event_apply`: record the event, then derive the
    status and the return window from all in force, and send the milestones the
    status's change reaches. The lock makes two events applied at once see each
    other: without it each derives from its own, and the last one written stands."""
    # Events are matched to a shipment's own label only (mor.shipments.inbound),
    # which stays its own, cancelled or not.
    assert label_of(shipment) is not None
    if not await insert_event(conn, received):
        return Stale()
    events = await shipment_events(conn, shipment.id)
    caused_at = now
    for event in events:
        if event.carrier_event_id == received.carrier_event_id:
            caused_at = counted_at(event)
    in_force = events_in_force(events, await shipment_corrections(conn, shipment.id))
    await move_tracking(
        conn,
        shipment,
        in_force,
        received.carrier_event_id,
        caused_at,
        APPLIER,
        now,
        rng,
    )
    return Applied()
