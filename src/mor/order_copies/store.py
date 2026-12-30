"""Order copies in the database (docs/design-in-shop.md §4). Every step takes the
order's row lock first, and a step that takes the shop's connection takes that before
it. Never commits."""

import random
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from postgresql_kit.rows import (
    all_values,
    fetch_all,
    fetch_one,
    has_row,
    one_row,
    one_value,
)

from mor.audit import Actor
from mor.db.connect import Connection
from mor.ids import (
    MerchantId,
    OrderCopyId,
    OrderCopyRequestId,
    OrderId,
    PaymentAttemptId,
    ProductId,
    ShopConnectionId,
    ShopOrderId,
    ShopVariantId,
    new_uuid7,
)
from mor.messaging.facts import OrderCopyAskedV1
from mor.messaging.guard import DuplicateGuard, VendorRequestState
from mor.messaging.store import append_fact
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.order_copies.records import (
    CopyAsk,
    CopyOperation,
    Keeping,
    LabelBooking,
    LockedCopy,
    OrderCopy,
    OrderCopyState,
)
from mor.orders.store import LockedOrder
from mor.shops import registry
from mor.shops.port import CopyLine
from mor.shops.records import CopyStock, OrderCopies, ShopPlatform


@dataclass(frozen=True, kw_only=True)
class _SoldRow:
    """A line of the order that a shop which gets copies sold."""

    line_no: int
    connection_id: ShopConnectionId
    platform_variant_id: ShopVariantId
    from_stock: bool
    platform: ShopPlatform
    copy_stock: CopyStock | None
    copy_guard: DuplicateGuard | None
    label_booking: LabelBooking


async def _sold_by_shops(
    conn: Connection, attempt_id: PaymentAttemptId
) -> list[_SoldRow]:
    return await fetch_all(
        conn,
        """
        SELECT l.line_no, v.connection_id, v.platform_variant_id,
               EXISTS (
                 SELECT 1 FROM stock_taking t
                 WHERE t.attempt_id = a.id AND t.variant_id = l.variant_id
                   AND t.stock_pool_id IS NOT NULL
               ) AS from_stock,
               p.platform, p.copy_stock, p.copy_guard, s.label_booking
        FROM payment_attempt a
        JOIN checkout_session_line l ON l.session_id = a.session_id
        JOIN shop_variant v ON v.id = l.variant_id
        JOIN shop_connection c ON c.id = v.connection_id
        JOIN shop_app p ON p.id = c.app_id
        JOIN shop_order_setting s ON s.connection_id = c.id
        WHERE a.id = %(attempt)s AND c.write_key IS NOT NULL AND s.copies
          AND NOT EXISTS (
            SELECT 1 FROM shop_order_setting n
            WHERE n.connection_id = s.connection_id AND n.number > s.number
          )
        ORDER BY v.connection_id, l.line_no, s.number
        """,
        {"attempt": attempt_id},
        _SoldRow,
    )


