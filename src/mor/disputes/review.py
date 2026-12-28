"""Disputes as people read them (docs/design-disputes.md §4): a merchant's, page by
page; every one, for staff, those that wait for a person first; one with all that
happened to it; and what a dispute left undone elsewhere. Nothing here writes.
"""

from dataclasses import dataclass
from datetime import datetime

from postgresql_kit.rows import fetch_all, fetch_one

from mor.db.connect import Connection
from mor.disputes.answers import (
    DisputeAnswer,
    DisputeStatement,
    answers_of,
    statements_of,
)
from mor.disputes.records import DisputeAnswerOutcome, DisputeBearer, DisputeCause
from mor.ids import (
    ActorId,
    DisputeId,
    MerchantId,
    OrderId,
    PaymentAttemptId,
    PspAccountId,
    PspDisputeId,
    PspEventId,
    PspLineId,
    PspPaymentId,
    ReturnRequestId,
)
from mor.money.currency import Currency
from mor.psp.port import DisputeEventKind, DisputeReason, DisputeStatus, LineType
from mor.returns.requests import REFUND_AFTER
from mor.settlement.records import LineState


@dataclass(frozen=True, kw_only=True)
class DisputeSeen:
    id: DisputeId
    attempt_id: PaymentAttemptId
    order_id: OrderId | None  # none: a second capture's
    merchant_name: str
    psp_account_id: PspAccountId
    psp_account_name: str
    provider_dispute_id: PspDisputeId
    provider_payment_id: PspPaymentId | None
    amount_minor: int
    currency: Currency
    state: DisputeStatus
    reason: DisputeReason
    vendor_reason: str
    respond_by: datetime
    borne_minor: int  # booked as lost now
    recorded_at: datetime
    updated_at: datetime
    answer_outcome: DisputeAnswerOutcome | None  # of our newest answer
    evidence_sent_at: datetime | None  # when the PSP last took evidence of ours
    # The decision on the loss that stands; all none before one:
    decided_bearer: DisputeBearer | None
    decided_cause: DisputeCause | None
    merchant_amount_minor: int | None
    merchant_currency: Currency | None
    # What waits for a person:
    to_answer: bool
    to_decide: bool


# At most one decision joins: the newest on the loss that stands. `to_answer` says in
# SQL what `mor.disputes.answers.answer_blocker` says of evidence, to sort by it.
_SEEN = """
SELECT d.id, d.attempt_id, o.id AS order_id, m.display_name AS merchant_name,
       d.psp_account_id, p.name AS psp_account_name, d.provider_dispute_id,
       a.provider_payment_id, d.amount_minor, d.currency, d.state, d.reason,
       d.vendor_reason, d.respond_by, d.borne_minor, d.recorded_at, d.updated_at,
       (SELECT n.outcome FROM dispute_answer n WHERE n.dispute_id = d.id
        ORDER BY n.number DESC LIMIT 1) AS answer_outcome,
       (SELECT max(n.completed_at) FROM dispute_answer n
        JOIN dispute_evidence e ON e.answer_id = n.id
        WHERE n.dispute_id = d.id AND n.outcome = 'taken') AS evidence_sent_at,
       c.bearer AS decided_bearer, c.cause AS decided_cause, c.merchant_amount_minor,
       c.merchant_currency, w.to_answer, w.to_decide
FROM dispute d
JOIN payment_attempt a ON a.id = d.attempt_id
JOIN psp_account p ON p.id = d.psp_account_id
JOIN checkout_session s ON s.id = a.session_id
JOIN merchant m ON m.id = s.merchant_id
LEFT JOIN order_ o ON o.attempt_id = d.attempt_id
LEFT JOIN dispute_decision c
  ON c.dispute_id = d.id AND c.loss = d.losses AND d.borne_minor > 0
  AND NOT EXISTS (SELECT 1 FROM dispute_decision later
                  WHERE later.dispute_id = c.dispute_id AND later.number > c.number)
CROSS JOIN LATERAL (
  SELECT d.state IN ('inquiry', 'needs_response') AND %(now)s < d.respond_by
           AND NOT EXISTS (
             SELECT 1 FROM dispute_answer n
             WHERE n.dispute_id = d.id
               AND (n.outcome = 'on_its_way'
                    OR n.of_inquiry = (d.state = 'inquiry'))) AS to_answer,
         d.borne_minor > 0 AND c.number IS NULL AS to_decide
) w
"""


