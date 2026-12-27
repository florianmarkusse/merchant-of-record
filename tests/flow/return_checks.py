"""What the return fuzzers check (docs/design-refunds.md §8, §11), beside the refund,
label, tracking and polling rules. The times are written out again here, never read
from the code under test.

In any snapshot: no unit is in two open returns, or in one and refunded for another;
a return is refunded once, only while approved, for no more than its units, and only
when its buyer's money was due; it closes only after its last day, with nothing
scanned; a buyer refunded without a label has none; and whatever is still to happen to
it has a delivery that will do it, or a person who is told. Drained: every return has
its end."""

from dataclasses import dataclass
from datetime import datetime, timedelta

from postgresql_kit.rows import fetch_all

from mor.audit import ActorKind
from mor.db.connect import Connection
from mor.ids import OrderId, RefundId, ReturnRequestId, ShipmentId
from mor.messaging.routing import ConsumerName
from mor.refunds.records import RefundBearer, RefundReason
from mor.returns.records import ReturnState
from mor.returns.review import recent_returns
from mor.shipments.records import BookingState, TrackingStatus
from mor.shipments.store import recent_shipments
from tests.flow.tracking_checks import corrected_shipments


WAITS = timedelta(days=14)  # the buyer, once the carrier has the parcel
NO_LABEL = (BookingState.LABEL_FAILED, BookingState.NEEDS_PERSON)
NEVER_CAME = (TrackingStatus.LOST, TrackingStatus.RETURNED, TrackingStatus.DESTROYED)
OPEN = (ReturnState.REQUESTED, ReturnState.APPROVED)


# --- the rows -------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class ReturnRow:
    """A return beside its shipment and its refund."""

    id: ReturnRequestId
    order_id: OrderId
    number: int
    reason: RefundReason
    state: ReturnState
    goes_back: bool
    requested_at: datetime
    answer_due_at: datetime | None
    closes_at: datetime | None
    shipment_id: ShipmentId | None
    booking_state: BookingState | None
    tracking_status: TrackingStatus | None
    declared: int | None  # units on its customs lines
    refund_id: RefundId | None
    refund_reason: RefundReason | None
    refund_bearer: RefundBearer | None
    refunded_at: datetime | None
    refunded_by: ActorKind | None


@dataclass(frozen=True, kw_only=True)
class _ReturnUnits:
    return_id: ReturnRequestId
    line_no: int
    quantity: int


@dataclass(frozen=True, kw_only=True)
class _OrderUnits:
    order_id: OrderId
    line_no: int
    sold: int
    refunded: int


type Units = dict[int, int]  # by line


@dataclass(frozen=True, kw_only=True)
class ReturnBooks:
    returns: list[ReturnRow]
    asked: dict[ReturnRequestId, Units]
    given_back: dict[ReturnRequestId, Units]  # by the return's own refund
    sold: dict[OrderId, Units]
    left: dict[OrderId, Units]  # not refunded, for whatever reason


