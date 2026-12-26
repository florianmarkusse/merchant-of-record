"""A buyer's return from being asked to its refund (docs/design-refunds.md §8)."""

from dataclasses import dataclass
from datetime import timedelta

import pytest
from postgresql_kit.connection import transaction
from postgresql_kit.rows import fetch_all, one_value

from mor.carriers.records import CarrierTrackingMode
from mor.db.connect import Connection, connect
from mor.ids import ReturnRequestId
from mor.merchants.return_settings import KeepIt
from mor.messaging.routing import ConsumerName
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
from mor.shipments.cancelling import IsAReturn, ask_cancel, cancel_offered
from mor.shipments.flow import BookingRetried, NotRetryable, book_again
from mor.shipments.records import (
    BookingState,
    PollingState,
    ShipmentFailure,
    TrackingStatus,
)
from tests.payments.support import (
    FAT_SALE_KEYED,
    SG_ADDRESS,
    Setup,
    Wiring,
    drain,
    drain_all_but,
)
from tests.races import second_waits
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
from tests.shipments.support import shipment_of_session


@dataclass(frozen=True)
class _Declared:
    number: str | None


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
    database_url: str, wanted: KeepIt | None
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        return_id = await asked(setup, sold)
        assert not (await read_return(setup, return_id)).goes_back
        assert await return_parcel(setup, return_id) is None
        assert await paid_back(setup) == [_back(return_id)]

    with_sold(database_url, wanted, body)


def test_goods_sent_back_are_refunded_once_they_arrive(database_url: str) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        outbound = await shipment_of_session(setup)
        return_id = await asked(setup, sold)
        parcel = await sent_parcel(setup, return_id)
        assert parcel.sequence == 1
        assert parcel.booking_state == BookingState.LABELLED
        assert parcel.parcel == outbound.parcel
        async with await connect(setup.url) as conn:
            told = await fetch_all(
                conn,
                """
                SELECT original_export_declaration_no AS number
                FROM fake_vendor.carrier_shipment
                WHERE tracking_number = %(tracking)s ORDER BY tracking_number
                """,
                {"tracking": parcel.tracking_number},
                _Declared,
            )
            sent = await one_value(
                conn,
                "SELECT sum(quantity)::int FROM shipment_customs_line"
                " WHERE shipment_id = %(shipment)s",
                {"shipment": parcel.id},
                int,
            )
        assert outbound.export_declaration_no is not None
        assert told == [_Declared(str(outbound.export_declaration_no))]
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

    with_sold(database_url, depot(), body)


