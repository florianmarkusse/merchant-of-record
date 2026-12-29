"""Orders in the database (docs/design-payments.md §5, §6.1). Persistence
functions take the connection first and never commit."""

from dataclasses import dataclass
from datetime import datetime
from typing import NewType

from postgresql_kit.rows import fetch_one, one_row
from psycopg.rows import class_row

from mor.db.connect import Connection
from mor.ids import (
    CheckoutAddressId,
    CheckoutSessionId,
    MerchantId,
    OrderId,
    PaymentAttemptId,
    QuoteId,
)


@dataclass(frozen=True, kw_only=True)
class Order:
    id: OrderId
    session_id: CheckoutSessionId
    attempt_id: PaymentAttemptId
    merchant_id: MerchantId
    quote_id: QuoteId
    option_no: int
    address_id: CheckoutAddressId
    paid_at: datetime
    buyer_token: str  # the order page's link: a bearer token


# A row read under its row lock (`SELECT … FOR UPDATE`), made only by
# the lock function: the functions that change the row take this type, so
# pyright refuses a read-then-write on a row read without its lock
# (docs/design-messaging.md §5). It says the row was locked when
# read, not that the transaction holding the lock is still open.
LockedOrder = NewType("LockedOrder", Order)


_ORDER_COLUMNS = """
id, session_id, attempt_id, merchant_id, quote_id, option_no, address_id,
paid_at, buyer_token
"""


async def order_by_token(conn: Connection, buyer_token: str) -> Order | None:
    async with conn.cursor(row_factory=class_row(Order)) as cur:
        await cur.execute(
            f"""
            SELECT {_ORDER_COLUMNS}
            FROM order_ WHERE buyer_token = %(buyer_token)s
            """,
            {"buyer_token": buyer_token},
        )
        return await cur.fetchone()


async def order_by_session(
    conn: Connection, session_id: CheckoutSessionId
) -> Order | None:
    async with conn.cursor(row_factory=class_row(Order)) as cur:
        await cur.execute(
            f"""
            SELECT {_ORDER_COLUMNS}
            FROM order_ WHERE session_id = %(session_id)s
            """,
            {"session_id": session_id},
        )
        return await cur.fetchone()


async def order_by_attempt(
    conn: Connection, attempt_id: PaymentAttemptId
) -> Order | None:
    """A second capture has no order."""
    return await fetch_one(
        conn,
        f"SELECT {_ORDER_COLUMNS} FROM order_ WHERE attempt_id = %(attempt)s",
        {"attempt": attempt_id},
        Order,
    )


async def read_order(
    conn: Connection, merchant_id: MerchantId, order_id: OrderId
) -> Order | None:
    """The merchant's own order; another merchant's reads as none."""
    async with conn.cursor(row_factory=class_row(Order)) as cur:
        await cur.execute(
            f"""
            SELECT {_ORDER_COLUMNS}
            FROM order_ WHERE id = %(order_id)s AND merchant_id = %(merchant_id)s
            """,
            {"order_id": order_id, "merchant_id": merchant_id},
        )
        return await cur.fetchone()


async def lock_order(conn: Connection, order_id: OrderId) -> LockedOrder:
    """The order under its row lock, for a step that adds to it.

    `FOR NO KEY UPDATE`: a step that holds only a shipment may have its foreign keys
    checked (PostgreSQL does at a second update of a row in one transaction), and would
    wait here while a step with the order waits for the shipment. An order is never
    deleted nor its id changed, and what names one (a shipment, a return, a refund, an
    invoice) is inserted under this lock."""
    found = await one_row(
        conn,
        f"""
        SELECT {_ORDER_COLUMNS}
        FROM order_ WHERE id = %(order_id)s FOR NO KEY UPDATE
        """,
        {"order_id": order_id},
        Order,
    )
    return LockedOrder(found)
