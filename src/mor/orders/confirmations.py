"""Whether a paid order waits for its merchant (docs/design-storefront.md §7): the row
that says so, moved once, under the order's row lock. The steps are in
`mor.orders.confirming`. Never commits.

    awaiting_merchant ─▶ confirmed | out_of_stock | timed_out | cancelled
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from postgresql_kit.rows import fetch_one, has_row

from mor.audit import Actor, ActorKind
from mor.db.connect import Connection
from mor.ids import ActorId, OrderId, PaymentAttemptId
from mor.orders.records import ConfirmationState
from mor.orders.store import LockedOrder


TIME_TO_CONFIRM = timedelta(days=2)


@dataclass(frozen=True, kw_only=True)
class Confirmation:
    order_id: OrderId
    state: ConfirmationState
    expires_at: datetime
    decided_by_kind: ActorKind | None
    decided_by_id: ActorId | None
    decided_at: datetime | None


async def sells_from_stock(conn: Connection, attempt_id: PaymentAttemptId) -> bool:
    """Whether a line has no number of its merchant's. What a payment takes is written
    before it is asked for, so before its order."""
    return await has_row(
        conn,
        "SELECT 1 FROM stock_taking"
        " WHERE attempt_id = %(attempt)s AND stock_pool_id IS NOT NULL",
        {"attempt": attempt_id},
    )


async def insert_confirmation(
    conn: Connection, order_id: OrderId, expires_at: datetime
) -> None:
    """In the transaction that makes the order."""
    await conn.execute(
        """
        INSERT INTO order_confirmation (order_id, state, expires_at)
        VALUES (%(order)s, %(state)s, %(expires_at)s)
        """,
        {
            "order": order_id,
            "state": ConfirmationState.AWAITING_MERCHANT,
            "expires_at": expires_at,
        },
    )


async def read_confirmation(conn: Connection, order_id: OrderId) -> Confirmation | None:
    """None: the order waits for nobody. A step that decides by it holds the order's
    lock."""
    return await fetch_one(
        conn,
        """
        SELECT order_id, state, expires_at, decided_by_kind, decided_by_id, decided_at
        FROM order_confirmation WHERE order_id = %(order)s
        """,
        {"order": order_id},
        Confirmation,
    )


async def decide(
    conn: Connection,
    order: LockedOrder,
    state: Literal[
        ConfirmationState.CONFIRMED,
        ConfirmationState.OUT_OF_STOCK,
        ConfirmationState.TIMED_OUT,
        ConfirmationState.CANCELLED,
    ],
    actor: Actor,
    now: datetime,
) -> None:
    """Of an order that waits: the caller read so under its lock."""
    moved = await has_row(
        conn,
        """
        UPDATE order_confirmation
        SET state = %(state)s, decided_by_kind = %(actor_kind)s,
            decided_by_id = %(actor_id)s, decided_at = %(now)s
        WHERE order_id = %(order)s AND state = %(awaiting)s
        RETURNING order_id
        """,
        {
            "state": state,
            "actor_kind": actor.kind,
            "actor_id": actor.id,
            "now": now,
            "order": order.id,
            "awaiting": ConfirmationState.AWAITING_MERCHANT,
        },
    )
    assert moved, order.id


def may_be_sent(confirmation: Confirmation | None) -> bool:
    """Whether a label may be booked, and so whether what comes after one applies."""
    return confirmation is None or confirmation.state == ConfirmationState.CONFIRMED


def will_not_be_sent(confirmation: Confirmation | None) -> bool:
    if confirmation is None:
        return False
    match confirmation.state:
        case ConfirmationState.AWAITING_MERCHANT | ConfirmationState.CONFIRMED:
            return False
        case (
            ConfirmationState.OUT_OF_STOCK
            | ConfirmationState.TIMED_OUT
            | ConfirmationState.CANCELLED
        ):
            return True
