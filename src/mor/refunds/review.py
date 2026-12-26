"""Refunds as people read them (docs/design-refunds.md §9): an order's, for its
merchant and its buyer; every one, for staff, with those that wait first; and one
with all that happened to it. Nothing here writes.
"""

from dataclasses import dataclass
from datetime import datetime

from postgresql_kit.rows import fetch_all, maybe_value

from mor.checkout.records import SoldLine
from mor.checkout.sessions import session_by_id
from mor.db.connect import Connection
from mor.ids import (
    ActorId,
    CheckoutSessionId,
    MerchantId,
    OrderId,
    PspAccountId,
    PspEventId,
    PspPaymentId,
    PspRefundId,
    RefundId,
)
from mor.messaging.guard import VendorRequestState
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.psp.port import RefundEventKind
from mor.refunds.amounts import RefundPart
from mor.refunds.records import RefundBearer, RefundReason, RefundState
from mor.refunds.requests import RefundUnits
from mor.refunds.store import parts_of


# --- an order's -------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class OrderRefund:
    id: RefundId
    order_id: OrderId
    reason: RefundReason
    state: RefundState
    amount: Money
    lines: tuple[RefundUnits, ...]
    credit_note_number: str | None  # None until issued
    requested_at: datetime


@dataclass(frozen=True, kw_only=True)
class _OrderRefundRow:
    id: RefundId
    order_id: OrderId
    reason: RefundReason
    state: RefundState
    amount_minor: int
    currency: Currency
    credit_note_number: str | None
    requested_at: datetime


async def _order_refund(conn: Connection, row: _OrderRefundRow) -> OrderRefund:
    lines = await fetch_all(
        conn,
        """
        SELECT line_no AS line, quantity FROM refund_line
        WHERE refund_id = %(refund)s AND line_no IS NOT NULL ORDER BY line_no
        """,
        {"refund": row.id},
        RefundUnits,
    )
    return OrderRefund(
        id=row.id,
        order_id=row.order_id,
        reason=row.reason,
        state=row.state,
        amount=Money(row.amount_minor, row.currency),
        lines=tuple(lines),
        credit_note_number=row.credit_note_number,
        requested_at=row.requested_at,
    )


async def refunds_of_order(conn: Connection, order_id: OrderId) -> list[OrderRefund]:
    """Oldest first."""
    rows = await fetch_all(
        conn,
        """
        SELECT r.id, r.order_id, r.reason, r.state, r.amount_minor, r.currency,
               n.number_text AS credit_note_number, r.requested_at
        FROM refund r LEFT JOIN credit_note n ON n.refund_id = r.id
        WHERE r.order_id = %(order)s ORDER BY r.number, r.id
        """,
        {"order": order_id},
        _OrderRefundRow,
    )
    found: list[OrderRefund] = []
    for row in rows:
        found.append(await _order_refund(conn, row))
    return found


async def merchant_refund(
    conn: Connection, merchant_id: MerchantId, refund_id: RefundId
) -> OrderRefund | None:
    """Of the merchant's own order. A second capture's is no merchant's."""
    rows = await fetch_all(
        conn,
        """
        SELECT r.id, r.order_id, r.reason, r.state, r.amount_minor, r.currency,
               n.number_text AS credit_note_number, r.requested_at
        FROM refund r JOIN order_ o ON o.id = r.order_id
        LEFT JOIN credit_note n ON n.refund_id = r.id
        WHERE r.id = %(refund)s AND o.merchant_id = %(merchant)s
        """,
        {"refund": refund_id, "merchant": merchant_id},
        _OrderRefundRow,
    )
    return await _order_refund(conn, rows[0]) if rows else None


# --- every one, for staff -----------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class RefundSummary:
    id: RefundId
    order_id: OrderId | None  # none: a second capture's
    merchant_name: str
    reason: RefundReason
    bearer: RefundBearer | None
    amount_minor: int
    currency: Currency
    state: RefundState
    detail: str | None  # what was last said of its newest try
    tries: int
    requested_at: datetime
    updated_at: datetime


