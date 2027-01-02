"""A buyer's return from being asked to its refund (docs/design-refunds.md §8)."""

import random
from dataclasses import dataclass, replace
from datetime import timedelta

import pytest
from messaging_kit.outcome import Applied, Done, Ran
from postgresql_kit.connection import transaction
from postgresql_kit.rows import has_row, one_value

from mor.carriers.records import CarrierTrackingMode
from mor.db.connect import Connection, connect
from mor.ids import ReturnRequestId
from mor.merchants.return_settings import KeepIt
from mor.messaging.consumers import run_local
from mor.messaging.facts import ReturnApprovedV1, ShipmentPollDueV1
from mor.messaging.routing import ConsumerName
from mor.messaging.worker import find_candidates, run_one
from mor.orders.store import lock_order
from mor.refunds.records import RefundBearer, RefundReason
from mor.refunds.requests import RefundMade
from mor.returns.flow import refund_return
from mor.returns.records import ReturnState
from mor.returns.requests import (
    AskedBefore,
    ClaimDecided,
    ClaimNotDecided,
    NotRefundedWithout,
    NotReopened,
    NotReturnable,
    ReturnAsked,
    ReturnReopened,
    approve_claim,
    lock_with_order,
    refund_without_return,
    reject_claim,
    reopen_return,
)
from mor.returns.review import recent_returns
from mor.returns.store import lock_return
from mor.shipments.cancelling import IsAReturn, ask_cancel, cancel_offered
from mor.shipments.flow import BookingRetried, NotRetryable, book_again
from mor.shipments.polling import (
    FetchCall,
    complete_poll,
    fetch_page,
    prepare_poll,
)
from mor.shipments.records import (
    BookingState,
    CarrierTarget,
    Disregard,
    PollingState,
    ShipmentFailure,
    TrackingStatus,
)
from mor.shipments.store import lock_shipment, recent_shipments, shipment_events
from tests.flow.correction_actions import correct_as_shown
from tests.helpers import ENV, KEYS
from tests.payments.support import (
    FAT_SALE_KEYED,
    SG_ADDRESS,
    Setup,
    drain,
    drain_all_but,
)
from tests.races import second_waits, waits_holding_nothing
from tests.refunds.support import made_refund
from tests.returns.support import (
    BUYER,
    DAY,
    HOUR,
    MERCHANT,
    STAFF,
    PaidBack,
    Sold,
    ask,
    asked,
    carrier_is_back,
    carrier_leaves,
    claimed,
    depot,
    paid_back,
    read_return,
    return_parcel,
    returns_of,
    scan,
    sent_parcel,
    step,
    with_sold,
)
from tests.shipments.support import release_events, shipment_of_session


def _back(return_id: ReturnRequestId, units: int = 1) -> PaidBack:
    return PaidBack(
        return_id=return_id,
        reason=RefundReason.WITHDRAWAL,
        bearer=RefundBearer.MERCHANT,
        units=units,
    )


# --- where the goods go ---------------------------------------------------------


