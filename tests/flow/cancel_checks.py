"""What the shipment and carrier invoice fuzzers check about cancelled orders
(docs/design-refunds.md §11), beside the label, tracking and polling rules.

In any snapshot: a cancellation and its shipment's booking stand as the design pairs
them; the money goes back only once no label is live, and once; a label that stands
although its order was to be cancelled is one the carrier has the parcel of. Drained:
nobody is left without an answer, a cancelled order's buyer has back all that was
captured, nothing of it is held for the carrier, and one that travels all the same is
on the staff list."""

from dataclasses import dataclass

from postgresql_kit.rows import fetch_all

from mor.db.connect import Connection
from mor.ids import OrderId, ShipmentId, TrackingNumber
from mor.money.currency import Currency
from mor.shipments.records import BookingState, CancellationState, TrackingStatus
from mor.shipments.store import recent_shipments


@dataclass(frozen=True, kw_only=True)
class _Cancelling:
    """A shipment beside its cancellation, its refund and the fake's labels."""

    id: ShipmentId
    booking_state: BookingState
    tracking_status: TrackingStatus
    tracking_number: TrackingNumber | None
    state: CancellationState | None
    refunds: int  # for the cancelling
    live: int
    scanned: bool  # its own label, at the carrier


async def _cancellings(conn: Connection) -> list[_Cancelling]:
    return await fetch_all(
        conn,
        """
        SELECT s.id, s.booking_state, s.tracking_status, s.tracking_number, c.state,
               (SELECT count(*) FROM refund r
                WHERE r.order_id = s.order_id AND r.reason = 'cancelled')::int
                 AS refunds,
               (SELECT count(*) FROM fake_vendor.carrier_shipment f
                WHERE f.reference = s.id::text AND f.state = 'live')::int AS live,
               EXISTS (SELECT 1 FROM fake_vendor.carrier_track_event e
                       WHERE e.tracking_number = s.tracking_number) AS scanned
        FROM shipment s LEFT JOIN shipment_cancellation c ON c.shipment_id = s.id
        ORDER BY s.id
        """,
        {},
        _Cancelling,
    )


def _stands(shipment: _Cancelling) -> bool:
    """Whether the booking is where a cancellation in that state leaves it."""
    match shipment.state:
        case None:
            return shipment.booking_state not in (
                BookingState.CANCELLING,
                BookingState.CANCELLED,
            )
        case CancellationState.ASKED:
            return shipment.booking_state in (
                BookingState.BOOKING,
                BookingState.DEDUPLICATING,
                BookingState.CANCELLING,
            )
        case CancellationState.BY_HAND:
            return shipment.booking_state in (
                BookingState.NEEDS_PERSON,
                BookingState.CANCELLING,
            )
        case CancellationState.CANCELLED:
            return shipment.booking_state == BookingState.CANCELLED
        case CancellationState.TOO_LATE:
            return shipment.booking_state == BookingState.LABELLED


async def check_cancellations(conn: Connection) -> None:
    for shipment in await _cancellings(conn):
        assert _stands(shipment), shipment
        assert shipment.refunds <= 1, shipment
        if shipment.state == CancellationState.CANCELLED:
            assert shipment.live == 0, f"cancelled with a live label: {shipment}"
        else:
            assert shipment.refunds == 0, f"refunded before its end: {shipment}"
        if shipment.state == CancellationState.TOO_LATE:
            assert shipment.scanned, f"kept though never picked up: {shipment}"


@dataclass(frozen=True, kw_only=True)
class _Returned:
    """A cancelled order's money."""

    id: OrderId
    captured: int
    refunded: int


@dataclass(frozen=True, kw_only=True)
class _StillHeld:
    order_id: OrderId
    currency: Currency
    amount: int


