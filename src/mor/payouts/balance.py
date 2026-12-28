"""What we owe a merchant and how much of it may be paid now (docs/design-payouts.md
§2), from the ledger's entries, which name their order.

Orders and amounts are read in one statement, so from one snapshot. In two, a refund
that commits between them would be missing from the balance and still release its order,
and we would pay too much. So no lock is needed to look, and a refund that commits after
it is as one made just after a payout.

Orders a payout has taken stay released, so the query sums them, with what the payout
runs moved themselves, into one amount per currency.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from postgresql_kit.rows import fetch_all

from mor.db.connect import Connection
from mor.ids import MerchantId, OrderId, ShipmentId
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.payouts.release import (
    Held,
    OrderFacts,
    ParcelFacts,
    Releasable,
    Release,
    release_of,
)
from mor.shipments.records import BookingState, PollingState, TrackingStatus


@dataclass(frozen=True, kw_only=True)
class OrderOwed:
    order_id: OrderId
    shipment_id: ShipmentId | None
    paid_at: datetime
    owed: tuple[Money, ...]  # one per currency; negative once more was deducted
    release: Release


@dataclass(frozen=True, kw_only=True)
class CurrencyBalance:
    """`payable` is `owed` less `held`, and below zero what the merchant owes us."""

    currency: Currency
    owed_minor: int
    held_minor: int
    payable_minor: int


@dataclass(frozen=True)
class MerchantBalance:
    """`rest` is what no order below accounts for: deductions from orders paid out
    before, and what a run gave back or carried over."""

    currencies: tuple[CurrencyBalance, ...]
    orders: tuple[OrderOwed, ...]  # that no payout took yet, the latest paid first
    rest: tuple[Money, ...]


def held_of(owed_minor: int, release: Release) -> int:
    """An order that is held holds what is left of its own money. One whose deductions
    outgrew its price holds nothing: the rest comes off what the others bring in."""
    match release:
        case Releasable():
            return 0
        case Held():
            return max(0, owed_minor)


def sum_balances(
    orders: Sequence[OrderOwed], rest: Sequence[Money]
) -> tuple[CurrencyBalance, ...]:
    """In the currencies' own order."""
    balances: list[CurrencyBalance] = []
    for currency in Currency:
        owed = 0
        held = 0
        seen = False
        for amount in rest:
            if amount.currency == currency:
                seen = True
                owed += amount.amount_minor
        for order in orders:
            for amount in order.owed:
                if amount.currency == currency:
                    seen = True
                    owed += amount.amount_minor
                    held += held_of(amount.amount_minor, order.release)
        if seen:
            balances.append(
                CurrencyBalance(
                    currency=currency,
                    owed_minor=owed,
                    held_minor=held,
                    payable_minor=owed - held,
                )
            )
    return tuple(balances)


@dataclass(frozen=True, kw_only=True)
class _OrderRow:
    order_id: OrderId | None  # none: the rest
    paid_at: datetime | None
    currency: Currency
    owed_minor: int
    shipment_id: ShipmentId | None
    booking_state: BookingState | None
    tracking_status: TrackingStatus | None
    return_window_ends_at: datetime | None
    polling_state: PollingState | None
    will_not_be_sent: bool
    refunded_as_cancelled: bool
    refunded_as_undelivered: bool
    return_undecided: bool
    return_unrefunded: bool
    dispute_open: bool
    loss_undecided: bool
    loss_decided: bool
    settled: bool
    in_bank: bool