async def recent_disputes(
    conn: Connection, now: datetime, limit: int
) -> list[DisputeSeen]:
    """Every one to answer, the nearest deadline first; then every lost one nobody
    decided on, the oldest first; then the newest."""
    return await fetch_all(
        conn,
        f"""
        {_SEEN}
        WHERE w.to_answer OR w.to_decide
           OR d.id IN (SELECT n.id FROM dispute n
                       ORDER BY n.recorded_at DESC, n.id DESC LIMIT %(limit)s)
        ORDER BY w.to_answer DESC, w.to_decide DESC,
                 CASE WHEN w.to_answer THEN d.respond_by END,
                 CASE WHEN w.to_decide THEN d.updated_at END,
                 d.recorded_at DESC, d.id DESC, a.id, p.id, s.id, m.id, o.id,
                 c.dispute_id, c.number
        """,
        {"now": now, "limit": limit},
        DisputeSeen,
    )


async def one_dispute(
    conn: Connection, dispute_id: DisputeId, now: datetime
) -> DisputeSeen | None:
    return await fetch_one(
        conn,
        f"{_SEEN} WHERE d.id = %(dispute)s"
        " ORDER BY a.id, p.id, s.id, m.id, o.id, c.dispute_id, c.number, d.id",
        {"dispute": dispute_id, "now": now},
        DisputeSeen,
    )


# --- a merchant's -------------------------------------------------------------------


@dataclass(frozen=True)
class MerchantDispute:
    """Of the merchant's own order: a second capture's money was never its."""

    seen: DisputeSeen
    statements: tuple[DisputeStatement, ...]


async def _with_statements(
    conn: Connection, seen: list[DisputeSeen]
) -> list[MerchantDispute]:
    found: list[MerchantDispute] = []
    for each in seen:
        said = await statements_of(conn, each.id)
        found.append(MerchantDispute(each, tuple(said)))
    return found


async def disputes_of_order(
    conn: Connection, order_id: OrderId, now: datetime
) -> list[MerchantDispute]:
    """Oldest first."""
    seen = await fetch_all(
        conn,
        f"""
        {_SEEN} WHERE o.id = %(order)s
        ORDER BY d.recorded_at, d.id, a.id, p.id, s.id, m.id, o.id, c.dispute_id,
                 c.number
        """,
        {"order": order_id, "now": now},
        DisputeSeen,
    )
    return await _with_statements(conn, seen)


async def merchant_dispute(
    conn: Connection, merchant_id: MerchantId, dispute_id: DisputeId, now: datetime
) -> MerchantDispute | None:
    seen = await fetch_one(
        conn,
        f"{_SEEN} WHERE d.id = %(dispute)s AND o.merchant_id = %(merchant)s"
        " ORDER BY a.id, p.id, s.id, m.id, o.id, c.dispute_id, c.number, d.id",
        {"dispute": dispute_id, "merchant": merchant_id, "now": now},
        DisputeSeen,
    )
    return None if seen is None else (await _with_statements(conn, [seen]))[0]


async def merchant_disputes(
    conn: Connection,
    merchant_id: MerchantId,
    state: DisputeStatus | None,
    after: DisputeSeen | None,
    now: datetime,
    limit: int,
) -> list[MerchantDispute]:
    """The newest first, from the one after `after` on; of one state, or of all."""
    seen = await fetch_all(
        conn,
        f"""
        {_SEEN}
        WHERE o.merchant_id = %(merchant)s
          AND (%(state)s::dispute_state IS NULL OR d.state = %(state)s::dispute_state)
          AND (%(after_id)s::uuid IS NULL
               OR (d.recorded_at, d.id)
                  < (%(after_at)s::timestamptz, %(after_id)s::uuid))
        ORDER BY d.recorded_at DESC, d.id DESC, a.id, p.id, s.id, m.id, o.id,
                 c.dispute_id, c.number
        LIMIT %(limit)s
        """,
        {
            "merchant": merchant_id,
            "state": state,
            "after_id": None if after is None else after.id,
            "after_at": None if after is None else after.recorded_at,
            "now": now,
            "limit": limit,
        },
        DisputeSeen,
    )
    return await _with_statements(conn, seen)