async def read_books(conn: Connection) -> ReturnBooks:
    returns = await fetch_all(
        conn,
        """
        SELECT r.id, r.order_id, r.number, r.reason, r.state, r.goes_back,
               r.requested_at, r.answer_due_at, r.closes_at, s.id AS shipment_id,
               s.booking_state, s.tracking_status,
               (SELECT sum(c.quantity)::int FROM shipment_customs_line c
                WHERE c.shipment_id = s.id) AS declared,
               f.id AS refund_id, f.reason AS refund_reason,
               f.bearer AS refund_bearer, f.requested_at AS refunded_at,
               f.actor_kind AS refunded_by
        FROM return_request r
        LEFT JOIN shipment s ON s.return_id = r.id
        LEFT JOIN refund f ON f.return_id = r.id
        ORDER BY r.order_id, r.number, s.id, f.id
        """,
        {},
        ReturnRow,
    )
    asked: dict[ReturnRequestId, Units] = {}
    for part in await fetch_all(
        conn,
        "SELECT return_id, line_no, quantity FROM return_line"
        " ORDER BY return_id, line_no",
        {},
        _ReturnUnits,
    ):
        asked.setdefault(part.return_id, {})[part.line_no] = part.quantity
    given_back: dict[ReturnRequestId, Units] = {}
    for part in await fetch_all(
        conn,
        """
        SELECT f.return_id, l.line_no, l.quantity
        FROM refund f JOIN refund_line l ON l.refund_id = f.id
        WHERE f.return_id IS NOT NULL AND l.line_no IS NOT NULL
        ORDER BY f.id, l.refund_id, l.line_no
        """,
        {},
        _ReturnUnits,
    ):
        given_back.setdefault(part.return_id, {})[part.line_no] = part.quantity
    sold: dict[OrderId, Units] = {}
    left: dict[OrderId, Units] = {}
    for line in await fetch_all(
        conn,
        """
        SELECT o.id AS order_id, l.line_no, l.quantity AS sold,
               (SELECT coalesce(sum(b.quantity), 0)::int
                FROM refund f JOIN refund_line b ON b.refund_id = f.id
                WHERE f.order_id = o.id AND b.line_no = l.line_no) AS refunded
        FROM order_ o JOIN checkout_session_line l ON l.session_id = o.session_id
        ORDER BY o.id, l.session_id, l.line_no
        """,
        {},
        _OrderUnits,
    ):
        sold.setdefault(line.order_id, {})[line.line_no] = line.sold
        left.setdefault(line.order_id, {})[line.line_no] = line.sold - line.refunded
    return ReturnBooks(
        returns=returns, asked=asked, given_back=given_back, sold=sold, left=left
    )


def in_open_returns(books: ReturnBooks, order_id: OrderId) -> Units:
    units: Units = {}
    for row in books.returns:
        if row.order_id != order_id or row.state not in OPEN or row.refund_id:
            continue
        for line_no, quantity in books.asked[row.id].items():
            units[line_no] = units.get(line_no, 0) + quantity
    return units


def units_free(books: ReturnBooks, order_id: OrderId) -> Units:
    """Neither refunded nor in an open return."""
    held = in_open_returns(books, order_id)
    free: Units = {}
    for line_no, quantity in books.left[order_id].items():
        free[line_no] = max(quantity - held.get(line_no, 0), 0)
    return free


def owes(books: ReturnBooks, row: ReturnRow) -> bool:
    """Whether any of its units is not refunded yet."""
    for line_no in books.asked[row.id]:
        if books.left[row.order_id][line_no] > 0:
            return True
    return False


# --- in any snapshot --------------------------------------------------------------


def _check_units(books: ReturnBooks) -> None:
    """Asked under the order's lock, one after the other: two that each missed the
    other would hold a unit twice."""
    taken: dict[OrderId, Units] = {}
    for order_id in books.sold:
        taken[order_id] = in_open_returns(books, order_id)
    numbers: dict[OrderId, int] = {}
    for row in books.returns:
        numbers[row.order_id] = numbers.get(row.order_id, 0) + 1
        assert row.number == numbers[row.order_id], row
        asked = books.asked[row.id]
        back = books.given_back.get(row.id, {})
        assert (back != {}) == (row.refund_id is not None), (row, back)
        for line_no, quantity in back.items():
            assert quantity <= asked.get(line_no, 0), (row, asked, back)
            of_order = taken[row.order_id]
            of_order[line_no] = of_order.get(line_no, 0) + quantity
    for order_id, units in taken.items():
        for line_no, quantity in units.items():
            assert quantity <= books.sold[order_id].get(line_no, 0), (
                f"a unit in two returns: {order_id}, {units}"
            )