@pytest.mark.parametrize("wanted", [None, KeepIt()])
def test_goods_the_buyer_keeps_are_refunded_at_once(
    database_url: str, wanted: KeepIt | None, rng: random.Random
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        return_id = await asked(setup, sold)
        assert not (await read_return(setup, return_id)).goes_back
        assert await return_parcel(setup, return_id) is None
        assert await paid_back(setup) == [_back(return_id)]

    with_sold(database_url, wanted, body, rng)


def test_goods_sent_back_are_refunded_once_they_arrive(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        outbound = await shipment_of_session(setup)
        return_id = await asked(setup, sold)
        parcel = await sent_parcel(setup, return_id)
        assert parcel.sequence == 1
        assert parcel.booking_state == BookingState.LABELLED
        assert parcel.parcel == outbound.parcel
        async with await connect(setup.url) as conn:
            told = await one_value(
                conn,
                """
                SELECT original_export_declaration_no AS number
                FROM fake_vendor.carrier_shipment
                WHERE tracking_number = %(tracking)s ORDER BY tracking_number
                """,
                {"tracking": parcel.tracking_number},
                str,
            )
            sent = await one_value(
                conn,
                "SELECT sum(quantity)::int FROM shipment_customs_line"
                " WHERE shipment_id = %(shipment)s",
                {"shipment": parcel.id},
                int,
            )
        assert outbound.export_declaration_no is not None
        assert told == str(outbound.export_declaration_no)
        assert sent == 1  # of the two sold

        await scan(setup, sold.carrier, parcel, whole=False)
        assert await paid_back(setup) == []
        await scan(setup, sold.carrier, parcel, whole=True)
        assert await paid_back(setup) == [_back(return_id)]
        arrived = await sent_parcel(setup, return_id)
        assert arrived.tracking_status == TrackingStatus.DELIVERED
        assert arrived.return_window_ends_at is None

        setup.clock[0] += 31 * DAY  # its 14 days and its last day come and go
        await drain(setup)
        assert await paid_back(setup) == [_back(return_id)]
        assert (await read_return(setup, return_id)).state == ReturnState.APPROVED

    with_sold(database_url, depot(), body, rng)


def test_the_buyer_waits_no_longer_than_14_days_once_it_is_sent(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        begun = setup.clock[0]
        return_id = await asked(setup, sold)
        parcel = await sent_parcel(setup, return_id)
        await scan(setup, sold.carrier, parcel, whole=False)
        setup.clock[0] = begun + 14 * DAY - HOUR
        await drain(setup)
        assert await paid_back(setup) == []
        setup.clock[0] = begun + 14 * DAY
        await drain(setup)
        assert await paid_back(setup) == [_back(return_id)]
        await scan(setup, sold.carrier, parcel, whole=True)
        assert await paid_back(setup) == [_back(return_id)]

    with_sold(database_url, depot(), body, rng)


@pytest.mark.parametrize("prefix", ["LOST", "DESTROY", "RETURN"])
def test_a_return_that_never_arrives_is_refunded_all_the_same(
    database_url: str, prefix: str, rng: random.Random
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        return_id = await asked(setup, sold)
        parcel = await sent_parcel(setup, return_id)
        await scan(setup, sold.carrier, parcel, whole=True)
        assert await paid_back(setup) == []
        setup.clock[0] += 14 * DAY
        await drain(setup)
        assert await paid_back(setup) == [_back(return_id)]

    with_sold(database_url, depot(f"{prefix} 9 Depot Lane"), body, rng)


def test_a_parcel_sent_after_14_days_is_refunded_when_the_carrier_has_it(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        return_id = await asked(setup, sold)
        setup.clock[0] += 20 * DAY
        await drain(setup)
        assert await paid_back(setup) == []
        parcel = await sent_parcel(setup, return_id)
        await scan(setup, sold.carrier, parcel, whole=False)
        assert await paid_back(setup) == [_back(return_id)]

    with_sold(database_url, depot(), body, rng)


# --- not sent in time -----------------------------------------------------------


def test_a_return_not_sent_in_time_closes_and_a_person_opens_it_again(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        return_id = await asked(setup, sold)
        assert await step(setup, reopen_return, return_id) == NotReopened("not_closed")
        closes_at = (await read_return(setup, return_id)).closes_at
        assert closes_at is not None
        setup.clock[0] = closes_at - timedelta(minutes=5)
        await drain(setup)
        assert (await read_return(setup, return_id)).state == ReturnState.APPROVED
        setup.clock[0] = closes_at
        await drain(setup)
        assert (await read_return(setup, return_id)).state == ReturnState.CLOSED

        # Scanned after the close, it refunds nothing until a person says so.
        parcel = await sent_parcel(setup, return_id)
        await scan(setup, sold.carrier, parcel, whole=False)
        assert await paid_back(setup) == []
        begun = setup.clock[0]
        opened = await step(setup, reopen_return, return_id)
        assert opened == ReturnReopened(begun + 30 * DAY)
        assert await paid_back(setup) == [_back(return_id)]

    with_sold(database_url, depot(), body, rng)


def test_a_return_opened_again_closes_by_its_new_day(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        return_id = await asked(setup, sold)
        setup.clock[0] += 31 * DAY
        await drain(setup)
        opened = await step(setup, reopen_return, return_id)
        assert isinstance(opened, ReturnReopened), opened
        setup.clock[0] = opened.closes_at - HOUR
        await drain(setup)
        assert (await read_return(setup, return_id)).state == ReturnState.APPROVED
        setup.clock[0] = opened.closes_at
        await drain(setup)
        assert (await read_return(setup, return_id)).state == ReturnState.CLOSED
        assert await paid_back(setup) == []

    with_sold(database_url, depot(), body, rng)


def test_a_return_whose_scan_was_a_mistake_closes_after_its_last_day(
    database_url: str,
    rng: random.Random,
) -> None:
    """The close came due while the scan stood, and nothing else would ask for it."""

    async def body(setup: Setup, sold: Sold) -> None:
        return_id = await asked(setup, sold)
        closes_at = (await read_return(setup, return_id)).closes_at
        assert closes_at is not None
        parcel = await sent_parcel(setup, return_id)
        setup.clock[0] = closes_at
        await release_events(setup, sold.carrier, parcel.tracking_number)
        async with await connect(setup.url) as worker:
            for consumer in (
                ConsumerName.CARRIER_INBOX_DECODE,
                ConsumerName.SHIPMENT_EVENT_APPLY,
                ConsumerName.RETURN_CLOSE,
            ):
                for candidate in await find_candidates(worker, setup.clock[0], 50):
                    if candidate.consumer == consumer:
                        ran = await run_one(
                            worker,
                            setup.wired.http,
                            ENV,
                            KEYS,
                            candidate,
                            setup.clock[0],
                            setup.rng,
                        )
                        assert isinstance(ran, Ran), ran
        assert (await read_return(setup, return_id)).state == ReturnState.APPROVED
        scanned = await sent_parcel(setup, return_id)
        assert scanned.tracking_status != TrackingStatus.NONE
        async with await connect(setup.url) as conn:
            (scan_seen,) = await shipment_events(conn, parcel.id)
            change = Disregard(CarrierTarget(scan_seen.carrier_event_id))
            await correct_as_shown(conn, parcel.id, change, setup.clock[0], setup.rng)
        await drain(setup)
        assert (await read_return(setup, return_id)).state == ReturnState.CLOSED
        assert await paid_back(setup) == []

    with_sold(database_url, depot(), body, rng)


def test_a_correction_does_not_wait_for_a_step_that_holds_the_return(
    database_url: str,
    rng: random.Random,
) -> None:
    """Such a step takes the parcel next: see the same test of an order
    (`tests/shipments/test_corrections.py`)."""

    async def body(setup: Setup, sold: Sold) -> None:
        return_id = await asked(setup, sold)
        parcel = await sent_parcel(setup, return_id)
        await scan(setup, sold.carrier, parcel, whole=True)
        for _ in range(4):
            setup.clock[0] += 6 * HOUR
            await drain(setup)
        assert (await sent_parcel(setup, return_id)).polling_state == PollingState.OVER
        now = setup.clock[0]
        async with (
            await connect(setup.url) as step_conn,
            await connect(setup.url) as person,
        ):
            arrived = (await shipment_events(person, parcel.id))[-1]
            change = Disregard(CarrierTarget(arrived.carrier_event_id))
            await person.execute("SET lock_timeout = '5s'")
            async with transaction(step_conn):
                await lock_return(step_conn, return_id)
                await correct_as_shown(person, parcel.id, change, now, setup.rng)
        corrected = await sent_parcel(setup, return_id)
        assert corrected.tracking_status != TrackingStatus.DELIVERED
        assert corrected.polling_state == PollingState.POLLING

    with_sold(database_url, depot(), body, rng, mode=CarrierTrackingMode.POLL)


def test_units_refunded_since_the_close_open_no_return_again(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        return_id = await asked(setup, sold, quantity=2)
        setup.clock[0] += 31 * DAY
        await drain(setup)
        await made_refund(setup, sold.order_id, 1)
        assert await step(setup, reopen_return, return_id) == NotReopened("units_gone")

    with_sold(database_url, depot(), body, rng)


def test_a_parcel_sent_late_is_opened_again_for_what_is_still_owed_of_it(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        return_id = await asked(setup, sold, quantity=2)
        setup.clock[0] += 31 * DAY
        await drain(setup)
        parcel = await sent_parcel(setup, return_id)
        await scan(setup, sold.carrier, parcel, whole=True)
        await made_refund(setup, sold.order_id, 1)
        setup.clock[0] += DAY
        assert isinstance(await step(setup, reopen_return, return_id), ReturnReopened)
        await drain(setup)
        assert [(back.return_id, back.units) for back in await paid_back(setup)] == [
            (None, 1),
            (return_id, 1),
        ]

    with_sold(database_url, depot(), body, rng)


def test_a_return_opened_again_while_its_carrier_is_asked_is_asked_anew(
    database_url: str,
    rng: random.Random,
) -> None:
    """The page asked for before is kept; the poll that follows is the new one's."""

    async def body(setup: Setup, sold: Sold) -> None:
        return_id = await asked(setup, sold)
        setup.clock[0] += 31 * DAY
        await drain(setup)
        parcel = await sent_parcel(setup, return_id)
        assert parcel.polling_state == PollingState.POLLING
        wanted = ShipmentPollDueV1(shipment_id=parcel.id, number=parcel.poll_number)
        now = setup.clock[0]
        async with await connect(setup.url) as conn:
            async with transaction(conn):
                call = await prepare_poll(conn, wanted, now, setup.rng)
            assert isinstance(call, FetchCall)
            page = await fetch_page(setup.wired.http, ENV, call)
            async with transaction(conn):
                again = await reopen_return(conn, return_id, STAFF, now, setup.rng)
            assert isinstance(again, ReturnReopened)
            async with transaction(conn):
                done = await complete_poll(conn, wanted, call, page, now, setup.rng)
            assert done == Done(Applied())
        after = await sent_parcel(setup, return_id)
        assert after.polling_state == PollingState.POLLING
        assert after.poll_number == parcel.poll_number + 1

    with_sold(database_url, depot(), body, rng, mode=CarrierTrackingMode.POLL)


def test_a_carrier_that_is_polled_is_asked_until_the_return_arrives(
    database_url: str,
    rng: random.Random,
) -> None:
    async def later(setup: Setup) -> None:
        for _ in range(4):
            setup.clock[0] += 6 * HOUR
            await drain(setup)

    async def body(setup: Setup, sold: Sold) -> None:
        await later(setup)
        return_id = await asked(setup, sold)
        setup.clock[0] += 31 * DAY
        await later(setup)
        assert (await read_return(setup, return_id)).state == ReturnState.CLOSED
        setup.clock[0] += 15 * DAY
        await later(setup)
        silent = await sent_parcel(setup, return_id)
        assert silent.polling_state == PollingState.OVER
        assert isinstance(await step(setup, reopen_return, return_id), ReturnReopened)
        assert (
            await sent_parcel(setup, return_id)
        ).polling_state == PollingState.POLLING
        await scan(setup, sold.carrier, silent, whole=True)
        await later(setup)
        arrived = await sent_parcel(setup, return_id)
        assert arrived.tracking_status == TrackingStatus.DELIVERED
        assert arrived.polling_state == PollingState.OVER
        assert await paid_back(setup) == [_back(return_id)]

    with_sold(database_url, depot(), body, rng, mode=CarrierTrackingMode.POLL)


# --- asking ---------------------------------------------------------------------


def test_a_form_sent_twice_makes_one_return(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        return_id = await asked(setup, sold)
        again = await ask(setup, sold)
        assert isinstance(again, AskedBefore)
        assert again.made.id == return_id
        assert await ask(setup, sold, number=3) == NotReturnable("number_ahead")
        assert len(await returns_of(setup, sold)) == 1

    with_sold(database_url, KeepIt(), body, rng)


def test_a_unit_is_in_one_open_return(database_url: str, rng: random.Random) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        assert await ask(setup, sold, quantity=0) == NotReturnable("no_units")
        assert await ask(setup, sold, line=1) == NotReturnable("more_than_left")
        assert await ask(setup, sold, quantity=3) == NotReturnable("more_than_left")
        await asked(setup, sold)
        refused = await ask(setup, sold, number=2, quantity=2)
        assert refused == NotReturnable("more_than_left")
        await asked(setup, sold, number=2)
        refused = await ask(setup, sold, number=3)
        assert refused == NotReturnable("more_than_left")
        # Both are closed, so their units may be asked back again, inside the window
        # only: a claim has none.
        setup.clock[0] += 31 * DAY
        await drain(setup)
        assert await ask(setup, sold, number=3) == NotReturnable("window_closed")
        claim = await ask(
            setup,
            sold,
            number=3,
            quantity=2,
            reason=RefundReason.NOT_AS_DESCRIBED,
            explanation="it is blue",
        )
        assert isinstance(claim, ReturnAsked)

    with_sold(database_url, depot(), body, rng)


def test_a_withdrawal_ends_with_its_window(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        closes_at = (await shipment_of_session(setup)).return_window_ends_at
        assert closes_at is not None
        setup.clock[0] = closes_at
        assert await ask(setup, sold) == NotReturnable("window_closed")
        setup.clock[0] = closes_at - timedelta(microseconds=1)
        assert isinstance(await ask(setup, sold), ReturnAsked)

    with_sold(database_url, KeepIt(), body, rng)


def test_a_parcel_on_its_way_can_be_withdrawn_from_but_not_claimed_about(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        assert await ask(setup, sold) == NotReturnable("not_sent")
        await scan(setup, sold.carrier, await shipment_of_session(setup), whole=False)
        early = await ask(
            setup, sold, reason=RefundReason.DEFECTIVE, explanation="torn"
        )
        assert early == NotReturnable("not_delivered")
        return_id = await asked(setup, sold)
        assert (await read_return(setup, return_id)).state == ReturnState.APPROVED

    with_sold(database_url, depot(), body, rng, arrives=False)


def test_a_parcel_that_never_reached_the_buyer_is_not_returned(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        assert await ask(setup, sold) == NotReturnable("not_with_buyer")

    lost = SG_ADDRESS | {"line1": f"LOST {SG_ADDRESS['line1']}"}
    with_sold(database_url, depot(), body, rng, buyer=lost)


def test_an_account_that_gives_no_parts_back_takes_all_that_is_left(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        assert await ask(setup, sold) == NotReturnable("whole_only")
        return_id = await asked(setup, sold, quantity=2)
        assert await paid_back(setup) == [_back(return_id, 2)]

    whole = replace(FAT_SALE_KEYED, partial_refunds=False)
    with_sold(database_url, KeepIt(), body, rng, wiring=whole)


def test_units_refunded_while_the_parcel_travels_are_not_refunded_again(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        return_id = await asked(setup, sold, quantity=2)
        await made_refund(setup, sold.order_id, 1)
        setup.clock[0] += HOUR
        parcel = await sent_parcel(setup, return_id)
        await scan(setup, sold.carrier, parcel, whole=True)
        paid = await paid_back(setup)
        assert [(one.return_id, one.units) for one in paid] == [
            (None, 1),
            (return_id, 1),
        ]

    with_sold(database_url, depot(), body, rng)


# --- a claim ----------------------------------------------------------------------


def test_a_claim_waits_for_an_answer(database_url: str, rng: random.Random) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        unsaid = await ask(setup, sold, reason=RefundReason.DEFECTIVE, explanation=" ")
        assert unsaid == NotReturnable("not_explained")
        return_id = await claimed(setup, sold)
        assert (await read_return(setup, return_id)).state == ReturnState.REQUESTED
        assert await paid_back(setup) == []
        assert await step(setup, approve_claim, return_id, MERCHANT) == ClaimDecided()
        assert [paid.reason for paid in await paid_back(setup)] == [
            RefundReason.DEFECTIVE
        ]
        again = await step(setup, approve_claim, return_id, MERCHANT)
        assert again == ClaimNotDecided("decided_before")

    with_sold(database_url, KeepIt(), body, rng)


def test_a_claim_is_refused_with_a_reason_and_its_units_are_free_again(
    database_url: str,
    rng: random.Random,
) -> None:
    async def reject(
        setup: Setup, return_id: ReturnRequestId, because: str
    ) -> ClaimDecided | ClaimNotDecided:
        async with await connect(setup.url) as conn, transaction(conn):
            return await reject_claim(
                conn, return_id, because, MERCHANT, setup.clock[0], setup.rng
            )

    async def body(setup: Setup, sold: Sold) -> None:
        return_id = await claimed(setup, sold, quantity=2)
        blank = await reject(setup, return_id, "  ")
        assert blank == ClaimNotDecided("reason_missing")
        assert await reject(setup, return_id, " worn already ") == ClaimDecided()
        held = await read_return(setup, return_id)
        assert held.state == ReturnState.REJECTED
        assert held.rejected_because == "worn already"
        await drain(setup)
        assert await paid_back(setup) == []
        await asked(setup, sold, number=2, quantity=2)

    with_sold(database_url, KeepIt(), body, rng)


def test_staff_decide_once_the_merchants_time_is_over(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        return_id = await claimed(setup, sold)
        due = (await read_return(setup, return_id)).answer_due_at
        assert due is not None
        setup.clock[0] = due
        late = await step(setup, approve_claim, return_id, MERCHANT)
        assert late == ClaimNotDecided("staff_decide")
        assert await step(setup, approve_claim, return_id, STAFF) == ClaimDecided()

    with_sold(database_url, KeepIt(), body, rng)


def test_a_claim_about_units_refunded_since_is_not_approved(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        return_id = await claimed(setup, sold, quantity=2)
        await made_refund(setup, sold.order_id, 2)
        done = await step(setup, approve_claim, return_id)
        assert done == ClaimNotDecided("refunded")

    with_sold(database_url, KeepIt(), body, rng)


def test_the_buyers_wait_counts_from_the_claim(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        return_id = await claimed(setup, sold)
        setup.clock[0] += 15 * DAY  # judged late, by staff
        assert await step(setup, approve_claim, return_id) == ClaimDecided()
        assert await paid_back(setup) == []
        parcel = await sent_parcel(setup, return_id)
        await scan(setup, sold.carrier, parcel, whole=False)
        assert len(await paid_back(setup)) == 1

    with_sold(database_url, depot(), body, rng)


# --- no label -----------------------------------------------------------------------


@dataclass(frozen=True)
class _Waits:
    """Whether it is on either staff list as one a person has to see to."""

    on_returns: bool
    on_labels: bool


async def _waits(setup: Setup, return_id: ReturnRequestId) -> _Waits:
    async with await connect(setup.url) as conn:
        parcel = await sent_parcel(setup, return_id)
        on_returns = False
        for seen in await recent_returns(conn, setup.clock[0], 0):
            on_returns = on_returns or seen.id == return_id
        on_labels = False
        for shipment in await recent_shipments(conn, 0):
            on_labels = on_labels or (
                shipment.id == parcel.id and shipment.waits_for_person
            )
    return _Waits(on_returns, on_labels)


async def _book(
    setup: Setup, return_id: ReturnRequestId
) -> BookingRetried | NotRetryable:
    parcel = await sent_parcel(setup, return_id)
    async with await connect(setup.url) as conn, transaction(conn):
        booked = await book_again(conn, parcel.id, STAFF, setup.clock[0], setup.rng)
    await drain(setup)
    return booked


def test_a_return_without_a_carrier_account_waits_for_a_person(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        await carrier_leaves(setup)
        return_id = await asked(setup, sold)
        failed = await sent_parcel(setup, return_id)
        assert failed.booking_state == BookingState.LABEL_FAILED
        assert failed.failure == ShipmentFailure.NO_CARRIER_ACCOUNT
        assert await _book(setup, return_id) == NotRetryable("no_carrier_account")
        await carrier_is_back(setup)
        assert isinstance(await _book(setup, return_id), BookingRetried)
        booked = await sent_parcel(setup, return_id)
        assert booked.booking_state == BookingState.LABELLED
        assert (await read_return(setup, return_id)).closes_at is not None
        refused = await step(setup, refund_without_return, return_id)
        assert refused == NotRefundedWithout("has_label")

    with_sold(database_url, depot(), body, rng)


def test_a_buyer_refunded_without_a_return_gets_no_label(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        await carrier_leaves(setup)
        return_id = await asked(setup, sold)
        done = await step(setup, refund_without_return, return_id)
        assert isinstance(done, RefundMade), done
        assert await paid_back(setup) == [_back(return_id)]
        again = await step(setup, refund_without_return, return_id)
        assert again == NotRefundedWithout("refunded")
        await carrier_is_back(setup)
        assert await _book(setup, return_id) == NotRetryable("refunded_without")

    with_sold(database_url, depot(), body, rng)


def test_a_return_without_a_label_waits_on_nobody_once_its_units_are_refunded(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        await carrier_leaves(setup)
        return_id = await asked(setup, sold)
        assert await _waits(setup, return_id) == _Waits(on_returns=True, on_labels=True)
        await made_refund(setup, sold.order_id, 2)
        assert await _waits(setup, return_id) == _Waits(
            on_returns=False, on_labels=False
        )
        again = await step(setup, refund_without_return, return_id)
        assert again == NotRefundedWithout("refunded")
        await carrier_is_back(setup)
        assert await _book(setup, return_id) == NotRetryable("refunded_without")

    with_sold(database_url, depot(), body, rng)


# --- its shipment ---------------------------------------------------------------------


def test_a_returns_label_is_not_cancelled(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        return_id = await asked(setup, sold)
        parcel = await sent_parcel(setup, return_id)
        assert not cancel_offered(parcel, None)
        async with await connect(setup.url) as conn, transaction(conn):
            refused = await ask_cancel(
                conn, parcel.id, BUYER, setup.clock[0], setup.rng
            )
        assert refused == IsAReturn()

    with_sold(database_url, depot(), body, rng)


def test_its_arrival_and_its_14_days_at_once_refund_it_once(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        return_id = await asked(setup, sold)
        parcel = await sent_parcel(setup, return_id)
        setup.clock[0] += 14 * DAY
        await release_events(setup, sold.carrier, parcel.tracking_number, whole=True)
        await drain_all_but(setup, ConsumerName.RETURN_REFUND)
        assert await paid_back(setup) == []

        async def refund(conn: Connection) -> None:
            locked = await lock_with_order(conn, return_id)
            await refund_return(
                conn, locked.order, locked.held, setup.clock[0], setup.rng
            )

        await second_waits(setup.url, refund, refund)
        await drain(setup)
        assert await paid_back(setup) == [_back(return_id)]

    with_sold(database_url, depot(), body, rng)


def test_a_refund_waits_for_a_step_that_holds_the_parcel(
    database_url: str, rng: random.Random
) -> None:
    """Pinned: whether the parcel arrived is read under its lock."""

    async def body(setup: Setup, sold: Sold) -> None:
        return_id = await asked(setup, sold)
        parcel = await sent_parcel(setup, return_id)

        async def refund(conn: Connection) -> None:
            locked = await lock_with_order(conn, return_id)
            await refund_return(
                conn, locked.order, locked.held, setup.clock[0], setup.rng
            )

        await second_waits(
            setup.url, lambda conn: lock_shipment(conn, parcel.id), refund
        )
        assert await paid_back(setup) == []

    with_sold(database_url, depot(), body, rng)


def test_a_returns_refund_locks_the_order_before_the_return(
    database_url: str, rng: random.Random
) -> None:
    """Pinned: every step that takes both does so in that order."""

    async def body(setup: Setup, sold: Sold) -> None:
        return_id = await asked(setup, sold)
        approved = ReturnApprovedV1(return_id=return_id, order_id=sold.order_id)

        async def refund(conn: Connection) -> None:
            await run_local(
                conn,
                ConsumerName.RETURN_REFUND,
                approved,
                ENV,
                setup.clock[0],
                setup.rng,
            )

        async def return_is_free(conn: Connection) -> bool:
            return await has_row(
                conn,
                "SELECT 1 FROM return_request WHERE id = %(id)s FOR UPDATE SKIP LOCKED",
                {"id": return_id},
            )

        await waits_holding_nothing(
            setup.url,
            lambda conn: lock_order(conn, sold.order_id),
            refund,
            return_is_free,
        )

    with_sold(database_url, depot(), body, rng)
