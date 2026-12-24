"""Where a parcel is, from what its carrier said (docs/plan-shipments.md §7).

`shipment_event_apply` records each carrier event once, by the carrier's id,
and derives the status from every event recorded for the shipment. The status
depends on the set of events alone, so one that arrives late, twice or out of
order changes nothing it should not, and a better rule can be run again over
the same rows.

Each change of the status that enters a milestone is recorded with its number
and sent as a fact, in the same transaction.
"""

import random
from dataclasses import dataclass
from datetime import datetime, timedelta

from messaging_kit.outcome import Applied, ConsumerOutcome, Stale

from mor.audit import Actor, ActorKind
from mor.carriers.port import ShipmentEventKind
from mor.db.connect import Connection
from mor.ids import ActorId
from mor.messaging.facts import (
    CarrierEventReceivedV1,
    Fact,
    ShipmentDeliveredV1,
    ShipmentDeliveryWithdrawnV1,
    ShipmentHeldAtCustomsV1,
    ShipmentLostV1,
    ShipmentPickedUpV1,
    ShipmentReturnedV1,
    ShipmentReturningV1,
)
from mor.messaging.store import append_fact
from mor.shipments.records import (
    BookingState,
    LockedShipment,
    ShipmentEvent,
    ShipmentMilestone,
    TrackingStatus,
)
from mor.shipments.store import (
    insert_event,
    insert_milestone,
    return_window_days,
    set_tracking,
    shipment_events,
)


APPLIER = Actor(ActorKind.SYSTEM, ActorId("shipment_event_apply"))


def counted_at(event: ShipmentEvent) -> datetime:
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


def _place(event: ShipmentEvent) -> _Place:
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
            | ShipmentEventKind.OTHER
        ):
            return None


def _standing_delivery(events: frozenset[ShipmentEvent]) -> _Place | None:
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
    events: frozenset[ShipmentEvent], days: int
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


def derive_status(events: frozenset[ShipmentEvent]) -> TrackingStatus:
    """A journey's end wins over any scan, whenever dated: returned, then a
    delivery that stands, then lost (a lost parcel may turn up and be
    delivered). Otherwise the latest event decides, so a second customs hold
    shows after a release."""
    kinds: set[ShipmentEventKind] = set()
    for event in events:
        kinds.add(event.kind)
    if ShipmentEventKind.RETURNED in kinds:
        return TrackingStatus.RETURNED
    if _standing_delivery(events) is not None:
        return TrackingStatus.DELIVERED
    if ShipmentEventKind.LOST in kinds:
        return TrackingStatus.LOST
    status = TrackingStatus.NONE
    latest: _Place | None = None
    for event in events:
        moving = _status_while_moving(event.kind)
        place = _place(event)
        if moving is not None and (latest is None or place > latest):
            status = moving
            latest = place
    return status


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


def milestones_reached(
    before: TrackingStatus, after: TrackingStatus
) -> tuple[ShipmentMilestone, ...]:
    """What a change of the status reaches: the new status, each time it is
    entered, and before it `delivery_withdrawn` when a delivery no longer
    stands. A return after a delivery withdraws nothing: the parcel was
    delivered, then came back. A status that late events passed over is
    never reached."""
    if before == after:
        return ()
    reached: list[ShipmentMilestone] = []
    if before == TrackingStatus.DELIVERED and after != TrackingStatus.RETURNED:
        reached.append(ShipmentMilestone.DELIVERY_WITHDRAWN)
    entered = _milestone_entered(after)
    if entered is not None:
        reached.append(entered)
    return tuple(reached)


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
        case ShipmentMilestone.LOST:
            return ShipmentLostV1(
                shipment_id=shipment.id, order_id=shipment.order_id, number=number
            )


async def apply_event(
    conn: Connection,
    shipment: LockedShipment,
    received: CarrierEventReceivedV1,
    now: datetime,
    rng: random.Random,
) -> ConsumerOutcome:
    """Consumer `shipment_event_apply`: record the event, then derive the
    status and the return window from all of them, and send the milestones the
    status's change reaches. The lock makes two events applied at once see each
    other: without it each derives from its own, and the last one written stands."""
    # Events are matched to labelled shipments only (mor.shipments.inbound), and
    # one stays labelled.
    assert shipment.booking_state == BookingState.LABELLED
    if not await insert_event(conn, received):
        return Stale()
    events = frozenset(await shipment_events(conn, shipment.id))
    status = derive_status(events)
    window_end = derive_return_window_end(
        events, await return_window_days(conn, shipment)
    )
    if (
        status != shipment.tracking_status
        or window_end != shipment.return_window_ends_at
    ):
        await set_tracking(conn, shipment, status, window_end, now)
    for milestone in milestones_reached(shipment.tracking_status, status):
        number = await insert_milestone(
            conn, shipment, milestone, received.carrier_event_id, now
        )
        fact = _milestone_fact(shipment, milestone, number)
        await append_fact(conn, fact, APPLIER, now, rng)
    return Applied()
