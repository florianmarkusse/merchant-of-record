"""What the serial return fuzzer and the concurrent return runs do alike
(docs/design-refunds.md §8, §11): the start from orders whose parcel left, what the
merchant wants done with the goods, what the carriers say, a scan that was a mistake,
and what people do until nothing waits."""

import random
from collections.abc import Container, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Literal

import httpx2
from messaging_kit.outcome import Failed
from postgresql_kit.connection import transaction
from postgresql_kit.rows import fetch_all, one_row

from mor.carriers.records import CarrierTrackingMode
from mor.db.connect import Connection
from mor.ids import CountryCode, OrderId, ReturnRequestId, ShipmentId
from mor.merchants.return_settings import KeepIt, Wanted
from mor.messaging.routing import ConsumerName
from mor.messaging.worker import find_candidates, run_one
from mor.orders.store import lock_order
from mor.refunds.records import RefundReason
from mor.refunds.requests import RefundUnits, request_refund
from mor.returns.records import ReturnReason, ReturnState, ReturnUnits
from mor.returns.requests import (
    ClaimDecided,
    ClaimNotDecided,
    ReturnReopened,
    approve_claim,
    refund_without_return,
    reject_claim,
    reopen_return,
)
from mor.shipments.cancelling import OnItsWay
from mor.shipments.flow import book_again
from mor.shipments.polling import PolledAgain, poll_again
from mor.shipments.records import (
    BookingState,
    CancellationState,
    Change,
    Disregard,
    TrackingStatus,
)
from tests.flow.cancel_actions import ASKERS, ask
from tests.flow.correction_actions import correct_as_shown, turns
from tests.flow.fake_labels import FakeLabel
from tests.flow.payment_checks import catch_up, crash_in_a_local_step
from tests.flow.polling_checks import POLL_INTERVAL, stopped
from tests.flow.return_checks import (
    ReturnBooks,
    ReturnRow,
    owes,
    read_books,
    units_free,
)
from tests.flow.undelivered_actions import REASONS, confirm, undelivered_orders
from tests.helpers import ENV, KEYS
from tests.payments.support import SG_ADDRESS, Setup, approve_at_the_psp
from tests.returns.support import DAY, HOUR, STAFF, depot
from tests.shipments.support import Carrier


RETURN_LOCAL_STEPS = (
    ConsumerName.RETURN_LABEL_CREATE,
    ConsumerName.RETURN_SEND_BY,
    ConsumerName.RETURN_CLOSE,
    ConsumerName.RETURN_REFUND,
)
# What the merchant may have chosen; the depot's first address line picks what becomes
# of the parcel sent there (mor.dev_vendors.carrier, SCRIPTS). No service goes to
# Thailand, so its goods stay with the buyer.
WANTED: tuple[Wanted | None, ...] = (
    None,
    KeepIt(),
    depot(),
    depot(),
    depot(),
    depot(),
    depot(),
    depot("LOST 9 Depot Lane"),
    depot("DESTROY 9 Depot Lane"),
    depot("RETURN 9 Depot Lane"),
    depot("WITHDRAW 9 Depot Lane"),
    depot("REFUSE 9 Depot Lane"),
    replace(depot(), country=CountryCode("TH"), city="Bangkok"),
)
SERVED = CountryCode("SG")


def goes_back(wanted: Wanted | None) -> bool:
    match wanted:
        case None | KeepIt():
            return False
        case _:
            return wanted.country == SERVED


# --- the start --------------------------------------------------------------------


# Where the parcel to the buyer is as the run's own steps start. `kept too late`: its
# order was to be cancelled, and only the carrier knew that it had it. `never came`: the
# carrier brought it back to the merchant, as its address (`buyer_of`) has it do.
type Sent = Literal["delivered", "on its way", "kept too late", "never came"]
SENT: tuple[Sent, ...] = (
    "delivered",
    "delivered",
    "delivered",
    "delivered",
    "on its way",
    "never came",
)


def buyer_of(sent: Sent) -> dict[str, str]:
    if sent == "never came":
        return SG_ADDRESS | {"line1": "RETURN 1 Example Road"}
    return SG_ADDRESS


@dataclass(frozen=True)
class _Outbound:
    id: ShipmentId
    order_id: OrderId
    tracking_number: str