def test_the_buyer_waits_no_longer_than_14_days_once_it_is_sent(
    database_url: str,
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

    with_sold(database_url, depot(), body)


@pytest.mark.parametrize("prefix", ["LOST", "DESTROY", "RETURN"])
def test_a_return_that_never_arrives_is_refunded_all_the_same(
    database_url: str, prefix: str
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        return_id = await asked(setup, sold)
        parcel = await sent_parcel(setup, return_id)
        await scan(setup, sold.carrier, parcel, whole=True)
        assert await paid_back(setup) == []
        setup.clock[0] += 14 * DAY
        await drain(setup)
        assert await paid_back(setup) == [_back(return_id)]

    with_sold(database_url, depot(f"{prefix} 9 Depot Lane"), body)


def test_a_parcel_sent_after_14_days_is_refunded_when_the_carrier_has_it(
    database_url: str,
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        return_id = await asked(setup, sold)
        setup.clock[0] += 20 * DAY
        await drain(setup)
        assert await paid_back(setup) == []
        parcel = await sent_parcel(setup, return_id)
        await scan(setup, sold.carrier, parcel, whole=False)
        assert await paid_back(setup) == [_back(return_id)]

    with_sold(database_url, depot(), body)


# --- not sent in time -----------------------------------------------------------


def test_a_return_not_sent_in_time_closes_and_a_person_opens_it_again(
    database_url: str,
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

    with_sold(database_url, depot(), body)


def test_a_return_opened_again_closes_by_its_new_day(database_url: str) -> None:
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

    with_sold(database_url, depot(), body)


def test_units_refunded_since_the_close_open_no_return_again(database_url: str) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        return_id = await asked(setup, sold, quantity=2)
        setup.clock[0] += 31 * DAY
        await drain(setup)
        await made_refund(setup, sold.order_id, 1)
        assert await step(setup, reopen_return, return_id) == NotReopened("units_gone")

    with_sold(database_url, depot(), body)


def test_a_carrier_that_is_polled_is_asked_until_the_return_arrives(
    database_url: str,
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

    with_sold(database_url, depot(), body, mode=CarrierTrackingMode.POLL)


# --- asking ---------------------------------------------------------------------


def test_a_form_sent_twice_makes_one_return(database_url: str) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        return_id = await asked(setup, sold)
        again = await ask(setup, sold)
        assert isinstance(again, AskedBefore)
        assert again.made.id == return_id
        assert await ask(setup, sold, number=3) == NotReturnable("number_ahead")
        assert len(await returns_of(setup, sold)) == 1

    with_sold(database_url, KeepIt(), body)


def test_a_unit_is_in_one_open_return(database_url: str) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        assert await ask(setup, sold, quantity=0) == NotReturnable("no_units")
        assert await ask(setup, sold, line=1) == NotReturnable("unknown_line")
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

    with_sold(database_url, depot(), body)


def test_a_withdrawal_ends_with_its_window(database_url: str) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        closes_at = (await shipment_of_session(setup)).return_window_ends_at
        assert closes_at is not None
        setup.clock[0] = closes_at
        assert await ask(setup, sold) == NotReturnable("window_closed")
        setup.clock[0] = closes_at - timedelta(microseconds=1)
        assert isinstance(await ask(setup, sold), ReturnAsked)

    with_sold(database_url, KeepIt(), body)


def test_a_parcel_on_its_way_can_be_withdrawn_from_but_not_claimed_about(
    database_url: str,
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

    with_sold(database_url, depot(), body, arrives=False)


def test_a_parcel_that_never_reached_the_buyer_is_not_returned(
    database_url: str,
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        assert await ask(setup, sold) == NotReturnable("not_with_buyer")

    lost = SG_ADDRESS | {"line1": f"LOST {SG_ADDRESS['line1']}"}
    with_sold(database_url, depot(), body, buyer=lost)


def test_an_account_that_gives_no_parts_back_takes_all_that_is_left(
    database_url: str,
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        assert await ask(setup, sold) == NotReturnable("whole_only")
        return_id = await asked(setup, sold, quantity=2)
        assert await paid_back(setup) == [_back(return_id, 2)]

    whole = Wiring(
        status_mode=FAT_SALE_KEYED.status_mode,
        capture_mode=FAT_SALE_KEYED.capture_mode,
        guard=FAT_SALE_KEYED.guard,
        partial_refunds=False,
    )
    with_sold(database_url, KeepIt(), body, wiring=whole)


def test_units_refunded_while_the_parcel_travels_are_not_refunded_again(
    database_url: str,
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

    with_sold(database_url, depot(), body)


# --- a claim ----------------------------------------------------------------------


def test_a_claim_waits_for_an_answer(database_url: str) -> None:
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

    with_sold(database_url, KeepIt(), body)


def test_a_claim_is_refused_with_a_reason_and_its_units_are_free_again(
    database_url: str,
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

    with_sold(database_url, KeepIt(), body)


def test_staff_decide_once_the_merchants_time_is_over(database_url: str) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        return_id = await claimed(setup, sold)
        due = (await read_return(setup, return_id)).answer_due_at
        assert due is not None
        setup.clock[0] = due
        late = await step(setup, approve_claim, return_id, MERCHANT)
        assert late == ClaimNotDecided("staff_decide")
        assert await step(setup, approve_claim, return_id, STAFF) == ClaimDecided()

    with_sold(database_url, KeepIt(), body)


def test_a_claim_about_units_refunded_since_is_not_approved(database_url: str) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        return_id = await claimed(setup, sold, quantity=2)
        await made_refund(setup, sold.order_id, 2)
        done = await step(setup, approve_claim, return_id)
        assert done == ClaimNotDecided("refunded")

    with_sold(database_url, KeepIt(), body)


def test_the_buyers_wait_counts_from_the_claim(database_url: str) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        return_id = await claimed(setup, sold)
        setup.clock[0] += 15 * DAY  # judged late, by staff
        assert await step(setup, approve_claim, return_id) == ClaimDecided()
        assert await paid_back(setup) == []
        parcel = await sent_parcel(setup, return_id)
        await scan(setup, sold.carrier, parcel, whole=False)
        assert len(await paid_back(setup)) == 1

    with_sold(database_url, depot(), body)


# --- no label -----------------------------------------------------------------------


async def _carrier_leaves(setup: Setup) -> None:
    """Our account with the carrier ends, so no return is booked with it."""
    async with await connect(setup.url) as conn, transaction(conn):
        await conn.execute("UPDATE carrier_account SET carrier = 'gone'")


async def _carrier_is_back(setup: Setup) -> None:
    async with await connect(setup.url) as conn, transaction(conn):
        await conn.execute("UPDATE carrier_account SET carrier = 'carrier'")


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
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        await _carrier_leaves(setup)
        return_id = await asked(setup, sold)
        failed = await sent_parcel(setup, return_id)
        assert failed.booking_state == BookingState.LABEL_FAILED
        assert failed.failure == ShipmentFailure.NO_CARRIER_ACCOUNT
        assert await _book(setup, return_id) == NotRetryable("no_carrier_account")
        await _carrier_is_back(setup)
        assert isinstance(await _book(setup, return_id), BookingRetried)
        booked = await sent_parcel(setup, return_id)
        assert booked.booking_state == BookingState.LABELLED
        assert (await read_return(setup, return_id)).closes_at is not None
        refused = await step(setup, refund_without_return, return_id)
        assert refused == NotRefundedWithout("has_label")

    with_sold(database_url, depot(), body)


def test_a_buyer_refunded_without_a_return_gets_no_label(database_url: str) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        await _carrier_leaves(setup)
        return_id = await asked(setup, sold)
        done = await step(setup, refund_without_return, return_id)
        assert isinstance(done, RefundMade), done
        assert await paid_back(setup) == [_back(return_id)]
        again = await step(setup, refund_without_return, return_id)
        assert again == NotRefundedWithout("refunded")
        await _carrier_is_back(setup)
        assert await _book(setup, return_id) == NotRetryable("refunded_without")

    with_sold(database_url, depot(), body)


# --- its shipment ---------------------------------------------------------------------


def test_a_returns_label_is_not_cancelled(database_url: str) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        return_id = await asked(setup, sold)
        parcel = await sent_parcel(setup, return_id)
        assert not cancel_offered(parcel, None)
        async with await connect(setup.url) as conn, transaction(conn):
            refused = await ask_cancel(
                conn, parcel.id, BUYER, setup.clock[0], setup.rng
            )
        assert refused == IsAReturn()

    with_sold(database_url, depot(), body)


def test_its_arrival_and_its_14_days_at_once_refund_it_once(database_url: str) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        return_id = await asked(setup, sold)
        parcel = await sent_parcel(setup, return_id)
        setup.clock[0] += 14 * DAY
        told = await setup.wired.control.post(
            f"{sold.carrier.base}/events/release",
            json={"tracking_number": parcel.tracking_number, "all": True},
        )
        assert told.status_code == 200, told.text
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

    with_sold(database_url, depot(), body)
