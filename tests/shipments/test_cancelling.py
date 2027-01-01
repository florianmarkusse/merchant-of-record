"""Cancelling an order before pickup (docs/design-refunds.md §7): asked at every
point of a booking, answered by the carrier's call or by a person, and refunded only
once no label is live. A request in, the shipment, the carrier's labels and the
refund out."""

import asyncio
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import timedelta

import pytest
from postgresql_kit.connection import transaction
from postgresql_kit.rows import fetch_all

from mor.audit import Actor, ActorKind
from mor.carriers.records import CarrierCancelMode, CarrierTrackingMode
from mor.checkout import addresses
from mor.db.connect import connect
from mor.ids import ActorId, TrackingNumber
from mor.messaging.consumers import run_local
from mor.messaging.facts import ShipmentCancelledV1
from mor.messaging.guard import DuplicateGuard
from mor.messaging.routing import ConsumerName, LocalConsumer
from mor.messaging.worker import drain_once
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.refunds.records import RefundReason, RefundState
from mor.shipments.cancellations import read_cancellation
from mor.shipments.cancelling import (
    CancelEnded,
    IsAReturn,
    NotByHand,
    OnItsWay,
    ask_cancel,
    carrier_has_it,
    confirm_cancelled,
)
from mor.shipments.flow import NotRetryable, book_again
from mor.shipments.records import (
    BookingState,
    Cancellation,
    CancellationState,
    DocumentKind,
    PollingState,
    Shipment,
    ShipmentFailure,
    TrackingStatus,
)
from mor.shipments.store import (
    merchant_document,
    recent_shipments,
)
from tests.helpers import ENV, KEYS, count_rows, wire
from tests.payments.support import (
    ACTOR,
    FAT_SALE_KEYED,
    SG_ADDRESS,
    SGD_PRICE,
    Setup,
    approve_at_the_psp,
    attempts_of,
    drain,
    drain_all_but,
    quoted_session,
    try_then_refuse,
    with_setup,
)
from tests.races import (
    Race,
    new_race,
    run_race,
    second_stops_at,
    turns_from,
    waited_at_a_lock,
)
from tests.refunds.support import balance_of, made_refund, only_order
from tests.shipments.support import (
    Carrier,
    fault,
    labelled_shipment,
    labels_at_the_carrier,
    make_carrier,
    release_events,
    shipment_of_session,
)


BUYER = Actor(ActorKind.BUYER, ActorId("order-page"))
PERSON = Actor(ActorKind.STAFF, ActorId("staff"))
# Taxes and duties of an order this dear are due at the border.
DUTIABLE = Money(30_000, Currency.SGD)
CANCEL_CONSUMERS: tuple[LocalConsumer, ...] = (
    ConsumerName.SHIPMENT_CANCEL_REFUND,
    ConsumerName.CARRIER_INVOICE_LINE_MATCH,
)
# How many orders each race is tried on.
RACES = 25


async def _ask(setup: Setup, actor: Actor = BUYER) -> Cancellation | OnItsWay:
    shipment = await shipment_of_session(setup)
    async with await connect(setup.url) as conn, transaction(conn):
        asked = await ask_cancel(conn, shipment.id, actor, setup.clock[0], setup.rng)
        assert not isinstance(asked, IsAReturn), shipment.id
        return asked


async def _state(setup: Setup) -> CancellationState | None:
    shipment = await shipment_of_session(setup)
    async with await connect(setup.url) as conn:
        asked = await read_cancellation(conn, shipment.id)
    return None if asked is None else asked.state


async def _answer(
    setup: Setup,
    step: Callable[..., Awaitable[CancelEnded | NotByHand]],
) -> CancelEnded | NotByHand:
    """A person passes on what the carrier said."""
    shipment = await shipment_of_session(setup)
    async with await connect(setup.url) as conn, transaction(conn):
        return await step(conn, shipment.id, PERSON, setup.clock[0], setup.rng)


async def _live(setup: Setup) -> int:
    live = 0
    for label in await labels_at_the_carrier(setup, await shipment_of_session(setup)):
        if label.state == "live":
            live += 1
    return live


@dataclass(frozen=True, kw_only=True)
class _Refunded:
    reason: RefundReason
    state: RefundState
    amount_minor: int