async def _outbound(conn: Connection, setup: Setup) -> _Outbound:
    return await one_row(
        conn,
        """
        SELECT s.id, s.order_id, s.tracking_number
        FROM shipment s JOIN order_ o ON o.id = s.order_id
        WHERE o.session_id = %(session)s AND s.return_id IS NULL
        ORDER BY s.id
        """,
        {"session": setup.session_id},
        _Outbound,
    )


async def release(
    control: httpx2.AsyncClient,
    carrier: Carrier,
    tracking_number: str,
    *,
    whole: bool = False,
    push: str | None = None,
) -> None:
    """The next step of a label's script, or the whole rest."""
    body: dict[str, object] = {"tracking_number": tracking_number, "all": whole}
    if push is not None:
        body["push"] = push
    response = await control.post(f"{carrier.base}/events/release", json=body)
    assert response.status_code == 200, response.text


async def send_order(
    conn: Connection,
    setup: Setup,
    carrier: Carrier,
    mode: CarrierTrackingMode,
    sent: Sent,
) -> OrderId:
    """The session of `setup` paid and booked, and its parcel gone as `sent` says."""
    await approve_at_the_psp(setup)
    await catch_up(conn, setup.wired.http, setup.clock[0], setup.rng)
    parcel = await _outbound(conn, setup)
    setup.clock[0] += 6 * HOUR
    unheard = sent == "kept too late" and mode != CarrierTrackingMode.POLL
    await release(
        setup.wired.control,
        carrier,
        parcel.tracking_number,
        whole=sent in ("delivered", "never came"),
        push="bad_signature" if unheard else None,
    )
    if sent == "kept too late":
        asked = await ask(conn, parcel.id, ASKERS[0], setup.clock[0], setup.rng)
        assert not isinstance(asked, OnItsWay), asked
        await catch_up(conn, setup.wired.http, setup.clock[0], setup.rng)
        return parcel.order_id
    # A poll reads the page, and the next one what came of it.
    for _ in range(2):
        await catch_up(conn, setup.wired.http, setup.clock[0], setup.rng)
        setup.clock[0] += POLL_INTERVAL
    return parcel.order_id


# --- what the buyer may ask --------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class Asked:
    """A buyer's form."""

    order_id: OrderId
    number: int
    reason: ReturnReason
    explanation: str
    units: tuple[ReturnUnits, ...]


@dataclass(frozen=True, kw_only=True)
class _ParcelRow:
    booking_state: BookingState
    tracking_status: TrackingStatus
    return_window_ends_at: datetime | None
    cancellation: CancellationState | None


async def refusals(
    conn: Connection, books: ReturnBooks, asked: Asked, partial: bool, now: datetime
) -> set[str]:
    """Every reason the design gives to refuse it (§8). `partial`: whether the PSP gives
    parts back."""
    found: set[str] = set()
    before = 0
    for row in books.returns:
        if row.order_id == asked.order_id:
            before += 1
    if asked.number != before + 1:
        found.add("number_ahead")
    sold = books.sold[asked.order_id]
    free = units_free(books, asked.order_id)
    wanted: dict[int, int] = {}
    for part in asked.units:
        wanted[part.line] = wanted.get(part.line, 0) + part.quantity
        if part.quantity < 1:
            found.add("no_units")
    if not wanted:
        found.add("no_units")
    for line_no, quantity in wanted.items():
        if line_no not in sold:
            found.add("unknown_line")
        elif quantity > free[line_no]:
            found.add("more_than_left")
    left: dict[int, int] = {}
    for line_no, quantity in books.left[asked.order_id].items():
        if quantity > 0:
            left[line_no] = quantity
    if not partial and wanted != left:
        found.add("whole_only")
    parcel = await one_row(
        conn,
        """
        SELECT s.booking_state, s.tracking_status, s.return_window_ends_at,
               c.state AS cancellation
        FROM shipment s LEFT JOIN shipment_cancellation c ON c.shipment_id = s.id
        WHERE s.order_id = %(order_id)s AND s.return_id IS NULL
        ORDER BY s.id, c.shipment_id
        """,
        {"order_id": asked.order_id},
        _ParcelRow,
    )
    assert parcel.booking_state == BookingState.LABELLED, parcel
    status = parcel.tracking_status
    too_late = parcel.cancellation == CancellationState.TOO_LATE
    if status == TrackingStatus.NONE and not too_late:
        found.add("not_sent")
    if status in (
        TrackingStatus.LOST,
        TrackingStatus.RETURNED,
        TrackingStatus.DESTROYED,
    ):
        found.add("not_with_buyer")
    if asked.reason == RefundReason.WITHDRAWAL:
        closes_at = parcel.return_window_ends_at
        if closes_at is not None and closes_at <= now:
            found.add("window_closed")
        return found
    if status != TrackingStatus.DELIVERED:
        found.add("not_delivered")
    if not asked.explanation.strip():
        found.add("not_explained")
    return found