def _check_row(books: ReturnBooks, row: ReturnRow, now: datetime) -> None:
    if row.refund_id is not None:
        assert row.state == ReturnState.APPROVED, f"refunded all the same: {row}"
        assert row.refund_reason == row.reason, row
        assert row.refund_bearer == RefundBearer.MERCHANT, row
        if row.goes_back and row.refunded_by == ActorKind.STAFF:
            assert row.booking_state in NO_LABEL, f"refunded and labelled: {row}"
    if row.shipment_id is not None:
        assert row.goes_back, row
        assert row.state in (ReturnState.APPROVED, ReturnState.CLOSED), row
        assert row.declared == sum(books.asked[row.id].values()), row
    if row.state == ReturnState.CLOSED:
        assert row.closes_at is not None and row.closes_at <= now, row


@dataclass(frozen=True, kw_only=True)
class _Told:
    """A fact about a return or its parcel, in the order the row locks gave them."""

    seq: int
    return_id: ReturnRequestId
    message_type: str
    created_at: datetime


async def _told(conn: Connection) -> dict[ReturnRequestId, list[_Told]]:
    facts = await fetch_all(
        conn,
        """
        SELECT o.seq, coalesce(s.return_id, f.return_id,
                               (o.payload->>'return_id')::uuid) AS return_id,
               o.message_type::text AS message_type, o.created_at
        FROM outbox o
        LEFT JOIN shipment s ON s.id = (o.payload->>'shipment_id')::uuid
        LEFT JOIN refund f ON f.id = (o.payload->>'refund_id')::uuid
        WHERE o.message_type IN (
            'return_sent', 'return_closed', 'return_reopened', 'refund_requested',
            'shipment_picked_up', 'shipment_held_at_customs', 'shipment_delivered',
            'shipment_delivery_withdrawn', 'shipment_returning', 'shipment_returned',
            'shipment_return_withdrawn', 'shipment_lost', 'shipment_destroyed')
          AND coalesce(s.return_id, f.return_id,
                       (o.payload->>'return_id')::uuid) IS NOT NULL
        ORDER BY o.seq, s.id, f.id
        """,
        {},
        _Told,
    )
    told: dict[ReturnRequestId, list[_Told]] = {}
    for fact in facts:
        told.setdefault(fact.return_id, []).append(fact)
    return told


def _check_order_of_facts(row: ReturnRow, told: list[_Told], corrected: bool) -> None:
    """A refund by itself follows a scan, and is of a parcel that had arrived or of a
    buyer who had waited long enough. A close follows none, unless a person took it
    back."""
    sent = False
    where = ""
    for fact in told:
        match fact.message_type:
            case "return_sent":
                sent = True
            case "return_closed":
                assert corrected or not sent, f"closed though it was sent: {row}"
            case "refund_requested":
                if not row.goes_back or row.refunded_by == ActorKind.STAFF:
                    continue
                assert sent, f"refunded before it was sent: {row}"
                waited = fact.created_at >= row.requested_at + WAITS
                assert waited or where == "shipment_delivered", (
                    f"refunded too soon, {where}: {row}"
                )
            case "return_reopened":
                pass
            case _:
                where = fact.message_type


@dataclass(frozen=True, kw_only=True)
class _Wakeup:
    return_id: ReturnRequestId
    consumer: str
    not_before: datetime


async def _wakeups(conn: Connection) -> dict[ReturnRequestId, dict[str, datetime]]:
    """When each step of a return runs next, if it is to run."""
    waiting = await fetch_all(
        conn,
        """
        SELECT coalesce((o.payload->>'return_id')::uuid, s.return_id) AS return_id,
               d.consumer::text AS consumer, d.not_before
        FROM outbox_delivery d JOIN outbox o ON o.id = d.message_id
        LEFT JOIN shipment s ON s.id = (o.payload->>'shipment_id')::uuid
        WHERE d.handled_at IS NULL
          AND d.consumer IN ('return_label_create', 'return_send_by', 'return_close',
                             'return_refund')
          AND coalesce((o.payload->>'return_id')::uuid, s.return_id) IS NOT NULL
        ORDER BY o.seq, d.message_id, d.consumer, s.id
        """,
        {},
        _Wakeup,
    )
    soonest: dict[ReturnRequestId, dict[str, datetime]] = {}
    for wakeup in waiting:
        steps = soonest.setdefault(wakeup.return_id, {})
        known = steps.get(wakeup.consumer, wakeup.not_before)
        steps[wakeup.consumer] = min(known, wakeup.not_before)
    return soonest