async def _refunds(setup: Setup) -> list[_Refunded]:
    order_id = (await shipment_of_session(setup)).order_id
    async with await connect(setup.url) as conn:
        return await fetch_all(
            conn,
            "SELECT reason, state, amount_minor FROM refund"
            " WHERE order_id = %(order)s ORDER BY number",
            {"order": order_id},
            _Refunded,
        )


async def _assert_cancelled(setup: Setup) -> Shipment:
    """No label is live, the buyer has all of it back, and we hold nothing."""
    shipment = await shipment_of_session(setup)
    assert shipment.booking_state == BookingState.CANCELLED
    assert await _state(setup) == CancellationState.CANCELLED
    assert await _live(setup) == 0
    (attempt,) = await attempts_of(setup)
    refunds = await _refunds(setup)
    assert refunds[-1].reason == RefundReason.CANCELLED
    given = 0
    for refund in refunds:
        assert refund.state == RefundState.SUCCEEDED
        given += refund.amount_minor
    assert given == attempt.amount.amount_minor
    for emptied in (
        "shipping_payable",
        "duties_payable",
        "tax_payable",
        "refund_payable",
        "psp_clearing",
    ):
        assert await balance_of(setup, emptied) == 0, emptied
    return shipment


async def _assert_stands(setup: Setup) -> Shipment:
    """The carrier has the parcel: its label is kept and nothing goes back."""
    shipment = await shipment_of_session(setup)
    assert shipment.booking_state == BookingState.LABELLED
    assert await _state(setup) == CancellationState.TOO_LATE
    assert await _live(setup) == 1
    assert await _refunds(setup) == []
    return shipment


async def _phone(setup: Setup, carrier: Carrier, number: TrackingNumber | None) -> int:
    """A person asks the carrier's staff to cancel the label."""
    told = await setup.wired.control.post(
        f"{carrier.base}/shipments/{number}/cancel-by-phone"
    )
    return told.status_code


async def _work_now(setup: Setup) -> None:
    """All that is due, no retry's wait passed."""
    async with await connect(setup.url) as worker:
        while await drain_once(
            worker, setup.wired.http, ENV, KEYS, setup.clock[0], setup.rng
        ):
            pass


# --- a label we have ----------------------------------------------------------


@pytest.mark.parametrize("price", [SGD_PRICE, DUTIABLE])
def test_the_label_is_cancelled_first_and_then_the_buyer_refunded(
    database_url: str, price: Money, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        await make_carrier(setup, CarrierTrackingMode.POLL)
        labelled = await labelled_shipment(setup)
        asked = await _ask(setup)
        assert isinstance(asked, Cancellation)
        assert (asked.state, asked.asked_by) == (CancellationState.ASKED, BUYER)
        waiting = await shipment_of_session(setup)
        assert waiting.booking_state == BookingState.CANCELLING
        assert await _refunds(setup) == []
        # No parcel may leave with the label from here on.
        async with await connect(setup.url) as conn:
            for kind in DocumentKind:
                assert (
                    await merchant_document(
                        conn, setup.shop.merchant_id, labelled.order_id, kind
                    )
                    is None
                )
        # Whoever asks again finds the first one's.
        assert await _ask(setup, PERSON) == asked

        await drain(setup)
        cancelled = await _assert_cancelled(setup)
        assert cancelled.tracking_number == labelled.tracking_number
        again = await _ask(setup)
        assert isinstance(again, Cancellation)
        assert again.state == CancellationState.CANCELLED
        await drain(setup)
        assert len(await _refunds(setup)) == 1

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng, price=price))