async def _order_rows(conn: Connection, merchant_id: MerchantId) -> list[_OrderRow]:
    """A row per order and currency, and one per currency for the rest. Every order has
    its capture's entry."""
    return await fetch_all(
        conn,
        """
        WITH moved AS (
          SELECT CASE WHEN t.order_id IS NULL THEN e.order_id END AS order_id,
                 l.currency, l.amount_minor
          FROM journal_line l JOIN journal_entry e ON e.id = l.entry_id
          LEFT JOIN merchant_payout_order t ON t.order_id = e.order_id
          WHERE l.account_kind = 'merchant_payable'
            AND l.account_scope = %(merchant)s::text
        ), owed AS (
          SELECT m.order_id, m.currency, -sum(m.amount_minor)::bigint AS owed_minor
          FROM moved m
          GROUP BY m.order_id, m.currency
        )
        SELECT w.order_id, o.paid_at, w.currency, w.owed_minor,
               s.id AS shipment_id, s.booking_state, s.tracking_status,
               s.return_window_ends_at, s.polling_state,
               EXISTS (SELECT 1 FROM order_confirmation c
                       WHERE c.order_id = o.id
                         AND c.state IN ('out_of_stock', 'timed_out', 'cancelled'))
                 AS will_not_be_sent,
               EXISTS (SELECT 1 FROM refund r
                       WHERE r.order_id = o.id
                         AND r.reason IN ('cancelled', 'out_of_stock'))
                 AS refunded_as_cancelled,
               EXISTS (SELECT 1 FROM refund r
                       WHERE r.order_id = o.id
                         AND r.reason IN ('lost', 'undeliverable'))
                 AS refunded_as_undelivered,
               EXISTS (SELECT 1 FROM return_request q
                       WHERE q.order_id = o.id AND q.state = 'requested')
                 AS return_undecided,
               EXISTS (SELECT 1 FROM return_request q
                       WHERE q.order_id = o.id AND q.state = 'approved'
                         AND NOT EXISTS (SELECT 1 FROM refund r
                                         WHERE r.return_id = q.id))
                 AS return_unrefunded,
               EXISTS (SELECT 1 FROM dispute d
                       WHERE d.attempt_id = o.attempt_id
                         AND d.state IN ('needs_response', 'under_review'))
                 AS dispute_open,
               EXISTS (SELECT 1 FROM dispute d
                       WHERE d.attempt_id = o.attempt_id AND d.borne_minor > 0
                         AND NOT EXISTS (SELECT 1 FROM dispute_decision c
                                         WHERE c.dispute_id = d.id
                                           AND c.loss = d.losses))
                 AS loss_undecided,
               EXISTS (SELECT 1 FROM dispute d
                       JOIN dispute_decision c
                         ON c.dispute_id = d.id AND c.loss = d.losses
                       WHERE d.attempt_id = o.attempt_id AND d.borne_minor > 0)
                 AS loss_decided,
               EXISTS (SELECT 1 FROM settlement_line l
                       WHERE l.attempt_id = o.attempt_id AND l.type = 'capture'
                         AND l.state = 'booked')
                 AS settled,
               EXISTS (SELECT 1 FROM settlement_line l
                       JOIN settlement_payout p
                         ON p.account_id = l.account_id
                        AND p.vendor_payout_id = l.vendor_payout_id
                       JOIN bank_match m ON m.payout_id = p.id
                       WHERE l.attempt_id = o.attempt_id AND l.type = 'capture'
                         AND l.state = 'booked')
                 AS in_bank
        FROM owed w
        LEFT JOIN order_ o ON o.id = w.order_id
        LEFT JOIN shipment s ON s.order_id = o.id AND s.sequence = 0
        ORDER BY o.paid_at DESC, w.order_id DESC, w.currency
        """,
        {"merchant": merchant_id},
        _OrderRow,
    )


def _facts(row: _OrderRow) -> OrderFacts:
    parcel: ParcelFacts | None = None
    if row.shipment_id is not None:
        # Columns of the shipment that are never empty.
        assert row.booking_state is not None, row.shipment_id
        assert row.tracking_status is not None, row.shipment_id
        assert row.polling_state is not None, row.shipment_id
        parcel = ParcelFacts(
            booking_state=row.booking_state,
            tracking_status=row.tracking_status,
            return_window_ends_at=row.return_window_ends_at,
            polling_state=row.polling_state,
        )
    return OrderFacts(
        parcel=parcel,
        will_not_be_sent=row.will_not_be_sent,
        refunded_as_cancelled=row.refunded_as_cancelled,
        refunded_as_undelivered=row.refunded_as_undelivered,
        return_undecided=row.return_undecided,
        return_unrefunded=row.return_unrefunded,
        dispute_open=row.dispute_open,
        loss_undecided=row.loss_undecided,
        loss_decided=row.loss_decided,
        settled=row.settled,
        in_bank=row.in_bank,
    )


async def merchant_balance(
    conn: Connection, merchant_id: MerchantId, now: datetime
) -> MerchantBalance:
    orders: list[OrderOwed] = []
    rest: list[Money] = []
    for row in await _order_rows(conn, merchant_id):
        amount = Money(row.owed_minor, row.currency)
        if row.order_id is None:
            rest.append(amount)
            continue
        assert row.paid_at is not None, row.order_id  # an order's, never empty
        if orders and orders[-1].order_id == row.order_id:
            before = orders.pop()
            amounts = (*before.owed, amount)
        else:
            amounts = (amount,)
        orders.append(
            OrderOwed(
                order_id=row.order_id,
                shipment_id=row.shipment_id,
                paid_at=row.paid_at,
                owed=amounts,
                release=release_of(_facts(row), now),
            )
        )
    return MerchantBalance(sum_balances(orders, rest), tuple(orders), tuple(rest))