@dataclass(frozen=True)
class _Expected:
    """What has to happen to it next, and by when."""

    consumer: ConsumerName
    by: datetime


def _next_step(books: ReturnBooks, row: ReturnRow, now: datetime) -> _Expected | None:
    """None: nothing by itself, as it has ended or a person or the buyer decides."""
    if row.state != ReturnState.APPROVED or row.refund_id is not None:
        return None
    owed = owes(books, row)
    if not row.goes_back:
        return _Expected(ConsumerName.RETURN_REFUND, now) if owed else None
    if row.shipment_id is None:
        return _Expected(ConsumerName.RETURN_LABEL_CREATE, now)
    if row.booking_state != BookingState.LABELLED:
        return None  # `check_drained` and the staff list hold the booking
    match row.tracking_status:
        case None:
            raise AssertionError(row)
        case TrackingStatus.NONE:
            if row.closes_at is None:
                return _Expected(ConsumerName.RETURN_SEND_BY, now)
            return _Expected(ConsumerName.RETURN_CLOSE, max(now, row.closes_at))
        case TrackingStatus.DELIVERED:
            return _Expected(ConsumerName.RETURN_REFUND, now) if owed else None
        case (
            TrackingStatus.PICKED_UP
            | TrackingStatus.IN_TRANSIT
            | TrackingStatus.HELD_AT_CUSTOMS
            | TrackingStatus.RETURNING
            | TrackingStatus.RETURNED
            | TrackingStatus.LOST
            | TrackingStatus.DESTROYED
        ):
            by = max(now, row.requested_at + WAITS)
            return _Expected(ConsumerName.RETURN_REFUND, by) if owed else None


async def _check_somebody_is_told(
    conn: Connection, books: ReturnBooks, now: datetime
) -> None:
    """The staff list names exactly the returns that wait on a person, and why, those
    first; then those whose parcel never came."""
    expected: dict[ReturnRequestId, list[bool]] = {}
    never_came: set[ReturnRequestId] = set()
    for row in books.returns:
        overdue = row.answer_due_at is not None and row.answer_due_at <= now
        scanned = row.tracking_status not in (None, TrackingStatus.NONE)
        why = [
            row.state == ReturnState.REQUESTED and overdue,
            row.state == ReturnState.APPROVED
            and row.refund_id is None
            and row.booking_state in NO_LABEL
            and owes(books, row),
            row.state == ReturnState.CLOSED and scanned and owes(books, row),
        ]
        if any(why):
            expected[row.id] = why
        elif row.tracking_status in NEVER_CAME:
            never_came.add(row.id)
    listed: dict[ReturnRequestId, list[bool]] = {}
    for seen in await recent_returns(conn, now, 0):
        why = [seen.answer_overdue, seen.no_label, seen.sent_after_close]
        if any(why):
            listed[seen.id] = why
        else:
            assert len(listed) == len(expected), f"listed before one who waits: {seen}"
            never_came.remove(seen.id)
    assert listed == expected, f"on the list {listed}, waiting {expected}"
    assert never_came == set(), f"nobody is shown {never_came}"
    unbooked: set[ShipmentId] = set()
    for row in books.returns:
        unlabelled = row.booking_state in NO_LABEL and row.refund_id is None
        if unlabelled and owes(books, row):
            assert row.shipment_id is not None
            unbooked.add(row.shipment_id)
    ours = {row.shipment_id for row in books.returns}
    waiting: set[ShipmentId] = set()
    for shipment in await recent_shipments(conn, 0):
        if shipment.id in ours and shipment.booking_state in NO_LABEL:
            # Listed although its buyer is refunded only while something else waits.
            if shipment.waits_for_person:
                waiting.add(shipment.id)
    assert waiting == unbooked, (waiting, unbooked)