@pytest.mark.parametrize(
    "script", ["fail_500", "fail_500_after_work", "timeout_after_work"]
)
def test_a_lost_answer_to_the_cancelling_is_asked_for_again(
    database_url: str, script: str, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        await make_carrier(setup, CarrierTrackingMode.PUSH_FAT)
        await labelled_shipment(setup)
        await fault(setup, script, "cancel")
        await _ask(setup)
        await _work_now(setup)
        assert await _state(setup) == CancellationState.ASKED
        assert await _refunds(setup) == []
        await drain(setup)
        await _assert_cancelled(setup)

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


def test_an_answer_we_cannot_read_is_a_persons_to_find_out(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        await make_carrier(setup, CarrierTrackingMode.PUSH_FAT)
        shipment = await labelled_shipment(setup)
        await fault(setup, "undecodable", "cancel")
        await _ask(setup)
        await drain(setup)
        assert await _state(setup) == CancellationState.BY_HAND
        assert await _refunds(setup) == []
        async with await connect(setup.url) as conn:
            assert [each.id for each in await recent_shipments(conn, 0)] == [
                shipment.id
            ]
        assert await _answer(setup, confirm_cancelled) == CancelEnded()
        await drain(setup)
        await _assert_cancelled(setup)

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


def test_a_scan_we_know_of_is_too_late_without_asking(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        carrier = await make_carrier(setup, CarrierTrackingMode.PUSH_FAT)
        shipment = await labelled_shipment(setup)
        await release_events(setup, carrier, shipment.tracking_number)
        await drain(setup)
        assert await _ask(setup) == OnItsWay()
        assert await _state(setup) is None
        assert await _live(setup) == 1

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


def test_the_carrier_says_it_has_the_parcel_before_we_heard_of_a_scan(
    database_url: str,
    rng: random.Random,
) -> None:
    """A polled carrier: our own tracking says nothing yet."""

    async def body(setup: Setup) -> None:
        carrier = await make_carrier(setup, CarrierTrackingMode.POLL)
        shipment = await labelled_shipment(setup)
        await release_events(setup, carrier, shipment.tracking_number)
        assert (await shipment_of_session(setup)).tracking_status == TrackingStatus.NONE
        await _ask(setup)
        await drain(setup)
        await _assert_stands(setup)
        again = await _ask(setup)
        assert isinstance(again, Cancellation)
        assert again.state == CancellationState.TOO_LATE

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


def test_a_cancelled_label_that_travels_all_the_same_is_a_person_s(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup) -> None:
        carrier = await make_carrier(setup, CarrierTrackingMode.PUSH_FAT)
        shipment = await labelled_shipment(setup)
        await _ask(setup)
        await drain(setup)
        async with await connect(setup.url) as conn:
            (quiet,) = await recent_shipments(conn, 10)
        assert not quiet.waits_for_person

        await release_events(setup, carrier, shipment.tracking_number)
        await drain(setup)
        travelling = await _assert_cancelled(setup)
        assert travelling.tracking_status == TrackingStatus.PICKED_UP
        async with await connect(setup.url) as conn:
            # Whatever its age.
            (listed,) = await recent_shipments(conn, 0)
        assert listed.waits_for_person
        page = await setup.wired.control.get("http://mor/staff/shipments")
        said = "the carrier has the parcel though its label is cancelled"
        assert said in page.text

        await release_events(setup, carrier, shipment.tracking_number, whole=True)
        await drain(setup)
        back = await _assert_cancelled(setup)
        assert back.tracking_status == TrackingStatus.RETURNED
        async with await connect(setup.url) as conn:
            assert await recent_shipments(conn, 0) == []
        page = await setup.wired.control.get("http://mor/staff/shipments")
        assert said not in page.text

    buyer = SG_ADDRESS | {"line1": f"RETURN {SG_ADDRESS['line1']}"}
    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng, buyer=buyer))


def test_a_cancelled_label_without_news_is_polled_no_more_and_nobodys_to_look_into(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup) -> None:
        await make_carrier(setup, CarrierTrackingMode.POLL)
        await labelled_shipment(setup)
        await _ask(setup)
        await drain(setup)
        assert (await shipment_of_session(setup)).polling_state == PollingState.POLLING
        for _ in range(60):
            setup.clock[0] += timedelta(days=1)
            await _work_now(setup)
        ended = await _assert_cancelled(setup)
        assert ended.polling_state == PollingState.OVER
        async with await connect(setup.url) as conn:
            assert await recent_shipments(conn, 0) == []

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


def test_one_no_longer_polled_waits_on_nobody_once_cancelled(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        await make_carrier(setup, CarrierTrackingMode.POLL)
        await labelled_shipment(setup)
        for _ in range(60):
            setup.clock[0] += timedelta(days=1)
            await _work_now(setup)
        assert (await shipment_of_session(setup)).polling_state == PollingState.STOPPED
        await _ask(setup)
        await drain(setup)
        assert (await _assert_cancelled(setup)).polling_state == PollingState.OVER

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


# --- a carrier without the call -----------------------------------------------


def test_a_person_cancels_with_a_carrier_that_has_no_call(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        carrier = await make_carrier(
            setup, CarrierTrackingMode.PUSH_FAT, DuplicateGuard.NONE
        )
        shipment = await labelled_shipment(setup)
        asked = await _ask(setup)
        assert isinstance(asked, Cancellation)
        assert asked.state == CancellationState.BY_HAND
        await drain(setup)
        assert await _live(setup) == 1
        assert await _refunds(setup) == []
        async with await connect(setup.url) as conn:
            (listed,) = await recent_shipments(conn, 0)
        assert listed.waits_for_person

        assert await _phone(setup, carrier, shipment.tracking_number) == 200
        assert await _answer(setup, confirm_cancelled) == CancelEnded()
        assert await _answer(setup, confirm_cancelled) == NotByHand()
        assert await _answer(setup, carrier_has_it) == NotByHand()
        await drain(setup)
        await _assert_cancelled(setup)

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


def test_a_person_hears_that_the_carrier_has_the_parcel(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        carrier = await make_carrier(
            setup, CarrierTrackingMode.POLL, DuplicateGuard.NONE
        )
        shipment = await labelled_shipment(setup)
        await release_events(setup, carrier, shipment.tracking_number)
        await _ask(setup)
        assert await _phone(setup, carrier, shipment.tracking_number) == 409
        assert await _answer(setup, carrier_has_it) == CancelEnded()
        await drain(setup)
        await _assert_stands(setup)

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


def test_an_answer_we_cannot_read_goes_to_a_person(
    database_url: str, rng: random.Random
) -> None:
    """An account said to have the call, at a carrier that has none."""

    async def body(setup: Setup) -> None:
        carrier = await make_carrier(
            setup,
            CarrierTrackingMode.PUSH_FAT,
            DuplicateGuard.NONE,
            CarrierCancelMode.API,
        )
        shipment = await labelled_shipment(setup)
        await _ask(setup)
        await drain(setup)
        assert await _state(setup) == CancellationState.BY_HAND
        assert await _phone(setup, carrier, shipment.tracking_number) == 200
        assert await _answer(setup, confirm_cancelled) == CancelEnded()
        await drain(setup)
        await _assert_cancelled(setup)

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


# --- a booking still open -----------------------------------------------------


def test_a_booking_never_sent_is_cancelled_without_a_call(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        await make_carrier(setup, CarrierTrackingMode.PUSH_FAT)
        await approve_at_the_psp(setup)
        await drain_all_but(setup, ConsumerName.CARRIER_BOOK)
        assert (await shipment_of_session(setup)).booking_state == BookingState.BOOKING
        asked = await _ask(setup)
        assert isinstance(asked, Cancellation)
        assert asked.state == CancellationState.CANCELLED
        await drain(setup)
        assert (await _assert_cancelled(setup)).tracking_number is None
        assert (
            await labels_at_the_carrier(setup, await shipment_of_session(setup)) == []
        )

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


@pytest.mark.parametrize("guard", list(DuplicateGuard))
def test_a_label_whose_answer_comes_after_the_request_is_cancelled_at_once(
    database_url: str, guard: DuplicateGuard, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        carrier = await make_carrier(setup, CarrierTrackingMode.PUSH_FAT, guard)
        await fault(setup, "timeout_after_work")
        await approve_at_the_psp(setup)
        await _work_now(setup)
        assert (await shipment_of_session(setup)).booking_state == BookingState.BOOKING
        asked = await _ask(setup)
        assert isinstance(asked, Cancellation)
        assert asked.state == CancellationState.ASKED
        await drain(setup)
        match guard:
            case DuplicateGuard.VENDOR_CONSTRAINT | DuplicateGuard.COMPENSABLE:
                pass
            case DuplicateGuard.NONE:
                found = await shipment_of_session(setup)
                assert found.booking_state == BookingState.CANCELLING
                assert await _phone(setup, carrier, found.tracking_number) == 200
                assert await _answer(setup, confirm_cancelled) == CancelEnded()
                await drain(setup)
        await _assert_cancelled(setup)
        assert len(
            await labels_at_the_carrier(setup, await shipment_of_session(setup))
        ) == (2 if guard == DuplicateGuard.COMPENSABLE else 1)

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


def test_a_booking_no_call_of_which_left_is_cancelled_without_one(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup) -> None:
        await make_carrier(setup, CarrierTrackingMode.PUSH_FAT)
        await approve_at_the_psp(setup)
        await drain_all_but(setup, ConsumerName.CARRIER_BOOK)
        setup.wired.network.refuse_next = 1
        await try_then_refuse(setup, ConsumerName.CARRIER_BOOK)
        asked = await _ask(setup)
        assert isinstance(asked, Cancellation)
        assert asked.state == CancellationState.CANCELLED
        await drain(setup)
        await _assert_cancelled(setup)
        assert (
            await labels_at_the_carrier(setup, await shipment_of_session(setup)) == []
        )

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


@pytest.mark.parametrize(
    "guard", [DuplicateGuard.VENDOR_CONSTRAINT, DuplicateGuard.COMPENSABLE]
)
def test_a_booking_that_may_have_a_label_waits_for_it_after_a_resend_that_never_left(
    database_url: str, guard: DuplicateGuard, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        await make_carrier(setup, CarrierTrackingMode.PUSH_FAT, guard)
        await fault(setup, "timeout_after_work")
        await approve_at_the_psp(setup)
        await drain_all_but(setup, ConsumerName.CARRIER_BOOK)
        await try_then_refuse(setup, ConsumerName.CARRIER_BOOK)
        asked = await _ask(setup)
        assert isinstance(asked, Cancellation)
        assert asked.state == CancellationState.ASKED
        await drain(setup)
        await _assert_cancelled(setup)

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


def test_a_booking_refused_after_the_request_is_cancelled_with_its_reason(
    database_url: str,
    rng: random.Random,
) -> None:
    buyer = SG_ADDRESS | {addresses.LINE1: "REFUSE 1 Example Road"}

    async def body(setup: Setup) -> None:
        await make_carrier(setup, CarrierTrackingMode.PUSH_FAT)
        await fault(setup, "fail_500")
        await approve_at_the_psp(setup)
        await _work_now(setup)
        asked = await _ask(setup)
        assert isinstance(asked, Cancellation)
        assert asked.state == CancellationState.ASKED
        await drain(setup)
        ended = await _assert_cancelled(setup)
        assert ended.failure == ShipmentFailure.ADDRESS_REFUSED

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng, buyer=buyer))


async def _book_again(setup: Setup) -> object:
    shipment = await shipment_of_session(setup)
    async with await connect(setup.url) as conn, transaction(conn):
        return await book_again(conn, shipment.id, ACTOR, setup.clock[0], setup.rng)


def test_a_shipment_without_a_label_is_cancelled_at_once_and_not_booked_again(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup) -> None:
        await approve_at_the_psp(setup)
        await drain(setup)
        failed = await shipment_of_session(setup)
        assert failed.booking_state == BookingState.LABEL_FAILED
        asked = await _ask(setup)
        assert isinstance(asked, Cancellation)
        assert asked.state == CancellationState.CANCELLED
        assert await _book_again(setup) == NotRetryable("not_stuck")
        await drain(setup)
        assert (await _assert_cancelled(setup)).failure == failed.failure

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


@pytest.mark.parametrize("asked_first", [True, False])
def test_a_booking_nobody_can_tell_of_waits_for_a_person(
    database_url: str, asked_first: bool, rng: random.Random
) -> None:
    """Nobody was given a label, so the carrier cannot have the parcel; whether one
    is live there, a person asks."""

    async def body(setup: Setup) -> None:
        await make_carrier(setup, CarrierTrackingMode.PUSH_FAT, DuplicateGuard.NONE)
        await fault(setup, "fail_500")
        await approve_at_the_psp(setup)
        if asked_first:
            await _work_now(setup)
            await _ask(setup)
        await drain(setup)
        stuck = await shipment_of_session(setup)
        assert stuck.booking_state == BookingState.NEEDS_PERSON
        if not asked_first:
            await _ask(setup)
        assert await _state(setup) == CancellationState.BY_HAND
        assert await _book_again(setup) == NotRetryable("cancel_asked")
        assert await _answer(setup, carrier_has_it) == NotByHand()
        assert await _answer(setup, confirm_cancelled) == CancelEnded()
        await drain(setup)
        await _assert_cancelled(setup)

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


# --- an extra label the carrier has the parcel under --------------------------


@pytest.mark.parametrize("both", [False, True])
def test_an_extra_label_that_cannot_be_cancelled_is_the_one_we_keep(
    database_url: str, both: bool, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        carrier = await make_carrier(
            setup, CarrierTrackingMode.PUSH_FAT, DuplicateGuard.COMPENSABLE
        )
        await fault(setup, "timeout_after_work")
        await approve_at_the_psp(setup)
        await _work_now(setup)
        (first,) = await labels_at_the_carrier(setup, await shipment_of_session(setup))
        # The second booking, whose answer is lost too, so both wait to be found.
        await fault(setup, "timeout_after_work")
        setup.clock[0] += timedelta(minutes=2)
        await _work_now(setup)
        labels = await labels_at_the_carrier(setup, await shipment_of_session(setup))
        assert len(labels) >= 2
        extra = labels[-1] if labels[-1] != first else labels[0]
        for label in labels if both else [extra]:
            await release_events(setup, carrier, label.tracking_number)
        await drain(setup)
        shipment = await shipment_of_session(setup)
        if both:
            assert shipment.booking_state == BookingState.NEEDS_PERSON
            return
        assert shipment.booking_state == BookingState.LABELLED
        assert shipment.tracking_number == extra.tracking_number
        assert await _live(setup) == 1

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


# --- the money ----------------------------------------------------------------


@pytest.mark.parametrize("reason", [RefundReason.WITHDRAWAL, RefundReason.LOST])
@pytest.mark.parametrize("units", [1, 2])
def test_what_an_earlier_refund_gave_back_of_the_shipping_returns_to_who_bore_it(
    database_url: str,
    reason: RefundReason,
    units: int,
    rng: random.Random,
) -> None:
    """The merchant or we had borne it, as the carrier was still owed it."""

    async def body(setup: Setup) -> None:
        await make_carrier(setup, CarrierTrackingMode.PUSH_FAT)
        await labelled_shipment(setup)
        order_id = await only_order(setup)
        assert reason in (RefundReason.WITHDRAWAL, RefundReason.LOST)
        held = await balance_of(setup, "shipping_payable")
        held += await balance_of(setup, "duties_payable")
        await made_refund(setup, order_id, units, reason)
        await drain(setup)
        owed = await balance_of(setup, "merchant_payable")
        borne = await balance_of(setup, "refund_borne")
        await _ask(setup)
        await drain(setup)
        for emptied in ("shipping_payable", "duties_payable", "refund_payable"):
            assert await balance_of(setup, emptied) == 0, emptied
        refunds = await _refunds(setup)
        assert len(refunds) == (2 if units == 1 else 1)
        if units == 1:
            return
        # All of it had gone back, so all we held returns, and nothing else moves.
        merchant_back = await balance_of(setup, "merchant_payable") - owed
        ours_back = await balance_of(setup, "refund_borne") - borne
        match reason:
            case RefundReason.WITHDRAWAL:
                assert (merchant_back, ours_back) == (held, 0)
            case _:
                assert (merchant_back, ours_back) == (0, held)

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng, price=DUTIABLE))


# --- at once ------------------------------------------------------------------


async def _another_order(setup: Setup) -> Setup:
    """Paid, its label not booked yet."""
    quoted = await quoted_session(
        setup.url, setup.shop.merchant_id, SGD_PRICE, setup.rng, setup.clock[0]
    )
    order = replace(setup, session_id=quoted.session_id, option=quoted.option)
    await approve_at_the_psp(order)
    await drain_all_but(order, ConsumerName.CARRIER_BOOK)
    return order


def _raced(setup: Setup, race: Race) -> Setup:
    return replace(
        setup,
        wired=wire(
            setup.url,
            lambda: setup.clock[0],
            lambda: setup.rng,
            open_connection=race.open_connection,
            open_at_fakes=race.open_at_fakes,
        ),
    )


async def _ask_and_work(order: Setup, race: Race, work: bool) -> None:
    shipment = await shipment_of_session(order)
    async with await connect(order.url, open_connection=race.open_connection) as conn:
        async with transaction(conn):
            await ask_cancel(conn, shipment.id, BUYER, order.clock[0], order.rng)
        if work:
            await drain_once(
                conn, order.wired.http, ENV, KEYS, order.clock[0], order.rng
            )


async def _work_once(order: Setup, race: Race) -> None:
    async with await connect(order.url, open_connection=race.open_connection) as worker:
        await drain_once(
            worker, order.wired.http, ENV, KEYS, order.clock[0], order.rng, 1
        )


def test_a_request_beside_the_booking_leaves_no_live_label(
    database_url: str, rng: random.Random
) -> None:
    """Before the call no label is made; during it the label is cancelled once it
    comes; after it the label is ours to cancel."""

    async def body(setup: Setup) -> None:
        await make_carrier(setup, CarrierTrackingMode.PUSH_FAT)
        waited = 0
        made: set[int] = set()
        for stop in range(0, 20, 2):
            order = await _another_order(setup)
            race = new_race(second_stops_at(stop))
            raced = _raced(order, race)
            await run_race(
                setup.url,
                race,
                [_work_once(raced, race), _ask_and_work(raced, race, False)],
            )
            waited += waited_at_a_lock(race)
            await drain(order)
            await _assert_nothing_left(order)
            made.add(
                len(
                    await labels_at_the_carrier(order, await shipment_of_session(order))
                )
            )
        assert waited > 0
        assert made == {0, 1}

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


async def _assert_nothing_left(order: Setup) -> None:
    """Of one order among others: no label live, and the buyer refunded once."""
    assert await _state(order) == CancellationState.CANCELLED
    assert await _live(order) == 0
    (refund,) = await _refunds(order)
    assert refund.state == RefundState.SUCCEEDED


async def _scan_some_turns_in(
    order: Setup, race: Race, carrier: Carrier, number: TrackingNumber | None
) -> None:
    """Asking and calling take many turns and a scan few: without a wait it would
    always be first."""
    async with await connect(order.url, open_connection=race.open_connection) as conn:
        for _ in range(order.rng.randrange(60)):
            await conn.execute("SELECT 1")
    await release_events(order, carrier, number)


def test_a_request_beside_the_pickup_is_the_carriers_to_decide(
    database_url: str,
    rng: random.Random,
) -> None:
    """The label stands and nothing goes back, or it is cancelled first: a scan after
    that puts it on the staff list."""

    async def body(setup: Setup) -> None:
        carrier = await make_carrier(setup, CarrierTrackingMode.PUSH_FAT)
        ends: set[CancellationState | None] = set()
        for _ in range(RACES):
            order = await _another_order(setup)
            await drain(order)
            number = (await shipment_of_session(order)).tracking_number
            race = new_race(turns_from(setup.rng))
            raced = _raced(order, race)
            await run_race(
                setup.url,
                race,
                [
                    _scan_some_turns_in(raced, race, carrier, number),
                    _ask_and_work(raced, race, True),
                ],
            )
            await drain(order)
            state = await _state(order)
            ends.add(state)
            after = await shipment_of_session(order)
            assert after.tracking_status == TrackingStatus.PICKED_UP
            match state:
                case CancellationState.CANCELLED:
                    await _assert_nothing_left(order)
                    async with await connect(setup.url) as conn:
                        listed = await recent_shipments(conn, 0)
                    assert after.id in {shipment.id for shipment in listed}
                case CancellationState.TOO_LATE:
                    await _assert_stands(order)
                case None:
                    assert after.booking_state == BookingState.LABELLED
                    assert await _refunds(order) == []
                case CancellationState.ASKED | CancellationState.BY_HAND:
                    raise AssertionError(after)
        assert {CancellationState.CANCELLED, CancellationState.TOO_LATE} <= ends

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


@pytest.mark.parametrize("consumer", CANCEL_CONSUMERS)
def test_a_cancellation_met_again_changes_nothing(
    database_url: str, consumer: LocalConsumer, rng: random.Random
) -> None:
    """With an earlier refund, whose shipping was released."""

    async def body(setup: Setup) -> None:
        await make_carrier(setup, CarrierTrackingMode.PUSH_FAT)
        shipment = await labelled_shipment(setup)
        await made_refund(setup, shipment.order_id, 1)
        await drain(setup)
        await _ask(setup)
        await drain(setup)
        entries = "SELECT count(*) FROM journal_entry"
        booked = await count_rows(setup.url, entries)
        fact = ShipmentCancelledV1(shipment_id=shipment.id, order_id=shipment.order_id)
        async with await connect(setup.url) as conn, transaction(conn):
            await run_local(conn, consumer, fact, ENV, setup.clock[0], setup.rng)
        await drain(setup)
        assert await count_rows(setup.url, entries) == booked
        assert len(await _refunds(setup)) == 2
        await _assert_cancelled(setup)

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng, price=DUTIABLE))