async def recent_refunds(conn: Connection, limit: int) -> list[RefundSummary]:
    """Those a person has to look at first, then those that wait for the PSP, each
    the longest unchanged first; then the newest."""
    return await fetch_all(
        conn,
        """
        SELECT r.id, r.order_id, m.display_name AS merchant_name, r.reason, r.bearer,
               r.amount_minor, r.currency, r.state,
               (SELECT t.detail FROM refund_request t WHERE t.refund_id = r.id
                ORDER BY t.number DESC LIMIT 1) AS detail,
               (SELECT count(*) FROM refund_request t
                WHERE t.refund_id = r.id) AS tries,
               r.requested_at, r.updated_at
        FROM refund r
        JOIN payment_attempt a ON a.id = r.attempt_id
        JOIN checkout_session s ON s.id = a.session_id
        JOIN merchant m ON m.id = s.merchant_id
        ORDER BY (r.state IN ('failed', 'needs_person')) DESC,
                 (r.state IN ('requested', 'pending')) DESC,
                 CASE WHEN r.state <> 'succeeded' THEN r.updated_at END,
                 r.updated_at DESC, r.id DESC
        LIMIT %(limit)s
        """,
        {"limit": limit},
        RefundSummary,
    )


# --- one with its history -------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class RefundFacts:
    id: RefundId
    order_id: OrderId | None
    session_id: CheckoutSessionId
    merchant_name: str
    psp_account_id: PspAccountId
    psp_account_name: str
    provider_payment_id: PspPaymentId | None
    reason: RefundReason
    bearer: RefundBearer | None
    amount_minor: int
    currency: Currency
    state: RefundState
    passed_on_minor: int | None  # what the merchant bears besides the goods
    merchant_amount_minor: int | None  # the same in its own currency
    merchant_currency: Currency | None
    actor_id: ActorId
    requested_at: datetime
    updated_at: datetime


@dataclass(frozen=True, kw_only=True)
class TryMade:
    number: int
    state: VendorRequestState
    outcome: RefundState
    provider_refund_id: PspRefundId | None
    detail: str | None
    actor_id: ActorId
    created_at: datetime


@dataclass(frozen=True, kw_only=True)
class EventHeard:
    vendor_event_id: PspEventId
    provider_refund_id: PspRefundId
    kind: RefundEventKind
    amount_minor: int
    currency: Currency
    failure: str | None
    occurred_at: datetime
    recorded_at: datetime


@dataclass(frozen=True, kw_only=True)
class RefundHistory:
    facts: RefundFacts
    sold: tuple[SoldLine, ...]  # what `parts` number
    parts: tuple[RefundPart, ...]
    tries: tuple[TryMade, ...]  # oldest first
    events: tuple[EventHeard, ...]  # as we stored them
    credit_note_number: str | None


async def refund_history(conn: Connection, refund_id: RefundId) -> RefundHistory | None:
    found = await fetch_all(
        conn,
        """
        SELECT r.id, r.order_id, a.session_id, m.display_name AS merchant_name,
               a.psp_account_id, p.name AS psp_account_name, a.provider_payment_id,
               r.reason, r.bearer, r.amount_minor, r.currency, r.state,
               r.passed_on_minor, r.merchant_amount_minor, r.merchant_currency,
               r.actor_id, r.requested_at, r.updated_at
        FROM refund r
        JOIN payment_attempt a ON a.id = r.attempt_id
        JOIN psp_account p ON p.id = a.psp_account_id
        JOIN checkout_session s ON s.id = a.session_id
        JOIN merchant m ON m.id = s.merchant_id
        WHERE r.id = %(refund)s
        """,
        {"refund": refund_id},
        RefundFacts,
    )
    if not found:
        return None
    facts = found[0]
    session = await session_by_id(conn, facts.session_id)
    assert session is not None, refund_id  # its foreign key
    tries = await fetch_all(
        conn,
        """
        SELECT number, state, outcome, provider_refund_id, detail, actor_id, created_at
        FROM refund_request WHERE refund_id = %(refund)s ORDER BY number
        """,
        {"refund": refund_id},
        TryMade,
    )
    events = await fetch_all(
        conn,
        """
        SELECT vendor_event_id, provider_refund_id, kind, amount_minor, currency,
               failure, occurred_at, recorded_at
        FROM refund_event WHERE refund_id = %(refund)s
        ORDER BY recorded_at, vendor_event_id
        """,
        {"refund": refund_id},
        EventHeard,
    )
    number = await maybe_value(
        conn,
        "SELECT number_text FROM credit_note WHERE refund_id = %(refund)s",
        {"refund": refund_id},
        str,
    )
    return RefundHistory(
        facts=facts,
        sold=session.lines,
        parts=await parts_of(conn, refund_id),
        tries=tuple(tries),
        events=tuple(events),
        credit_note_number=number,
    )
