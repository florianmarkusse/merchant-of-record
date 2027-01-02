"""What a merchant is told of its payouts (docs/design-payouts.md §12): each with the
orders it paid for and what was taken off or added to them. Only reads."""

from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum

from postgresql_kit.rows import fetch_all, fetch_one

from mor.db.connect import Connection
from mor.ids import JournalKey, MerchantId, MerchantPayoutId, OrderId
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.payouts.records import PayoutState


class MovementKind(StrEnum):
    """What moved a merchant's balance for an order."""

    SALE = "sale"
    REFUND = "refund"
    DISPUTE = "dispute"
    CARRIER_DIFFERENCE = "carrier_difference"


@dataclass(frozen=True, kw_only=True)
class Movement:
    """`amount` is below zero where it was taken off."""

    kind: MovementKind
    amount: Money
    recorded_at: datetime


@dataclass(frozen=True, kw_only=True)
class OrderPaid:
    """`amounts`: what the payout paid for it. `movements`: all there ever were, so one
    from after the payout counts in a later one."""

    order_id: OrderId
    amounts: tuple[Money, ...]
    movements: tuple[Movement, ...]


@dataclass(frozen=True, kw_only=True)
class PartTold:
    """`orders` and `earlier` less `reserve` is what was paid, converted: `paid_minor`.
    `earlier`: deductions from orders paid before, and what came back to the balance."""

    currency: Currency
    orders_minor: int
    earlier_minor: int
    reserve_minor: int
    paid_minor: int  # in the currency paid in, a transfer fee not taken off yet


@dataclass(frozen=True, kw_only=True)
class PayoutFacts:
    id: MerchantPayoutId
    month: date
    state: PayoutState
    amount_minor: int
    transfer_fee_minor: int
    currency: Currency
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, kw_only=True)
class PayoutTold:
    facts: PayoutFacts
    parts: tuple[PartTold, ...]
    orders: tuple[OrderPaid, ...]


def movement_kind(key: JournalKey) -> MovementKind:
    """By the key of an order's entry, which begins with what it is of."""
    match key.split(":")[0]:
        case "capture":
            return MovementKind.SALE
        case "refund" | "cancelled":
            return MovementKind.REFUND
        case "dispute-decision":
            return MovementKind.DISPUTE
        case "variance":
            return MovementKind.CARRIER_DIFFERENCE
        case _:
            raise AssertionError(
                f"{key} moves a merchant's balance for no known reason"
            )


@dataclass(frozen=True, kw_only=True)
class _AmountRow:
    order_id: OrderId
    currency: Currency
    amount_minor: int


@dataclass(frozen=True, kw_only=True)
class _MovementRow:
    order_id: OrderId
    key: JournalKey
    currency: Currency
    amount_minor: int
    recorded_at: datetime


async def _orders(conn: Connection, payout_id: MerchantPayoutId) -> list[OrderPaid]:
    amounts = await fetch_all(
        conn,
        """
        SELECT a.order_id, a.currency, a.amount_minor
        FROM merchant_payout_order o
        JOIN merchant_payout_order_amount a ON a.order_id = o.order_id
        WHERE o.payout_id = %(payout)s
        ORDER BY a.order_id, a.currency
        """,
        {"payout": payout_id},
        _AmountRow,
    )
    moved = await fetch_all(
        conn,
        """
        SELECT o.order_id, e.idempotency_key AS key, l.currency,
               -l.amount_minor AS amount_minor, e.recorded_at
        FROM merchant_payout_order o
        JOIN journal_entry e ON e.order_id = o.order_id
        JOIN journal_line l ON l.entry_id = e.id
        WHERE o.payout_id = %(payout)s AND l.account_kind = 'merchant_payable'
        ORDER BY o.order_id, e.recorded_at, e.idempotency_key, e.id, l.line_no
        """,
        {"payout": payout_id},
        _MovementRow,
    )
    paid: dict[OrderId, list[Money]] = {}
    for row in amounts:
        paid.setdefault(row.order_id, []).append(Money(row.amount_minor, row.currency))
    movements: dict[OrderId, list[Movement]] = {}
    for row in moved:
        movements.setdefault(row.order_id, []).append(
            Movement(
                kind=movement_kind(row.key),
                amount=Money(row.amount_minor, row.currency),
                recorded_at=row.recorded_at,
            )
        )
    orders: list[OrderPaid] = []
    for order_id, each in paid.items():
        orders.append(
            OrderPaid(
                order_id=order_id,
                amounts=tuple(each),
                movements=tuple(movements[order_id]),
            )
        )
    return orders


async def _with_orders(conn: Connection, facts: PayoutFacts) -> PayoutTold:
    parts = await fetch_all(
        conn,
        """
        WITH released AS (
          SELECT a.currency, sum(a.amount_minor)::bigint AS amount_minor
          FROM merchant_payout_order o
          JOIN merchant_payout_order_amount a ON a.order_id = o.order_id
          WHERE o.payout_id = %(payout)s
          GROUP BY a.currency
        )
        SELECT p.currency, coalesce(r.amount_minor, 0)::bigint AS orders_minor,
               (p.payable_minor - coalesce(r.amount_minor, 0))::bigint AS earlier_minor,
               p.reserve_minor, p.paid_minor
        FROM merchant_payout_part p LEFT JOIN released r ON r.currency = p.currency
        WHERE p.payout_id = %(payout)s
        ORDER BY p.currency
        """,
        {"payout": facts.id},
        PartTold,
    )
    orders = await _orders(conn, facts.id)
    return PayoutTold(facts=facts, parts=tuple(parts), orders=tuple(orders))


_FACTS = """
    SELECT p.id, r.month, p.state, p.amount_minor, p.transfer_fee_minor, p.currency,
           p.created_at, p.updated_at
    FROM merchant_payout p JOIN merchant_payout_run r ON r.id = p.run_id
"""


async def merchant_payout(
    conn: Connection, merchant_id: MerchantId, payout_id: MerchantPayoutId
) -> PayoutFacts | None:
    """The merchant's own; any other is none."""
    return await fetch_one(
        conn,
        f"{_FACTS} WHERE p.id = %(payout)s AND r.merchant_id = %(merchant)s",
        {"payout": payout_id, "merchant": merchant_id},
        PayoutFacts,
    )


async def merchant_payouts(
    conn: Connection, merchant_id: MerchantId, after: PayoutFacts | None, limit: int
) -> list[PayoutTold]:
    """The newest first, from the one after `after` on."""
    found = await fetch_all(
        conn,
        f"""
        {_FACTS}
        WHERE r.merchant_id = %(merchant)s
          AND (%(after_id)s::uuid IS NULL
               OR (p.created_at, p.id)
                  < (%(after_at)s::timestamptz, %(after_id)s::uuid))
        ORDER BY p.created_at DESC, p.id DESC, r.id
        LIMIT %(limit)s
        """,
        {
            "merchant": merchant_id,
            "after_id": None if after is None else after.id,
            "after_at": None if after is None else after.created_at,
            "limit": limit,
        },
        PayoutFacts,
    )
    payouts: list[PayoutTold] = []
    for facts in found:
        payouts.append(await _with_orders(conn, facts))
    return payouts