# --- one with its history -----------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class DisputeEventHeard:
    vendor_event_id: PspEventId
    kind: DisputeEventKind
    amount_minor: int
    vendor_reason: str
    respond_by: datetime
    occurred_at: datetime
    recorded_at: datetime


@dataclass(frozen=True, kw_only=True)
class DecisionMade:
    number: int
    loss: int
    bearer: DisputeBearer
    cause: DisputeCause
    note: str
    lost_minor: int
    fee_minor: int | None
    conversion_fee_minor: int | None
    merchant_amount_minor: int | None
    merchant_currency: Currency | None
    actor_id: ActorId
    decided_at: datetime


@dataclass(frozen=True, kw_only=True)
class DisputeLineSeen:
    id: PspLineId
    account_name: str
    account_id: PspAccountId
    provider_dispute_id: PspDisputeId
    type: LineType
    gross_minor: int
    fee_minor: int
    currency: Currency
    settled_at: datetime
    state: LineState


@dataclass(frozen=True, kw_only=True)
class DisputeHistory:
    seen: DisputeSeen
    events: tuple[DisputeEventHeard, ...]
    answers: tuple[DisputeAnswer, ...]
    statements: tuple[DisputeStatement, ...]
    decisions: tuple[DecisionMade, ...]
    settled: tuple[DisputeLineSeen, ...]


async def dispute_history(
    conn: Connection, dispute_id: DisputeId, now: datetime
) -> DisputeHistory | None:
    """Everything oldest first."""
    seen = await one_dispute(conn, dispute_id, now)
    if seen is None:
        return None
    events = await fetch_all(
        conn,
        """
        SELECT vendor_event_id, kind, amount_minor, vendor_reason, respond_by,
               occurred_at, recorded_at
        FROM dispute_event WHERE dispute_id = %(dispute)s
        ORDER BY occurred_at, vendor_event_id
        """,
        {"dispute": dispute_id},
        DisputeEventHeard,
    )
    decisions = await fetch_all(
        conn,
        """
        SELECT number, loss, bearer, cause, note, lost_minor, fee_minor,
               conversion_fee_minor, merchant_amount_minor, merchant_currency, actor_id,
               decided_at
        FROM dispute_decision WHERE dispute_id = %(dispute)s ORDER BY number
        """,
        {"dispute": dispute_id},
        DecisionMade,
    )
    settled = await fetch_all(
        conn,
        """
        SELECT l.vendor_line_id AS id, a.name AS account_name, l.account_id,
               l.provider_dispute_id, l.type, l.gross_minor, l.fee_minor, l.currency,
               l.settled_at, l.state
        FROM settlement_line l JOIN psp_account a ON a.id = l.account_id
        WHERE l.account_id = %(account)s AND l.provider_dispute_id = %(theirs)s
        ORDER BY l.settled_at, l.id, a.id
        """,
        {"account": seen.psp_account_id, "theirs": seen.provider_dispute_id},
        DisputeLineSeen,
    )
    return DisputeHistory(
        seen=seen,
        events=tuple(events),
        answers=tuple(await answers_of(conn, dispute_id)),
        statements=tuple(await statements_of(conn, dispute_id)),
        decisions=tuple(decisions),
        settled=tuple(settled),
    )


# --- what a dispute left undone -----------------------------------------------------


async def waiting_lines(conn: Connection) -> list[DisputeLineSeen]:
    """Settled, but the PSP never told us that the money moved: its fee is not booked.
    Oldest first."""
    return await fetch_all(
        conn,
        """
        SELECT l.vendor_line_id AS id, a.name AS account_name, l.account_id,
               l.provider_dispute_id, l.type, l.gross_minor, l.fee_minor, l.currency,
               l.settled_at, l.state
        FROM settlement_line l JOIN psp_account a ON a.id = l.account_id
        WHERE l.type IN ('dispute', 'dispute_returned') AND l.state = 'waiting'
        ORDER BY l.settled_at, l.id, a.id
        """,
        {},
        DisputeLineSeen,
    )


