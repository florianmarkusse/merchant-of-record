"""The refunds a dispute held up (docs/design-disputes.md §2). While one is open
nothing of its payment is refunded, so a cancelled order and an approved return wait.
Once it ends, what they still owe their buyer is asked again."""

import random
import uuid
from datetime import datetime

from messaging_kit.outcome import Applied, ConsumerOutcome, Stale
from postgresql_kit.rows import maybe_value

from mor.db.connect import Connection
from mor.ids import OrderId, PaymentAttemptId
from mor.orders.store import LockedOrder
from mor.refunds.requests import refund_cancelled
from mor.returns.flow import refund_return
from mor.returns.store import lock_return, order_returns
from mor.shipments.records import BookingState
from mor.shipments.store import order_shipment


async def disputed_order(
    conn: Connection, attempt_id: PaymentAttemptId
) -> OrderId | None:
    """The order of the disputed payment; none for a second capture, whose one refund
    a person tries again."""
    found = await maybe_value(
        conn,
        "SELECT id FROM order_ WHERE attempt_id = %(attempt)s",
        {"attempt": attempt_id},
        uuid.UUID,
    )
    return None if found is None else OrderId(found)


async def resume_refunds(
    conn: Connection, order: LockedOrder, now: datetime, rng: random.Random
) -> ConsumerOutcome:
    """Consumer `dispute_refunds_resume`, the order locked. Each step decides again by
    what stands, so one that was not held up does nothing."""
    outcome: ConsumerOutcome = Stale()
    shipment = await order_shipment(conn, order.id)
    if shipment is not None and shipment.booking_state == BookingState.CANCELLED:
        refunded = await refund_cancelled(conn, order, shipment, now, rng)
        if isinstance(refunded, Applied):
            outcome = refunded
    for asked in await order_returns(conn, order.id):
        held = await lock_return(conn, asked.id)
        refunded = await refund_return(conn, order, held, now, rng)
        if isinstance(refunded, Applied):
            outcome = refunded
    return outcome
