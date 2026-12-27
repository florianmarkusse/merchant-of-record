"""Returns as people read them (docs/design-refunds.md §9): an order's, for its buyer
and its merchant; a merchant's, page by page; every one, for staff, those that wait for
a person first; and a return's label. What is decided is the
return's own, where its parcel is its shipment's, and the money its refund's: all three
are read together here. Nothing here writes.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from postgresql_kit.rows import fetch_all, fetch_one

from mor.audit import ActorKind
from mor.db.connect import Connection
from mor.ids import (
    ActorId,
    CarrierCode,
    CheckoutSessionId,
    MerchantId,
    OrderId,
    RefundId,
    ReturnRequestId,
    ShipmentId,
    TrackingNumber,
)
from mor.refunds.records import RefundReason
from mor.returns.records import ReturnReason, ReturnState, ReturnUnits
from mor.returns.store import return_reason
from mor.shipments.records import BookingState, DocumentKind, TrackingStatus
from mor.shipments.store import Document


@dataclass(frozen=True, kw_only=True)
class ReturnParcel:
    id: ShipmentId
    carrier: CarrierCode
    booking: BookingState
    tracking: TrackingStatus
    tracking_number: TrackingNumber | None


@dataclass(frozen=True, kw_only=True)
class ReturnSeen:
    id: ReturnRequestId
    order_id: OrderId
    session_id: CheckoutSessionId  # whose lines the units are of
    merchant_name: str
    number: int
    reason: ReturnReason
    explanation: str
    state: ReturnState
    goes_back: bool  # or the buyer keeps the goods
    units: tuple[ReturnUnits, ...]
    answer_due_at: datetime | None
    closes_at: datetime | None
    requested_at: datetime
    rejected_because: str | None
    asked_by: ActorKind
    decided_by: ActorId | None
    decided_at: datetime | None
    parcel: ReturnParcel | None  # none: it stays, or has no shipment yet
    refund_id: RefundId | None  # made for this return
    owed: bool  # some of its units are not refunded, for whatever reason
    # What waits for a person:
    answer_overdue: bool  # a claim the merchant let pass
    no_label: bool  # none could be booked, with units still owed
    sent_after_close: bool  # with units still owed


@dataclass(frozen=True, kw_only=True)
class _SeenRow:
    id: ReturnRequestId
    order_id: OrderId
    session_id: CheckoutSessionId
    merchant_name: str
    number: int
    reason: RefundReason
    explanation: str
    state: ReturnState
    goes_back: bool
    answer_due_at: datetime | None
    closes_at: datetime | None
    requested_at: datetime
    rejected_because: str | None
    asked_by: ActorKind
    decided_by: ActorId | None
    decided_at: datetime | None
    shipment_id: ShipmentId | None
    carrier: CarrierCode | None
    booking_state: BookingState | None
    tracking_status: TrackingStatus | None
    tracking_number: TrackingNumber | None
    refund_id: RefundId | None
    owed: bool
    answer_overdue: bool
    no_label: bool
    sent_after_close: bool


# `return_id` is unique on a shipment and on a refund.
_SEEN = """
SELECT r.id, r.order_id, o.session_id, m.display_name AS merchant_name, r.number,
       r.reason, r.explanation, r.state, r.goes_back, r.answer_due_at, r.closes_at,
       r.requested_at, r.rejected_because, r.actor_kind AS asked_by,
       r.decided_by_id AS decided_by, r.decided_at, s.id AS shipment_id, s.carrier,
       s.booking_state, s.tracking_status, s.tracking_number, f.id AS refund_id,
       u.owed, w.answer_overdue, w.no_label, w.sent_after_close
FROM return_request r
JOIN order_ o ON o.id = r.order_id
JOIN merchant m ON m.id = o.merchant_id
LEFT JOIN shipment s ON s.return_id = r.id
LEFT JOIN refund f ON f.return_id = r.id
CROSS JOIN LATERAL (
  SELECT EXISTS (
    SELECT 1
    FROM return_line l
    JOIN checkout_session_line sold
      ON sold.session_id = o.session_id AND sold.line_no = l.line_no
    WHERE l.return_id = r.id
      AND sold.quantity > (
        SELECT coalesce(sum(b.quantity), 0)
        FROM refund_line b JOIN refund g ON g.id = b.refund_id
        WHERE g.order_id = r.order_id AND b.line_no = l.line_no)
  ) AS owed
) u
CROSS JOIN LATERAL (
  SELECT r.state = 'requested' AND r.answer_due_at <= %(now)s AS answer_overdue,
         r.state = 'approved' AND f.id IS NULL AND u.owed
           AND coalesce(s.booking_state IN ('label_failed', 'needs_person'), false)
           AS no_label,
         r.state = 'closed' AND u.owed
           AND coalesce(s.tracking_status <> 'none', false) AS sent_after_close
) w
"""


@dataclass(frozen=True)
class _Line:
    return_id: ReturnRequestId
    line_no: int
    quantity: int


def _parcel(row: _SeenRow) -> ReturnParcel | None:
    if row.shipment_id is None:
        return None
    assert row.carrier is not None  # all of one shipment
    assert row.booking_state is not None
    assert row.tracking_status is not None
    return ReturnParcel(
        id=row.shipment_id,
        carrier=row.carrier,
        booking=row.booking_state,
        tracking=row.tracking_status,
        tracking_number=row.tracking_number,
    )


async def _with_units(conn: Connection, rows: Sequence[_SeenRow]) -> list[ReturnSeen]:
    ids: list[ReturnRequestId] = []
    for row in rows:
        ids.append(row.id)
    lines = await fetch_all(
        conn,
        """
        SELECT return_id, line_no, quantity FROM return_line
        WHERE return_id = ANY(%(ids)s) ORDER BY return_id, line_no
        """,
        {"ids": ids},
        _Line,
    )
    units: dict[ReturnRequestId, list[ReturnUnits]] = {}
    for line in lines:
        units.setdefault(line.return_id, []).append(
            ReturnUnits(line.line_no, line.quantity)
        )
    seen: list[ReturnSeen] = []
    for row in rows:
        seen.append(
            ReturnSeen(
                id=row.id,
                order_id=row.order_id,
                session_id=row.session_id,
                merchant_name=row.merchant_name,
                number=row.number,
                reason=return_reason(row.reason),
                explanation=row.explanation,
                state=row.state,
                goes_back=row.goes_back,
                units=tuple(units[row.id]),
                answer_due_at=row.answer_due_at,
                closes_at=row.closes_at,
                requested_at=row.requested_at,
                rejected_because=row.rejected_because,
                asked_by=row.asked_by,
                decided_by=row.decided_by,
                decided_at=row.decided_at,
                parcel=_parcel(row),
                refund_id=row.refund_id,
                owed=row.owed,
                answer_overdue=row.answer_overdue,
                no_label=row.no_label,
                sent_after_close=row.sent_after_close,
            )
        )
    return seen


async def returns_of_order(
    conn: Connection, order_id: OrderId, now: datetime
) -> list[ReturnSeen]:
    """In their numbers' order."""
    rows = await fetch_all(
        conn,
        f"{_SEEN} WHERE r.order_id = %(order_id)s ORDER BY r.number, r.id, s.id, f.id",
        {"order_id": order_id, "now": now},
        _SeenRow,
    )
    return await _with_units(conn, rows)