# --- the returns a step is about ------------------------------------------------------


def to_judge(books: ReturnBooks) -> list[ReturnRow]:
    return [row for row in books.returns if row.state == ReturnState.REQUESTED]


def closed(books: ReturnBooks) -> list[ReturnRow]:
    return [row for row in books.returns if row.state == ReturnState.CLOSED]


def never_labelled(books: ReturnBooks) -> list[ReturnRow]:
    """No label could be booked, whether its buyer has the money by now or not."""
    found: list[ReturnRow] = []
    for row in books.returns:
        if row.booking_state in (BookingState.LABEL_FAILED, BookingState.NEEDS_PERSON):
            found.append(row)
    return found


def without_label(books: ReturnBooks) -> list[ReturnRow]:
    """Approved, and waiting for a person as none could be booked: owed still."""
    found: list[ReturnRow] = []
    for row in never_labelled(books):
        waits = row.state == ReturnState.APPROVED and row.refund_id is None
        if waits and owes(books, row):
            found.append(row)
    return found


def to_send(books: ReturnBooks) -> list[ReturnRow]:
    """The buyer has the label, and the carrier nothing."""
    found: list[ReturnRow] = []
    for row in books.returns:
        if (
            row.state == ReturnState.APPROVED
            and row.refund_id is None
            and row.closes_at is not None
            and row.tracking_status == TrackingStatus.NONE
        ):
            found.append(row)
    return found


@dataclass(frozen=True)
class _Number:
    tracking_number: str


async def tracking_number_of(conn: Connection, return_id: ReturnRequestId) -> str:
    row = await one_row(
        conn,
        "SELECT tracking_number FROM shipment WHERE return_id = %(return_id)s"
        " AND tracking_number IS NOT NULL",
        {"return_id": return_id},
        _Number,
    )
    return row.tracking_number


async def with_news_of_returns(
    conn: Connection, labels: Sequence[FakeLabel]
) -> list[FakeLabel]:
    """Those of `labels` that carry goods back."""
    numbers = await fetch_all(
        conn,
        "SELECT tracking_number FROM shipment WHERE return_id IS NOT NULL"
        " AND tracking_number IS NOT NULL ORDER BY tracking_number, id",
        {},
        _Number,
    )
    back = {number.tracking_number for number in numbers}
    return [label for label in labels if label.tracking_number in back]


async def take_scans_back(
    conn: Connection, shipment_id: ShipmentId, now: datetime, rng: random.Random
) -> set[str]:
    """A person disregards every event of the parcel: they were another's."""
    reached: set[str] = set()
    for _ in range(20):
        counted: Change | None = None
        for change in await turns(conn, shipment_id):
            if isinstance(change, Disregard) and counted is None:
                counted = change
        if counted is None:
            return reached
        reached |= await correct_as_shown(conn, shipment_id, counted, now, rng)
    raise AssertionError(f"events of {shipment_id} still count")


# --- the worker -----------------------------------------------------------------------


async def run_all_but(
    worker: Connection,
    http: httpx2.AsyncClient,
    withheld: Container[ConsumerName],
    now: datetime,
    rng: random.Random,
) -> None:
    """All that is due and what it leads to, but `withheld`."""
    for _ in range(100):
        ran = False
        for candidate in await find_candidates(worker, now, 100):
            if candidate.consumer in withheld:
                continue
            result = await run_one(worker, http, ENV, KEYS, candidate, now, rng)
            assert not isinstance(result, Failed), result
            ran = True
        if not ran:
            return
    raise AssertionError("the worker never caught up")


async def crash_first(
    worker: Connection, consumer: ConsumerName, now: datetime, rng: random.Random
) -> bool:
    """One due delivery of `consumer` crashes at its end. Whether there was one."""
    for candidate in await find_candidates(worker, now, 100):
        if candidate.consumer == consumer:
            await crash_in_a_local_step(candidate, now, rng)
            return True
    return False


# --- until nothing waits -----------------------------------------------------------


