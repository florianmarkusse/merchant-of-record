"""Who refunds an order whose parcel never reached its buyer, in the shipment fuzzers,
and what they check of it (docs/design-refunds.md §8, §11)."""

import random
from dataclasses import dataclass
from datetime import datetime

from postgresql_kit.connection import transaction
from postgresql_kit.rows import fetch_all

from mor.audit import Actor, ActorKind
from mor.db.connect import Connection
from mor.ids import ActorId, OrderId, RefundId, ShipmentId, TrackingNumber
from mor.refunds.records import RefundReason
from mor.refunds.requests import NotRefundable, RefundMade
from mor.refunds.undelivered import (
    NothingLeft,
    NotUndelivered,
    UndeliveredReason,
    refund_undelivered,
)
from mor.shipments.records import ShipmentMilestone, TrackingStatus
from mor.shipments.store import recent_shipments


CONFIRMER = Actor(ActorKind.STAFF, ActorId("undelivered-page"))
REASONS: tuple[UndeliveredReason, ...] = (
    RefundReason.LOST,
    RefundReason.UNDELIVERABLE,
)
TURNED_UP = "a lost parcel delivered after its refund"
LOOK_AGAIN = "a refund refused as the parcel's status had changed"
UNDELIVERED_REACHED = (
    "refunded as lost",
    "refunded as undeliverable",
    "a refund confirmed twice",
    LOOK_AGAIN,
    TURNED_UP,
)


@dataclass(frozen=True, kw_only=True)
class Failing:
    """An order that stands, whose parcel ended without its buyer."""

    id: ShipmentId
    tracking_number: TrackingNumber
    tracking_status: TrackingStatus


async def undelivered_orders(conn: Connection) -> list[Failing]:
    return await fetch_all(
        conn,
        """
        SELECT id, tracking_number, tracking_status FROM shipment
        WHERE booking_state = 'labelled' AND return_id IS NULL
          AND tracking_status IN ('lost', 'returned', 'destroyed')
        ORDER BY id
        """,
        {},
        Failing,
    )


async def confirm(
    conn: Connection,
    order: Failing,
    reason: UndeliveredReason,
    now: datetime,
    rng: random.Random,
) -> set[str]:
    """By a person who saw it as `order` says. Returns what the confirmation met."""
    if order.tracking_status == TrackingStatus.LOST:
        reason = RefundReason.LOST  # the page offers nothing else
    async with transaction(conn):
        refunded = await refund_undelivered(
            conn, order.id, order.tracking_status, reason, CONFIRMER, now, rng
        )
    match refunded:
        case RefundMade():
            return {f"refunded as {reason.value}"}
        case NothingLeft():
            return {"a refund confirmed twice"}
        case NotUndelivered(status=status):
            assert status != order.tracking_status, order
            return {LOOK_AGAIN}
        case NotRefundable():
            raise AssertionError((order, refunded))


# --- checks ------------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class _Confirmed:
    id: RefundId
    order_id: OrderId
    reason: RefundReason
    last_milestone: ShipmentMilestone | None  # reached before the refund


@dataclass(frozen=True, kw_only=True)
class _Standing:
    id: ShipmentId
    failed: bool
    left: int
    turned_up: bool


async def check_undelivered(conn: Connection) -> None:
    """In any snapshot. Each confirmed refund was of a parcel that had not arrived
    when it was made: the row locks order the two, so the numbers of their facts say
    which came first. An order has one at most. A return's parcel is not the order's.
    The staff list names exactly the
    orders a person still has to decide, and those whose parcel turned up since."""
    confirmed = await fetch_all(
        conn,
        """
        SELECT r.id, r.order_id, r.reason,
               (SELECT m.milestone FROM shipment_milestone m
                JOIN shipment s ON s.id = m.shipment_id
                JOIN outbox o ON o.aggregate_id = s.id
                 AND o.message_type::text = 'shipment_' || m.milestone::text
                 AND (o.payload->>'number')::int = m.number
                WHERE s.order_id = r.order_id AND s.return_id IS NULL
                  AND o.seq < asked.seq
                ORDER BY o.seq DESC, m.shipment_id, m.milestone, m.number LIMIT 1)
                 AS last_milestone
        FROM refund r
        JOIN outbox asked ON asked.message_type = 'refund_requested'
                         AND asked.payload->>'refund_id' = r.id::text
        WHERE r.actor_id = %(actor)s
        ORDER BY r.id, asked.seq
        """,
        {"actor": CONFIRMER.id},
        _Confirmed,
    )
    orders: set[OrderId] = set()
    for refund in confirmed:
        assert refund.order_id not in orders, f"refunded twice: {refund}"
        orders.add(refund.order_id)
        failed = (
            ShipmentMilestone.LOST,
            ShipmentMilestone.RETURNED,
            ShipmentMilestone.DESTROYED,
        )
        assert refund.last_milestone in failed, f"it had arrived: {refund}"
        if refund.reason == RefundReason.UNDELIVERABLE:
            assert refund.last_milestone != ShipmentMilestone.LOST, refund
    standing = await fetch_all(
        conn,
        """
        SELECT s.id,
               s.booking_state = 'labelled'
                 AND s.tracking_status IN ('lost', 'returned', 'destroyed') AS failed,
               (SELECT coalesce(sum(l.quantity), 0) FROM checkout_session_line l
                WHERE l.session_id = o.session_id)::int
               - (SELECT coalesce(sum(b.quantity), 0) FROM refund r
                  JOIN refund_line b ON b.refund_id = r.id AND b.line_no IS NOT NULL
                  WHERE r.order_id = o.id)::int AS left,
               s.tracking_status = 'delivered' AND EXISTS (
                 SELECT 1 FROM refund r WHERE r.order_id = o.id
                   AND r.reason IN ('lost', 'undeliverable')) AS turned_up
        FROM shipment s JOIN order_ o ON o.id = s.order_id
        WHERE s.return_id IS NULL ORDER BY s.id
        """,
        {},
        _Standing,
    )
    waiting: set[ShipmentId] = set()
    shown: set[ShipmentId] = set()
    for shipment in standing:
        if shipment.failed and shipment.left > 0:
            waiting.add(shipment.id)
        if shipment.turned_up:
            shown.add(shipment.id)
    for listed in await recent_shipments(conn, 0):
        if listed.refund_unconfirmed:
            assert listed.waits_for_person, listed
            waiting.remove(listed.id)
        if listed.turned_up:
            shown.remove(listed.id)
    assert waiting == set(), f"nobody is told of {waiting}"
    assert shown == set(), f"nobody is shown {shown}"


async def turned_up(conn: Connection) -> set[str]:
    """Once drained."""
    for listed in await recent_shipments(conn, 0):
        if listed.turned_up:
            return {TURNED_UP}
    return set()


async def check_undelivered_drained(conn: Connection) -> None:
    """A person confirmed every one listed: nobody is left without parcel or money."""
    await check_undelivered(conn)
    for listed in await recent_shipments(conn, 0):
        assert not listed.refund_unconfirmed, listed
