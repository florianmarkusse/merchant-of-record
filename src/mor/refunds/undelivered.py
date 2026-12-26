"""Refunding an order whose parcel never reached its buyer (docs/design-refunds.md
§8): the carrier lost it, brought it back or destroyed it. A person confirms each, as
a lost parcel may turn up; nothing refunds it by itself. A parcel delivered after all
takes nothing back from the buyer.

Persistence functions take the connection first and never commit.
"""

import random
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from postgresql_kit.rows import one_row

from mor.audit import Actor
from mor.db.connect import Connection
from mor.ids import ShipmentId
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.orders.store import lock_order
from mor.refunds.records import RefundReason
from mor.refunds.requests import NotRefundable, RefundMade, request_refund, units_left
from mor.shipments.records import OUTBOUND, BookingState, Shipment, TrackingStatus
from mor.shipments.store import lock_shipment, read_shipment


type Undelivered = Literal[
    TrackingStatus.LOST, TrackingStatus.RETURNED, TrackingStatus.DESTROYED
]
# `lost` is ours to bear and `undeliverable` the merchant's, unless it was the
# carrier's fault: then a person says `lost` of a parcel that came back too.
type UndeliveredReason = Literal[RefundReason.LOST, RefundReason.UNDELIVERABLE]


def undelivered(shipment: Shipment) -> Undelivered | None:
    """How the parcel of an order that stands ended without reaching its buyer. A
    cancelled order was refunded by its cancelling."""
    if shipment.sequence != OUTBOUND or shipment.booking_state != BookingState.LABELLED:
        return None
    match shipment.tracking_status:
        case TrackingStatus.LOST | TrackingStatus.RETURNED | TrackingStatus.DESTROYED:
            return shipment.tracking_status
        case (
            TrackingStatus.NONE
            | TrackingStatus.PICKED_UP
            | TrackingStatus.IN_TRANSIT
            | TrackingStatus.HELD_AT_CUSTOMS
            | TrackingStatus.DELIVERED
            | TrackingStatus.RETURNING
        ):
            return None


def reasons_for(ended: Undelivered) -> tuple[UndeliveredReason, ...]:
    match ended:
        case TrackingStatus.LOST:
            return (RefundReason.LOST,)
        case TrackingStatus.RETURNED | TrackingStatus.DESTROYED:
            return (RefundReason.UNDELIVERABLE, RefundReason.LOST)


# --- what a person sees ----------------------------------------------------------


@dataclass(frozen=True)
class UndeliveredRefunds:
    left: Money  # of what the buyer paid
    confirmed: bool  # refunded as lost or undeliverable before


@dataclass(frozen=True, kw_only=True)
class _Sums:
    captured: int
    currency: Currency
    refunded: int
    confirmed: bool


async def undelivered_refunds(
    conn: Connection, shipment: Shipment
) -> UndeliveredRefunds:
    """A failed refund counts as given back: its buyer is still owed it."""
    sums = await one_row(
        conn,
        """
        SELECT a.amount_minor AS captured, a.currency,
               coalesce(r.refunded, 0)::bigint AS refunded,
               coalesce(r.confirmed, false) AS confirmed
        FROM order_ o
        JOIN payment_attempt a ON a.id = o.attempt_id
        CROSS JOIN LATERAL (
          SELECT sum(f.amount_minor) AS refunded,
                 bool_or(f.reason IN ('lost', 'undeliverable')) AS confirmed
          FROM refund f WHERE f.order_id = o.id
        ) r
        WHERE o.id = %(order)s
        """,
        {"order": shipment.order_id},
        _Sums,
    )
    return UndeliveredRefunds(
        Money(sums.captured - sums.refunded, sums.currency), sums.confirmed
    )


# --- the confirmation --------------------------------------------------------------


@dataclass(frozen=True)
class NotUndelivered:
    """The parcel's status is not the one the person saw, or not one of these."""

    status: TrackingStatus


@dataclass(frozen=True)
class NothingLeft:
    """Every unit is refunded, by this form sent before or otherwise."""


async def refund_undelivered(
    conn: Connection,
    shipment_id: ShipmentId,
    seen: TrackingStatus,
    reason: UndeliveredReason,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> RefundMade | NotRefundable | NotUndelivered | NothingLeft:
    """All that is left of the order. The order's lock, then the shipment's: no step
    that holds a shipment locks an order. So a parcel that turns up meanwhile is seen
    here, or comes after the refund."""
    named = await read_shipment(conn, shipment_id)
    assert named is not None, "the caller read it"
    order = await lock_order(conn, named.order_id)
    assert order is not None  # the shipment's foreign key
    shipment = await lock_shipment(conn, shipment_id)
    ended = undelivered(shipment)
    if ended is None or ended != seen or reason not in reasons_for(ended):
        return NotUndelivered(shipment.tracking_status)
    left = await units_left(conn, order)
    if not left:
        return NothingLeft()
    return await request_refund(conn, order, reason, left, actor, now, rng)