async def people_decide(conn: Connection, now: datetime, rng: random.Random) -> None:
    """Every return that waits on a person: a claim is approved, or refused where
    nothing of it is left; a parcel sent after its close is opened again, so that its
    buyer is refunded; one no label came for is refunded without."""
    for row in to_judge(await read_books(conn)):
        async with transaction(conn):
            judged = await approve_claim(conn, row.id, STAFF, now, rng)
            if judged == ClaimNotDecided("refunded"):
                judged = await reject_claim(conn, row.id, "refunded", STAFF, now, rng)
            assert judged == ClaimDecided(), (row, judged)
    for row in without_label(await read_books(conn)):
        async with transaction(conn):
            await refund_without_return(conn, row.id, STAFF, now, rng)
    for row in closed(await read_books(conn)):
        if row.tracking_status == TrackingStatus.NONE:
            continue
        async with transaction(conn):
            await reopen_return(conn, row.id, STAFF, now, rng)


async def refund_what_cannot_be_opened(
    conn: Connection, now: datetime, rng: random.Random
) -> None:
    """A parcel sent after its close, of which some units were refunded since: it is not
    opened again, so a person refunds the rest of what it held."""
    for row in closed(await read_books(conn)):
        books = await read_books(conn)
        if row.tracking_status == TrackingStatus.NONE or not owes(books, row):
            continue
        rest: list[RefundUnits] = []
        for line_no, quantity in books.asked[row.id].items():
            left = min(quantity, books.left[row.order_id][line_no])
            if left > 0:
                rest.append(RefundUnits(line_no, left))
        async with transaction(conn):
            order = await lock_order(conn, row.order_id)
            assert order is not None
            await request_refund(
                conn, order, RefundReason.WITHDRAWAL, rest, STAFF, now, rng
            )


async def _people_book_again(
    conn: Connection, now: datetime, rng: random.Random
) -> None:
    for row in without_label(await read_books(conn)):
        assert row.shipment_id is not None
        async with transaction(conn):
            await book_again(conn, row.shipment_id, STAFF, now, rng)


async def drain_returns(
    conn: Connection,
    http: httpx2.AsyncClient,
    control: httpx2.AsyncClient,
    clock: list[datetime],
    rng: random.Random,
    carrier: Carrier,
    mode: CarrierTrackingMode,
) -> None:
    """With faults off: people decide, what the carrier said reaches us, and every last
    day and every polling comes to its end."""

    async def passes(by: timedelta, times: int) -> None:
        for _ in range(times):
            clock[0] += by
            await catch_up(conn, http, clock[0], rng)

    await passes(timedelta(minutes=5), 10)
    await _people_book_again(conn, clock[0], rng)
    await passes(timedelta(minutes=5), 10)
    await people_decide(conn, clock[0], rng)
    await passes(timedelta(minutes=5), 6)
    # A claim just approved may have found no label.
    await people_decide(conn, clock[0], rng)
    if mode != CarrierTrackingMode.POLL:
        response = await control.post(f"{carrier.base}/events/redeliver", json={})
        assert response.status_code == 200, response.text
    for shipment_id in await stopped(conn):
        async with transaction(conn):
            again = await poll_again(conn, shipment_id, STAFF, clock[0], rng)
            assert again == PolledAgain(), again
    await passes(DAY, 3)
    await people_decide(conn, clock[0], rng)
    await passes(DAY, 2)
    await passes(31 * DAY, 1)
    # A unit that was in another return too is free now, or refunded.
    await people_decide(conn, clock[0], rng)
    await passes(DAY, 2)
    await refund_what_cannot_be_opened(conn, clock[0], rng)
    for order in await undelivered_orders(conn):
        await confirm(conn, order, REASONS[0], clock[0], rng)
    # Months without news: every polling ends.
    await passes(46 * DAY, 2)


async def open_again(
    conn: Connection, row: ReturnRow, now: datetime, rng: random.Random
) -> str:
    """By a person. What came of it, as the design has it (§8)."""
    async with transaction(conn):
        books = await read_books(conn)
        free = units_free(books, row.order_id)
        gone = False
        for line_no, quantity in books.asked[row.id].items():
            gone = gone or quantity > free[line_no]
        done = await reopen_return(conn, row.id, STAFF, now, rng)
    if isinstance(done, ReturnReopened):
        assert row.state == ReturnState.CLOSED and not gone, (row, done)
        assert done.closes_at == now + 30 * DAY, (row, done)
        return "opened again"
    if row.state != ReturnState.CLOSED:
        assert done.reason == "not_closed", (row, done)
    else:
        assert gone and done.reason == "units_gone", (row, done)
    return done.reason
