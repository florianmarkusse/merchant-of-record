"""A merchant's storefront orders, as it and we see them (docs/design-storefront.md §7).
Reads only."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from postgresql_kit.rows import fetch_all, one_row

from mor.db.connect import Connection
from mor.ids import MerchantId, MerchantSku, OrderId
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.orders.records import ConfirmationState
from mor.shipments.records import (
    BookingState,
    CancellationState,
    TrackingStatus,
)


@dataclass(frozen=True, kw_only=True)
class SoldUnits:
    name: str
    merchant_sku: MerchantSku
    quantity: int
    price: Money  # one unit's


@dataclass(frozen=True, kw_only=True)
class OrderStanding:
    order_id: OrderId
    paid_at: datetime
    confirmation: ConfirmationState | None  # None: it waited for nobody
    confirm_by: datetime | None
    booking_state: BookingState | None  # None: no shipment, or not made yet
    tracking_status: TrackingStatus | None
    cancellation: CancellationState | None


@dataclass(frozen=True)
class StorefrontOrder:
    standing: OrderStanding
    lines: tuple[SoldUnits, ...]


@dataclass(frozen=True, kw_only=True)
class _LineRow:
    order_id: OrderId
    name: str
    merchant_sku: MerchantSku
    quantity: int
    unit_price_minor: int
    currency: Currency


async def _with_lines(
    conn: Connection, standings: Sequence[OrderStanding]
) -> tuple[StorefrontOrder, ...]:
    lines: dict[OrderId, list[SoldUnits]] = {}
    for standing in standings:
        lines[standing.order_id] = []
    for row in await fetch_all(
        conn,
        """
        SELECT o.id AS order_id, l.name, l.merchant_sku, l.quantity,
               l.unit_price_minor, l.currency
        FROM order_ o JOIN checkout_session_line l ON l.session_id = o.session_id
        WHERE o.id = ANY(%(orders)s)
        ORDER BY o.id, l.session_id, l.line_no
        """,
        {"orders": list(lines)},
        _LineRow,
    ):
        lines[row.order_id].append(
            SoldUnits(
                name=row.name,
                merchant_sku=row.merchant_sku,
                quantity=row.quantity,
                price=Money(row.unit_price_minor, row.currency),
            )
        )
    found: list[StorefrontOrder] = []
    for standing in standings:
        found.append(StorefrontOrder(standing, tuple(lines[standing.order_id])))
    return tuple(found)


async def waiting_orders(
    conn: Connection, merchant_id: MerchantId
) -> tuple[StorefrontOrder, ...]:
    """Those that wait for the merchant, the one that ends first on top."""
    standings = await fetch_all(
        conn,
        """
        SELECT o.id AS order_id, o.paid_at, c.state AS confirmation,
               c.expires_at AS confirm_by,
               NULL::shipment_booking_state AS booking_state,
               NULL::shipment_tracking_status AS tracking_status,
               NULL::shipment_cancellation_state AS cancellation
        FROM order_confirmation c JOIN order_ o ON o.id = c.order_id
        WHERE o.merchant_id = %(merchant)s AND c.state = 'awaiting_merchant'
        ORDER BY c.expires_at, o.id
        """,
        {"merchant": merchant_id},
        OrderStanding,
    )
    return await _with_lines(conn, standings)


async def other_orders(
    conn: Connection, merchant_id: MerchantId, most: int
) -> tuple[StorefrontOrder, ...]:
    """The newest of the rest. An order of the API names no variant of a shop."""
    standings = await fetch_all(
        conn,
        """
        SELECT o.id AS order_id, o.paid_at, c.state AS confirmation,
               c.expires_at AS confirm_by, s.booking_state, s.tracking_status,
               x.state AS cancellation
        FROM order_ o
        LEFT JOIN order_confirmation c ON c.order_id = o.id
        LEFT JOIN shipment s ON s.order_id = o.id AND s.sequence = 0
        LEFT JOIN shipment_cancellation x ON x.shipment_id = s.id
        WHERE o.merchant_id = %(merchant)s
          AND c.state IS DISTINCT FROM 'awaiting_merchant'
          AND EXISTS (SELECT 1 FROM checkout_session_line l
                      WHERE l.session_id = o.session_id AND l.variant_id IS NOT NULL)
        ORDER BY o.paid_at DESC, o.id DESC LIMIT %(most)s
        """,
        {"merchant": merchant_id, "most": most},
        OrderStanding,
    )
    return await _with_lines(conn, standings)


@dataclass(frozen=True, kw_only=True)
class ConfirmationCounts:
    """What staff follow up with a merchant."""

    waiting: int
    confirmed: int
    out_of_stock: int
    timed_out: int
    held_back: int  # variants whose pool is not sold from until its count changes


async def confirmation_counts(
    conn: Connection, merchant_id: MerchantId
) -> ConfirmationCounts:
    return await one_row(
        conn,
        """
        SELECT count(*) FILTER (WHERE c.state = 'awaiting_merchant') AS waiting,
               count(*) FILTER (WHERE c.state = 'confirmed') AS confirmed,
               count(*) FILTER (WHERE c.state = 'out_of_stock') AS out_of_stock,
               count(*) FILTER (WHERE c.state = 'timed_out') AS timed_out,
               (SELECT count(*)
                FROM variant v JOIN product p ON p.id = v.product_id
                WHERE p.merchant_id = %(merchant)s AND EXISTS (
                  SELECT 1 FROM stock_hold h
                  WHERE h.stock_pool_id = v.stock_pool_id AND h.released_at IS NULL
                ))
                 AS held_back
        FROM order_confirmation c JOIN order_ o ON o.id = c.order_id
        WHERE o.merchant_id = %(merchant)s
        """,
        {"merchant": merchant_id},
        ConfirmationCounts,
    )