async def check_returns(conn: Connection, now: datetime) -> None:
    """The rules that hold in any snapshot. `now`: not before the snapshot's."""
    books = await read_books(conn)
    _check_units(books)
    told = await _told(conn)
    wakeups = await _wakeups(conn)
    corrected = await corrected_shipments(conn)
    for row in books.returns:
        _check_row(books, row, now)
        _check_order_of_facts(row, told.get(row.id, []), row.shipment_id in corrected)
        following = _next_step(books, row, now)
        if following is not None:
            due = wakeups.get(row.id, {}).get(following.consumer.value)
            assert due is not None and due <= following.by, (
                f"nothing asks for {following}, but {due}: {row}"
            )
    await _check_somebody_is_told(conn, books, now)


# --- once drained -----------------------------------------------------------------


async def check_returns_drained(conn: Connection, now: datetime) -> None:
    """Once people decided what waited on them and every last day is past: each buyer
    has the money of what the carrier has, or keeps, and what was never sent is
    closed."""
    await check_returns(conn, now)
    books = await read_books(conn)
    for row in books.returns:
        assert row.state != ReturnState.REQUESTED, f"no answer: {row}"
        if row.state == ReturnState.APPROVED:
            assert row.refund_id is not None or not owes(books, row), (
                f"neither refunded nor closed: {row}"
            )
        if row.state == ReturnState.CLOSED and owes(books, row):
            assert row.tracking_status == TrackingStatus.NONE, f"sent: {row}"
    for seen in await recent_returns(conn, now, 0):
        assert not (seen.answer_overdue or seen.no_label or seen.sent_after_close), seen


# --- how far a run went -----------------------------------------------------------


RETURN_REACHED = (
    "a return whose goods the buyer keeps",
    "a return refunded on its arrival",
    "a return refunded after 14 days",
    "a return refunded at a late pickup",
    "a return refunded without a label",
    "a return refunded though its parcel never came",
    "a return refunded less, as units went back before",
    "a return with nothing left to refund",
    "a claim approved",
    "a claim rejected",
    "a return closed",
    "a return closed again after it was opened again",
    "a return refunded after it was opened again",
    "two returns of an order open at once",
)


def _refunded_how(row: ReturnRow, told: list[_Told]) -> str:
    if not row.goes_back:
        return "a return whose goods the buyer keeps"
    if row.refunded_by == ActorKind.STAFF:
        return "a return refunded without a label"
    sent_at = row.requested_at
    where = ""
    for fact in told:
        if fact.message_type == "return_sent":
            sent_at = fact.created_at
        if fact.message_type == "refund_requested":
            break
        where = fact.message_type
    if where in ("shipment_lost", "shipment_returned", "shipment_destroyed"):
        return "a return refunded though its parcel never came"
    if sent_at >= row.requested_at + WAITS:
        return "a return refunded at a late pickup"
    if where == "shipment_delivered":
        return "a return refunded on its arrival"
    return "a return refunded after 14 days"


async def returns_reached(conn: Connection) -> set[str]:
    """`two returns of an order open at once` is the machine's to see."""
    books = await read_books(conn)
    told = await _told(conn)
    reached: set[str] = set()
    for row in books.returns:
        facts = told.get(row.id, [])
        kinds: list[str] = []
        for fact in facts:
            kinds.append(fact.message_type)
        reopened = "return_reopened" in kinds
        if row.reason != RefundReason.WITHDRAWAL:
            if row.state == ReturnState.REJECTED:
                reached.add("a claim rejected")
            elif row.state != ReturnState.REQUESTED:
                reached.add("a claim approved")
        if "return_closed" in kinds:
            reached.add("a return closed")
        if kinds.count("return_closed") > 1:
            reached.add("a return closed again after it was opened again")
        if row.refund_id is None:
            if row.state == ReturnState.APPROVED and not owes(books, row):
                reached.add("a return with nothing left to refund")
            continue
        reached.add(_refunded_how(row, facts))
        if reopened:
            reached.add("a return refunded after it was opened again")
        if books.given_back[row.id] != books.asked[row.id]:
            reached.add("a return refunded less, as units went back before")
    return reached