async def merchant_returns(
    conn: Connection,
    merchant_id: MerchantId,
    state: ReturnState | None,
    after: ReturnSeen | None,
    now: datetime,
    limit: int,
) -> list[ReturnSeen]:
    """The newest first, from the one after `after` on; of one state, or of all."""
    rows = await fetch_all(
        conn,
        f"""
        {_SEEN}
        WHERE o.merchant_id = %(merchant_id)s
          AND (%(state)s::return_state IS NULL OR r.state = %(state)s::return_state)
          AND (%(after_id)s::uuid IS NULL
               OR (r.requested_at, r.id)
                  < (%(after_at)s::timestamptz, %(after_id)s::uuid))
        ORDER BY r.requested_at DESC, r.id DESC, s.id, f.id
        LIMIT %(limit)s
        """,
        {
            "merchant_id": merchant_id,
            "state": state,
            "after_id": None if after is None else after.id,
            "after_at": None if after is None else after.requested_at,
            "now": now,
            "limit": limit,
        },
        _SeenRow,
    )
    return await _with_units(conn, rows)


async def merchant_return(
    conn: Connection, merchant_id: MerchantId, return_id: ReturnRequestId, now: datetime
) -> ReturnSeen | None:
    """Of the merchant's own order."""
    row = await fetch_one(
        conn,
        f"{_SEEN} WHERE r.id = %(return_id)s AND o.merchant_id = %(merchant_id)s",
        {"return_id": return_id, "merchant_id": merchant_id, "now": now},
        _SeenRow,
    )
    return None if row is None else (await _with_units(conn, [row]))[0]


async def one_return(
    conn: Connection, return_id: ReturnRequestId, now: datetime
) -> ReturnSeen | None:
    row = await fetch_one(
        conn,
        f"{_SEEN} WHERE r.id = %(return_id)s",
        {"return_id": return_id, "now": now},
        _SeenRow,
    )
    return None if row is None else (await _with_units(conn, [row]))[0]


async def recent_returns(
    conn: Connection, now: datetime, limit: int
) -> list[ReturnSeen]:
    """Every return that waits for a person, the oldest first; then those whose parcel
    the carrier lost, brought back to the buyer or destroyed, which wait on nobody; then
    the newest."""
    rows = await fetch_all(
        conn,
        f"""
        {_SEEN}
        CROSS JOIN LATERAL (
          SELECT w.answer_overdue OR w.no_label OR w.sent_after_close AS waits,
                 coalesce(s.tracking_status IN ('lost', 'returned', 'destroyed'), false)
                   AS never_came
        ) x
        WHERE x.waits OR x.never_came
           OR r.id IN (SELECT n.id FROM return_request n
                       ORDER BY n.requested_at DESC, n.id DESC LIMIT %(limit)s)
        ORDER BY x.waits DESC, x.never_came DESC,
                 CASE WHEN x.waits THEN r.requested_at END,
                 r.requested_at DESC, r.id DESC, s.id, f.id
        """,
        {"now": now, "limit": limit},
        _SeenRow,
    )
    return await _with_units(conn, rows)


async def return_label(
    conn: Connection, order_id: OrderId, number: int
) -> Document | None:
    """The label the buyer prints, for as long as a parcel may leave with it."""
    return await fetch_one(
        conn,
        """
        SELECT d.content_type, d.body
        FROM shipment_document d
        JOIN shipment s ON s.id = d.shipment_id
        JOIN return_request r ON r.id = s.return_id
        WHERE r.order_id = %(order_id)s AND r.number = %(number)s
          AND r.state = %(approved)s AND s.booking_state = %(labelled)s
          AND d.kind = %(label)s
        """,
        {
            "order_id": order_id,
            "number": number,
            "approved": ReturnState.APPROVED,
            "labelled": BookingState.LABELLED,
            "label": DocumentKind.LABEL,
        },
        Document,
    )