async def check_cancelled_drained(conn: Connection) -> None:
    listed = {shipment.id for shipment in await recent_shipments(conn, 0)}
    for shipment in await _cancellings(conn):
        assert shipment.state != CancellationState.ASKED, f"no answer: {shipment}"
        assert shipment.state != CancellationState.BY_HAND, f"no answer: {shipment}"
        if shipment.state == CancellationState.CANCELLED:
            travels = shipment.tracking_status not in (
                TrackingStatus.NONE,
                TrackingStatus.RETURNED,
                TrackingStatus.DESTROYED,
            )
            assert travels == (shipment.id in listed), (shipment, listed)
    returned = await fetch_all(
        conn,
        """
        SELECT o.id, a.amount_minor AS captured,
               (SELECT coalesce(sum(r.amount_minor), 0)::bigint FROM refund r
                WHERE r.order_id = o.id) AS refunded
        FROM shipment s JOIN order_ o ON o.id = s.order_id
        JOIN payment_attempt a ON a.id = o.attempt_id
        WHERE s.booking_state = 'cancelled' ORDER BY o.id, s.id, a.id
        """,
        {},
        _Returned,
    )
    for order in returned:
        assert order.refunded == order.captured, order
    # By the keys of its entries: what other orders hold is theirs.
    held = await fetch_all(
        conn,
        """
        WITH keys AS (
          SELECT s.order_id, 'capture:' || o.attempt_id::text AS key
          FROM shipment s JOIN order_ o ON o.id = s.order_id
          WHERE s.booking_state = 'cancelled'
          UNION ALL
          SELECT s.order_id, 'refund:' || r.id::text
          FROM shipment s JOIN refund r ON r.order_id = s.order_id
          WHERE s.booking_state = 'cancelled'
          UNION ALL
          SELECT s.order_id, 'cancelled:' || s.order_id::text
          FROM shipment s WHERE s.booking_state = 'cancelled'
          UNION ALL
          SELECT s.order_id, 'carrier-undone:' || s.id::text
          FROM shipment s WHERE s.booking_state = 'cancelled'
          UNION ALL
          SELECT s.order_id, 'carrier-line:' || m.line_id::text
          FROM shipment s JOIN carrier_invoice_line_match m ON m.shipment_id = s.id
          WHERE s.booking_state = 'cancelled'
        )
        SELECT k.order_id, l.currency, sum(l.amount_minor)::bigint AS amount
        FROM keys k JOIN journal_entry e ON e.idempotency_key = k.key
        JOIN journal_line l ON l.entry_id = e.id
        WHERE l.account_kind IN ('shipping_payable', 'duties_payable')
        GROUP BY k.order_id, l.account_kind, l.currency
        HAVING sum(l.amount_minor) <> 0
        ORDER BY k.order_id, l.account_kind, l.currency
        """,
        {},
        _StillHeld,
    )
    assert held == [], f"held for a carrier that carried nothing: {held}"


# --- how far a run went -----------------------------------------------------------


CANCEL_REACHED = (
    "a label cancelled by its call",
    "a label cancelled by a person",
    "cancelled without a label",
    "cancelled once its label came",
    "too late: the carrier's call said so",
    "too late: a person heard so",
    "a cancelled label scanned",
    "held money released to who bore it",
)
# Weeks of polls pass in one action of the serial fuzzer; a parallel run hardly ever
# has a cancelled label at that point that was never scanned.
CANCELLED_AND_SILENT = "polled until a cancelled label stayed silent"


@dataclass(frozen=True, kw_only=True)
class _Ended:
    state: CancellationState
    by_person: bool
    has_label: bool
    label_came_after: bool
    scanned: bool
    released: bool
    polled_out: bool


async def cancels_reached(conn: Connection) -> set[str]:
    """Counted once drained, as most cancellations end there, before its checks."""
    ends = await fetch_all(
        conn,
        """
        SELECT c.state, coalesce(c.ended_by_kind = 'staff', false) AS by_person,
               s.tracking_number IS NOT NULL AS has_label,
               EXISTS (SELECT 1 FROM outbox o
                       WHERE o.aggregate_id = s.id
                         AND o.message_type = 'shipment_cancel_wanted'
                         AND o.actor_id = 'carrier_book') AS label_came_after,
               s.tracking_status <> 'none' AS scanned,
               EXISTS (SELECT 1 FROM journal_entry e
                       WHERE e.idempotency_key = 'cancelled:' || s.order_id::text)
                 AS released,
               s.polling_state IS NOT DISTINCT FROM 'over' AS polled_out
        FROM shipment_cancellation c JOIN shipment s ON s.id = c.shipment_id
        ORDER BY s.id
        """,
        {},
        _Ended,
    )
    reached: set[str] = set()
    for end in ends:
        if end.label_came_after:
            reached.add("cancelled once its label came")
        if end.released:
            reached.add("held money released to who bore it")
        match end.state:
            case CancellationState.ASKED | CancellationState.BY_HAND:
                pass
            case CancellationState.CANCELLED:
                if not end.has_label:
                    reached.add("cancelled without a label")
                elif end.by_person:
                    reached.add("a label cancelled by a person")
                else:
                    reached.add("a label cancelled by its call")
                if end.scanned:
                    reached.add("a cancelled label scanned")
                elif end.polled_out:
                    reached.add(CANCELLED_AND_SILENT)
            case CancellationState.TOO_LATE:
                if end.by_person:
                    reached.add("too late: a person heard so")
                else:
                    reached.add("too late: the carrier's call said so")
    return reached