async def ask_copies(
    conn: Connection,
    order_id: OrderId,
    attempt_id: PaymentAttemptId,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> None:
    """In the transaction that makes the order, so before its merchant can answer: one
    for each shop that sold any of it and gets copies."""
    copies: dict[ShopConnectionId, OrderCopyId] = {}
    sold = await _sold_by_shops(conn, attempt_id)
    for line in sold:
        stored: OrderCopies | None = None
        if line.copy_stock is not None and line.copy_guard is not None:
            stored = OrderCopies(line.copy_stock, line.copy_guard)
        promised = registry.order_copies(line.platform, stored)
        if promised is None:
            continue
        copy_id = copies.get(line.connection_id)
        if copy_id is None:
            takes_stock = False
            for other in sold:
                if other.connection_id == line.connection_id and other.from_stock:
                    takes_stock = promised.stock == CopyStock.TAKES_STOCK
            copy_id = OrderCopyId(new_uuid7(now, rng))
            copies[line.connection_id] = copy_id
            await conn.execute(
                """
                INSERT INTO order_copy
                  (id, order_id, connection_id, state, takes_stock, label_booking,
                   had_too_few, created_at, updated_at)
                VALUES (%(id)s, %(order)s, %(connection)s, %(state)s, %(takes)s,
                        %(label)s, false, %(now)s, %(now)s)
                """,
                {
                    "id": copy_id,
                    "order": order_id,
                    "connection": line.connection_id,
                    "state": OrderCopyState.ASKED,
                    "takes": takes_stock,
                    "label": line.label_booking,
                    "now": now,
                },
            )
        await conn.execute(
            """
            INSERT INTO order_copy_line
              (copy_id, line_no, platform_variant_id, from_stock)
            VALUES (%(copy)s, %(line_no)s, %(variant)s, %(from_stock)s)
            """,
            {
                "copy": copy_id,
                "line_no": line.line_no,
                "variant": line.platform_variant_id,
                "from_stock": line.from_stock,
            },
        )
    for copy_id in copies.values():
        await new_ask(conn, copy_id, CopyOperation.CREATE, None, now, rng)
        asked = OrderCopyAskedV1(order_copy_id=copy_id, order_id=order_id)
        await append_fact(conn, asked, actor, now, rng)


async def store_keeping(
    conn: Connection,
    connection_id: ShopConnectionId,
    keeping: Keeping,
    actor: Actor,
    now: datetime,
) -> None:
    """Of each order from now. Under its connection's row lock; the caller is
    `mor.order_copies.settings`, which refuses what the shop cannot have."""
    label_booking = LabelBooking.ONCE_CONFIRMED
    match keeping:
        case Keeping.OURS_ALONE | Keeping.ONCE_CONFIRMED:
            pass
        case Keeping.ONCE_TAKEN:
            label_booking = LabelBooking.ONCE_TAKEN
    await conn.execute(
        """
        INSERT INTO shop_order_setting
          (connection_id, number, copies, label_booking, created_at, actor_kind,
           actor_id)
        VALUES (%(shop)s,
                (SELECT coalesce(max(number), 0) + 1 FROM shop_order_setting
                 WHERE connection_id = %(shop)s),
                %(copies)s, %(label)s, %(now)s, %(actor_kind)s, %(actor_id)s)
        """,
        {
            "shop": connection_id,
            "copies": keeping != Keeping.OURS_ALONE,
            "label": label_booking,
            "now": now,
            "actor_kind": actor.kind,
            "actor_id": actor.id,
        },
    )


# --- reads ---------------------------------------------------------------------------


async def find_copy(conn: Connection, copy_id: OrderCopyId) -> OrderCopy | None:
    """A shop, and the order, of a copy are the same for good."""
    return await fetch_one(
        conn,
        """
        SELECT id, order_id, connection_id, state, takes_stock, shop_order_id,
               made_number, had_too_few, detail
        FROM order_copy WHERE id = %(copy)s
        """,
        {"copy": copy_id},
        OrderCopy,
    )


async def read_copy(conn: Connection, copy_id: OrderCopyId) -> OrderCopy:
    found = await find_copy(conn, copy_id)
    assert found is not None, copy_id
    return found


async def copies_of(conn: Connection, order_id: OrderId) -> list[OrderCopy]:
    return await fetch_all(
        conn,
        """
        SELECT id, order_id, connection_id, state, takes_stock, shop_order_id,
               made_number, had_too_few, detail
        FROM order_copy WHERE order_id = %(order)s ORDER BY id
        """,
        {"order": order_id},
        OrderCopy,
    )


async def copies_of_each(
    conn: Connection, order_ids: Sequence[OrderId]
) -> list[OrderCopy]:
    return await fetch_all(
        conn,
        """
        SELECT id, order_id, connection_id, state, takes_stock, shop_order_id,
               made_number, had_too_few, detail
        FROM order_copy WHERE order_id = ANY(%(orders)s) ORDER BY order_id, id
        """,
        {"orders": list(order_ids)},
        OrderCopy,
    )


async def lock_copy(conn: Connection, copy_id: OrderCopyId) -> LockedCopy:
    """The caller holds its order's lock."""
    return await one_row(
        conn,
        """
        SELECT id, order_id, connection_id, state, takes_stock, shop_order_id,
               made_number, had_too_few, detail
        FROM order_copy WHERE id = %(copy)s FOR UPDATE
        """,
        {"copy": copy_id},
        LockedCopy,
    )


async def lock_copies(conn: Connection, order_id: OrderId) -> list[LockedCopy]:
    """The caller holds the order's lock."""
    return await fetch_all(
        conn,
        """
        SELECT id, order_id, connection_id, state, takes_stock, shop_order_id,
               made_number, had_too_few, detail
        FROM order_copy WHERE order_id = %(order)s ORDER BY id FOR UPDATE
        """,
        {"order": order_id},
        LockedCopy,
    )


@dataclass(frozen=True, kw_only=True)
class _LineRow:
    platform_variant_id: ShopVariantId
    from_stock: bool
    name: str
    quantity: int
    unit_price_minor: int
    currency: Currency


async def copy_lines(conn: Connection, copy: OrderCopy) -> tuple[CopyLine, ...]:
    lines: list[CopyLine] = []
    for row in await fetch_all(
        conn,
        """
        SELECT b.platform_variant_id, b.from_stock, l.name, l.quantity,
               l.unit_price_minor, l.currency
        FROM order_copy_line b
        JOIN order_copy c ON c.id = b.copy_id
        JOIN order_ o ON o.id = c.order_id
        JOIN checkout_session_line l
          ON l.session_id = o.session_id AND l.line_no = b.line_no
        WHERE b.copy_id = %(copy)s
        ORDER BY b.line_no
        """,
        {"copy": copy.id},
        _LineRow,
    ):
        lines.append(
            CopyLine(
                platform_variant_id=row.platform_variant_id,
                name=row.name,
                quantity=row.quantity,
                unit_price=Money(row.unit_price_minor, row.currency),
                takes_stock=copy.takes_stock and row.from_stock,
            )
        )
    return tuple(lines)


async def products_sold(conn: Connection, copy: OrderCopy) -> list[ProductId]:
    """Each that draws on a pool the copy took of, where a variant of it did."""
    found = await all_values(
        conn,
        """
        SELECT DISTINCT d.product_id
        FROM order_ o
        JOIN stock_taking t ON t.attempt_id = o.attempt_id
        LEFT JOIN variant v ON v.id = t.variant_id
        JOIN variant d ON d.stock_pool_id IN (v.stock_pool_id, t.stock_pool_id)
        WHERE o.id = %(order)s AND t.stock_pool_id IS NOT NULL
          AND d.connection_id = %(shop)s
        ORDER BY d.product_id
        """,
        {"order": copy.order_id, "shop": copy.connection_id},
        uuid.UUID,
    )
    return [ProductId(each) for each in found]


async def shops_took_it_all(conn: Connection, order: LockedOrder) -> bool:
    """Whether each thing it sold from stock was taken off by a shop whose merchant
    wants its labels booked then. Of an order that sold any from stock."""
    return not await has_row(
        conn,
        """
        SELECT 1 FROM stock_taking t
        WHERE t.attempt_id = %(attempt)s AND t.stock_pool_id IS NOT NULL
          AND NOT EXISTS (
            SELECT 1 FROM order_copy c
            JOIN order_copy_line b ON b.copy_id = c.id
            JOIN order_ o ON o.id = c.order_id
            JOIN checkout_session_line l
              ON l.session_id = o.session_id AND l.line_no = b.line_no
            WHERE c.order_id = %(order)s AND l.variant_id = t.variant_id
              AND b.from_stock AND c.takes_stock AND c.state = %(made)s
              AND c.label_booking = %(once_taken)s
          )
        """,
        {
            "attempt": order.attempt_id,
            "order": order.id,
            "made": OrderCopyState.MADE,
            "once_taken": LabelBooking.ONCE_TAKEN,
        },
    )


async def copies_left_open(
    conn: Connection, merchant_id: MerchantId
) -> list[OrderCopy]:
    """Those that wait for a person, of all its shops, the oldest first."""
    return await fetch_all(
        conn,
        """
        SELECT c.id, c.order_id, c.connection_id, c.state, c.takes_stock,
               c.shop_order_id, c.made_number, c.had_too_few, c.detail
        FROM order_copy c JOIN shop_connection n ON n.id = c.connection_id
        WHERE n.merchant_id = %(merchant)s AND c.state IN ('needs_person', 'failed')
        ORDER BY c.created_at, c.id
        """,
        {"merchant": merchant_id},
        OrderCopy,
    )


# --- writes --------------------------------------------------------------------------


async def move_copy(
    conn: Connection,
    copy: LockedCopy,
    state: OrderCopyState,
    now: datetime,
    *,
    detail: str | None = None,
) -> None:
    await conn.execute(
        """
        UPDATE order_copy
        SET state = %(state)s, detail = %(detail)s, updated_at = %(now)s
        WHERE id = %(copy)s
        """,
        {"state": state, "detail": detail, "now": now, "copy": copy.id},
    )


async def note_too_few(conn: Connection, copy: LockedCopy) -> None:
    """The shop made none, as it counts too few."""
    await conn.execute(
        "UPDATE order_copy SET had_too_few = true WHERE id = %(copy)s",
        {"copy": copy.id},
    )


async def name_shop_order(
    conn: Connection,
    copy: LockedCopy,
    shop_order_id: ShopOrderId | None,
    now: datetime,
    *,
    detail: str | None,
) -> None:
    """The one to keep while others are looked for. None: every answer was a refusal,
    of which `detail` tells what, or that too few were left (None)."""
    await conn.execute(
        """
        UPDATE order_copy
        SET state = %(state)s, shop_order_id = %(shop_order)s, detail = %(detail)s,
            updated_at = %(now)s
        WHERE id = %(copy)s
        """,
        {
            "state": OrderCopyState.DEDUPLICATING,
            "shop_order": shop_order_id,
            "detail": detail,
            "now": now,
            "copy": copy.id,
        },
    )


async def record_made(
    conn: Connection,
    copy: LockedCopy,
    shop_order_id: ShopOrderId,
    took_stock: bool,
    made_number: int,
    now: datetime,
) -> None:
    await conn.execute(
        """
        UPDATE order_copy
        SET state = %(state)s, shop_order_id = %(shop_order)s, takes_stock = %(took)s,
            made_number = %(number)s, detail = NULL, updated_at = %(now)s
        WHERE id = %(copy)s
        """,
        {
            "state": OrderCopyState.MADE,
            "shop_order": shop_order_id,
            "took": took_stock,
            "number": made_number,
            "now": now,
            "copy": copy.id,
        },
    )


async def record_cancelled(
    conn: Connection, copy: LockedCopy, cancelled_number: int, now: datetime
) -> None:
    await conn.execute(
        """
        UPDATE order_copy
        SET state = %(state)s, cancelled_number = %(number)s, detail = NULL,
            updated_at = %(now)s
        WHERE id = %(copy)s
        """,
        {
            "state": OrderCopyState.CANCELLED,
            "number": cancelled_number,
            "now": now,
            "copy": copy.id,
        },
    )


async def ask_anew(
    conn: Connection,
    copy: LockedCopy,
    takes_stock: bool,
    now: datetime,
    rng: random.Random,
) -> None:
    """The next request for one, of a copy the shop does not have as far as we know."""
    await conn.execute(
        """
        UPDATE order_copy
        SET state = %(state)s, takes_stock = %(takes)s, shop_order_id = NULL,
            detail = NULL, updated_at = %(now)s
        WHERE id = %(copy)s
        """,
        {
            "state": OrderCopyState.ASKED,
            "takes": takes_stock,
            "now": now,
            "copy": copy.id,
        },
    )
    await new_ask(conn, copy.id, CopyOperation.CREATE, None, now, rng)


# --- requests to the shop ------------------------------------------------------------


async def latest_ask(
    conn: Connection, copy_id: OrderCopyId, operation: CopyOperation
) -> CopyAsk | None:
    return await fetch_one(
        conn,
        """
        SELECT id, state, sends, target_shop_order_id FROM order_copy_request
        WHERE copy_id = %(copy)s AND operation = %(operation)s
        ORDER BY number DESC LIMIT 1
        """,
        {"copy": copy_id, "operation": operation},
        CopyAsk,
    )


async def times_sent(conn: Connection, copy_id: OrderCopyId) -> int:
    """How often the shop was asked for one, in every request together."""
    return await one_value(
        conn,
        """
        SELECT coalesce(sum(sends), 0)::int FROM order_copy_request
        WHERE copy_id = %(copy)s AND operation = %(create)s
        """,
        {"copy": copy_id, "create": CopyOperation.CREATE},
        int,
    )


async def new_ask(
    conn: Connection,
    copy_id: OrderCopyId,
    operation: CopyOperation,
    target: ShopOrderId | None,
    now: datetime,
    rng: random.Random,
) -> None:
    """Under the copy's lock, or beside its insert."""
    await conn.execute(
        """
        INSERT INTO order_copy_request
          (id, copy_id, operation, number, target_shop_order_id, state, created_at)
        VALUES (%(id)s, %(copy)s, %(operation)s,
                (SELECT coalesce(max(number), 0) + 1 FROM order_copy_request
                 WHERE copy_id = %(copy)s AND operation = %(operation)s),
                %(target)s, %(state)s, %(now)s)
        """,
        {
            "id": OrderCopyRequestId(new_uuid7(now, rng)),
            "copy": copy_id,
            "operation": operation,
            "target": target,
            "state": VendorRequestState.NOT_SENT,
            "now": now,
        },
    )


async def mark_sent(conn: Connection, ask_id: OrderCopyRequestId) -> None:
    """Committed before the call."""
    await conn.execute(
        "UPDATE order_copy_request SET state = %(sent)s, sends = sends + 1"
        " WHERE id = %(ask)s",
        {"sent": VendorRequestState.SENT, "ask": ask_id},
    )


async def finish_ask(
    conn: Connection,
    ask_id: OrderCopyRequestId,
    state: Literal[VendorRequestState.SUCCEEDED, VendorRequestState.REFUSED],
    now: datetime,
) -> None:
    await conn.execute(
        "UPDATE order_copy_request SET state = %(state)s, completed_at = %(now)s"
        " WHERE id = %(ask)s",
        {"state": state, "now": now, "ask": ask_id},
    )


async def unsend_ask(
    conn: Connection, ask_id: OrderCopyRequestId, before: VendorRequestState
) -> None:
    """The call surely did nothing, so the request stands as before it."""
    await conn.execute(
        "UPDATE order_copy_request SET state = %(before)s WHERE id = %(ask)s",
        {"before": before, "ask": ask_id},
    )