@dataclass(frozen=True, kw_only=True)
class RefundLeftOut:
    """An order whose buyer we would refund by ourselves, for a return or as it was
    cancelled, had a lost dispute left enough of its payment."""

    order_id: OrderId
    return_id: ReturnRequestId | None  # none: the order was cancelled
    merchant_name: str
    paid_minor: int
    lost_minor: int  # what the buyer has through their bank
    refunded_minor: int
    currency: Currency


async def refunds_left_out(conn: Connection, now: datetime) -> list[RefundLeftOut]:
    """What `mor.disputes.resuming` asks for again and `refund_blocker` refuses as
    `taken_by_dispute`: due, still owed, and no dispute open."""
    return await fetch_all(
        conn,
        """
        SELECT o.id AS order_id, w.return_id, m.display_name AS merchant_name,
               a.amount_minor AS paid_minor, x.lost_minor, x.refunded_minor, a.currency
        FROM order_ o
        JOIN payment_attempt a ON a.id = o.attempt_id
        JOIN merchant m ON m.id = o.merchant_id
        CROSS JOIN LATERAL (
          SELECT coalesce(sum(d.amount_minor)
                          FILTER (WHERE d.state IN ('lost', 'accepted')), 0)::bigint
                   AS lost_minor,
                 count(*) FILTER (WHERE d.state IN ('needs_response', 'under_review'))
                   AS open,
                 (SELECT coalesce(sum(f.amount_minor), 0)::bigint FROM refund f
                  WHERE f.attempt_id = o.attempt_id) AS refunded_minor
          FROM dispute d WHERE d.attempt_id = o.attempt_id
        ) x
        JOIN (
          SELECT s.order_id, NULL::uuid AS return_id
          FROM shipment s
          WHERE s.return_id IS NULL AND s.booking_state = 'cancelled'
            AND EXISTS (
              SELECT 1 FROM order_ k
              JOIN checkout_session_line sold ON sold.session_id = k.session_id
              WHERE k.id = s.order_id
                AND sold.quantity > (
                  SELECT coalesce(sum(b.quantity), 0)
                  FROM refund_line b JOIN refund g ON g.id = b.refund_id
                  WHERE g.order_id = k.id AND b.line_no = sold.line_no))
          UNION
          SELECT c.order_id, NULL::uuid AS return_id
          FROM order_confirmation c
          WHERE c.state IN ('out_of_stock', 'timed_out', 'cancelled')
            AND NOT EXISTS (SELECT 1 FROM refund f WHERE f.order_id = c.order_id)
          UNION
          SELECT r.order_id, r.id AS return_id
          FROM return_request r LEFT JOIN shipment s ON s.return_id = r.id
          WHERE r.state = 'approved'
            AND NOT EXISTS (SELECT 1 FROM refund f WHERE f.return_id = r.id)
            AND (NOT r.goes_back OR s.tracking_status = 'delivered'
                 OR (s.tracking_status <> 'none' AND r.requested_at <= %(due)s))
            AND EXISTS (
              SELECT 1 FROM order_ k
              JOIN return_line l ON l.return_id = r.id
              JOIN checkout_session_line sold
                ON sold.session_id = k.session_id AND sold.line_no = l.line_no
              WHERE k.id = r.order_id
                AND sold.quantity > (
                  SELECT coalesce(sum(b.quantity), 0)
                  FROM refund_line b JOIN refund g ON g.id = b.refund_id
                  WHERE g.order_id = k.id AND b.line_no = l.line_no))
        ) w ON w.order_id = o.id
        WHERE x.lost_minor > 0 AND x.open = 0
        ORDER BY o.paid_at, o.id, w.return_id, a.id, m.id
        """,
        {"due": now - REFUND_AFTER},
        RefundLeftOut,
    )
