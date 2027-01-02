"""Disputes and their money (docs/design-disputes.md §2, §3): the bank acts at the fake
PSP, and what we hold, book, refund and decide follows."""

import asyncio
import random
from dataclasses import replace

import msgspec
import pytest
from postgresql_kit.connection import transaction
from postgresql_kit.rows import has_row

from mor.carriers.records import CarrierTrackingMode
from mor.db.connect import Connection, connect
from mor.disputes.decisions import (
    DisputeDecided,
    DisputeNotDecided,
    DisputeVerdict,
    decide_dispute,
)
from mor.disputes.inbound import apply_event
from mor.disputes.polling import start_dispute_listing
from mor.disputes.records import DisputeBearer, DisputeCause
from mor.ids import PspEventId, PspPaymentId
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.payments.attempts import lock_attempt
from mor.psp.port import DisputeStatus, SettlementMode, StatusMode
from mor.refunds.records import RefundState
from mor.refunds.requests import (
    DisputeOpen,
    NotRefundable,
    RefundMade,
    TriedAgain,
)
from mor.shipments.cancelling import ask_cancel
from tests.disputes.support import (
    DisputeLine,
    bank,
    decide,
    dispute,
    dispute_lines,
    first_news,
    other_payments,
    our_dispute,
    settle,
    start_reading,
)
from tests.helpers import count_rows
from tests.payments.psp_calls import tell
from tests.payments.support import (
    ACTOR,
    FAT_SALE_KEYED,
    Setup,
    attempts_of,
    drain,
    with_setup,
)
from tests.quote.fixtures import CONVERTED, quote_market
from tests.races import second_waits, waits_holding_nothing
from tests.refunds.support import (
    again,
    ask,
    ask_on,
    balance_of,
    end_at_the_psp,
    made_refund,
    only_order,
    paid_order,
    tries_seen,
)
from tests.returns.support import (
    Sold,
    asked,
    depot,
    paid_back,
    scan,
    sent_parcel,
    with_sold,
)
from tests.shipments.support import (
    labelled_shipment,
    make_carrier,
)


VND_PRICE = Money(500_000, Currency.VND)
# The webhook's signature is refused, so its news stays at the PSP.
UNHEARD = "bad_signature"
FEE = 1500  # what the fake keeps for a card's dispute


async def _paid(setup: Setup) -> int:
    """An order, paid; what its buyer paid."""
    await paid_order(setup)
    await drain(setup)
    return (await attempts_of(setup))[-1].amount.amount_minor


async def _held(setup: Setup) -> tuple[int, ...]:
    """What disputes hold, and what they cost us."""
    return (
        await balance_of(setup, "dispute_held"),
        await balance_of(setup, "dispute_borne"),
    )


# --- the aggregate --------------------------------------------------------------------


@pytest.mark.parametrize("mode", list(StatusMode))
def test_a_dispute_is_heard_and_followed_in_every_wiring(
    database_url: str, mode: StatusMode, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        paid = await _paid(setup)
        polled = mode == StatusMode.POLL
        async with await connect(setup.url) as conn, transaction(conn):
            started = await start_dispute_listing(
                conn, setup.shop.account.id, ACTOR, setup.clock[0], setup.rng
            )
        assert started == polled

        async def heard() -> None:
            if polled:
                setup.clock[0] += setup.shop.account.settlement_interval
            await drain(setup)

        clearing = await balance_of(setup, "psp_clearing")
        theirs = await dispute(setup, paid, push="twice")
        await heard()
        assert (await our_dispute(setup, theirs)).state == DisputeStatus.NEEDS_RESPONSE
        assert await _held(setup) == (paid, 0)
        assert await balance_of(setup, "psp_clearing") == clearing - paid

        await tell(setup, f"disputes/{theirs}/release", {"outcome": "won"})
        await heard()
        assert (await our_dispute(setup, theirs)).state == DisputeStatus.WON
        assert await _held(setup) == (0, 0)
        assert await balance_of(setup, "psp_clearing") == clearing
        assert await count_rows(setup.url, "SELECT count(*) FROM dispute") == 1
        events = "SELECT count(*) FROM dispute_event"
        assert await count_rows(setup.url, events) == 4

    asyncio.run(
        with_setup(database_url, replace(FAT_SALE_KEYED, status_mode=mode), body, rng)
    )


def test_news_said_again_newest_first_changes_nothing(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        paid = await _paid(setup)
        theirs = await dispute(setup, paid, push=UNHEARD)
        for outcome in ("won", "lost"):
            unheard: dict[str, str | int] = {"outcome": outcome, "push": UNHEARD}
            await tell(setup, f"disputes/{theirs}/release", unheard)
        for _ in range(2):
            await tell(setup, "events/redeliver", {"all": True})
            await drain(setup)
            assert (await our_dispute(setup, theirs)).state == DisputeStatus.LOST
            assert await _held(setup) == (0, paid)

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


def test_an_inquiry_takes_nothing_and_leaves_room_for_a_refund(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup) -> None:
        paid = await _paid(setup)
        theirs = await dispute(setup, paid, stage="inquiry")
        await drain(setup)
        assert (await our_dispute(setup, theirs)).state == DisputeStatus.INQUIRY
        order_id = await only_order(setup)
        assert isinstance(await ask(setup, order_id, 1), RefundMade)
        await bank(setup, theirs, "closed")
        assert (await our_dispute(setup, theirs)).state == DisputeStatus.CLOSED
        assert await _held(setup) == (0, 0)

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


@pytest.mark.parametrize("wrong", ["currency", "payment", "amount"])
def test_news_that_does_not_fit_its_payment_is_kept_for_a_person(
    database_url: str, wrong: str, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        paid = await _paid(setup)
        theirs = await dispute(setup, paid)
        await drain(setup)
        said = await first_news(setup, theirs)
        odd = PspEventId("odd")
        match wrong:
            case "currency":
                said = msgspec.structs.replace(
                    said, vendor_event_id=odd, currency="VND"
                )
            case "payment":
                another = PspPaymentId("another")
                said = msgspec.structs.replace(
                    said, vendor_event_id=odd, provider_payment_id=another
                )
            case _:
                said = msgspec.structs.replace(
                    said, vendor_event_id=odd, amount_minor=0
                )
        async with await connect(setup.url) as conn, transaction(conn):
            attempt = await lock_attempt(conn, said.payment_attempt_id)
            await apply_event(conn, attempt, said, setup.clock[0], setup.rng)
        unmatched = (
            "SELECT count(*) FROM psp_event_unmatched WHERE vendor_event_id = 'odd'"
        )
        assert await count_rows(setup.url, unmatched) == 1
        assert (await our_dispute(setup, theirs)).state == DisputeStatus.NEEDS_RESPONSE
        assert await _held(setup) == (paid, 0)

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


# --- a loss, and who bears it ---------------------------------------------------------


def test_a_loss_is_ours_until_a_person_says_otherwise(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        paid = await _paid(setup)
        await start_reading(setup)
        await other_payments(setup)
        owed = await balance_of(setup, "merchant_payable")
        theirs = await dispute(setup, paid)
        await drain(setup)
        ours = DisputeBearer.OURS
        assert await decide(setup, theirs, 1, ours) == DisputeNotDecided("not_lost")
        await bank(setup, theirs, "lost")
        assert await _held(setup) == (0, paid)

        theirs_to_bear = DisputeBearer.MERCHANT
        assert await decide(setup, theirs, 1, theirs_to_bear) == DisputeNotDecided(
            "not_settled"
        )
        await settle(setup)
        assert await dispute_lines(setup) == [DisputeLine("dispute", "booked", None)]
        fee = await balance_of(setup, "psp_fee_variance")
        for cause in (DisputeCause.FRAUD, DisputeCause.UNRECOGNISED):
            assert await decide(setup, theirs, 1, theirs_to_bear, cause) == (
                DisputeNotDecided("not_the_merchants_cause")
            )
        assert await decide(setup, theirs, 1, ours, DisputeCause.OTHER) == (
            DisputeNotDecided("note_missing")
        )

        decided = await decide(setup, theirs, 1, theirs_to_bear)
        assert isinstance(decided, DisputeDecided), decided
        assert decided.borne is not None
        assert decided.borne.fee_minor == FEE
        assert decided.borne.merchant == Money(paid + FEE, Currency.SGD)
        assert await _held(setup) == (0, 0)
        assert await balance_of(setup, "merchant_payable") == owed + paid + FEE
        assert await balance_of(setup, "psp_fee_variance") == fee - FEE

        # The form sent twice, then a person who thinks again.
        assert await decide(setup, theirs, 1, theirs_to_bear) == DisputeNotDecided(
            "decided_meanwhile"
        )
        assert await decide(setup, theirs, 2, ours, DisputeCause.FRAUD) == (
            DisputeDecided(2, None)
        )
        assert await _held(setup) == (0, paid)
        assert await balance_of(setup, "merchant_payable") == owed
        assert await balance_of(setup, "psp_fee_variance") == fee

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


def test_a_late_win_takes_the_loss_and_its_decision_back(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        paid = await _paid(setup)
        await start_reading(setup)
        await other_payments(setup)
        owed = await balance_of(setup, "merchant_payable")
        theirs = await dispute(setup, paid)
        await bank(setup, theirs, "lost")
        await settle(setup)
        theirs_to_bear = DisputeBearer.MERCHANT
        assert isinstance(
            await decide(setup, theirs, 1, theirs_to_bear), DisputeDecided
        )

        await bank(setup, theirs, "won")
        assert await _held(setup) == (0, 0)
        assert await balance_of(setup, "merchant_payable") == owed
        assert await decide(setup, theirs, 2, theirs_to_bear) == DisputeNotDecided(
            "not_lost"
        )

        # Lost again: a new loss, which no decision is about.
        await bank(setup, theirs, "lost")
        assert await _held(setup) == (0, paid)
        assert (await our_dispute(setup, theirs)).losses == 2
        await other_payments(setup)
        owed = await balance_of(setup, "merchant_payable")
        await settle(setup)
        again_theirs = await decide(setup, theirs, 2, theirs_to_bear)
        assert isinstance(again_theirs, DisputeDecided), again_theirs
        assert await balance_of(setup, "merchant_payable") == owed + paid + FEE

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


def test_the_conversion_fee_is_never_the_merchants(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        paid = await _paid(setup)
        await start_reading(setup)
        collected = -await balance_of(setup, "fx_fee_collected")
        assert collected > 0
        await other_payments(setup, VND_PRICE)
        before = await balance_of(setup, "fx_fee_collected")
        half = await dispute(setup, paid // 2)
        rest = await dispute(setup, paid - paid // 2)
        await bank(setup, half, "lost")
        await bank(setup, rest, "lost")
        await settle(setup)
        given_back = 0
        for theirs in (half, rest):
            decided = await decide(setup, theirs, 1, DisputeBearer.MERCHANT)
            assert isinstance(decided, DisputeDecided), decided
            assert decided.borne is not None
            assert decided.borne.merchant.currency == Currency.VND
            assert decided.borne.conversion_fee_minor > 0
            given_back += decided.borne.conversion_fee_minor
        assert given_back in (collected - 1, collected)
        after = await balance_of(setup, "fx_fee_collected")
        assert after - before == given_back
        assert await _held(setup) == (0, 0)

    asyncio.run(
        with_setup(
            database_url,
            FAT_SALE_KEYED,
            body,
            rng,
            price=VND_PRICE,
            market=quote_market({"fees": CONVERTED}),
        )
    )


# --- settlement ---------------------------------------------------------------------


@pytest.mark.parametrize("mode", list(SettlementMode))
def test_a_line_books_the_fee_once_its_money_moved(
    database_url: str, mode: SettlementMode, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        paid = await _paid(setup)
        await start_reading(setup)
        await settle(setup)
        variance = await balance_of(setup, "psp_fee_variance")
        await other_payments(setup)
        theirs = await dispute(setup, paid)
        await drain(setup)
        await bank(setup, theirs, "won", "lost")
        await settle(setup)
        assert await dispute_lines(setup) == [
            DisputeLine("dispute", "booked", None),
            DisputeLine("dispute_returned", "booked", None),
            DisputeLine("dispute", "booked", None),
        ]
        assert await balance_of(setup, "psp_fee_variance") == 3 * variance + FEE
        unbalanced = (
            "SELECT count(*) FROM settlement_payout WHERE reconciliation <> 'balanced'"
        )
        assert await count_rows(setup.url, unbalanced) == 0

    asyncio.run(
        with_setup(
            database_url, replace(FAT_SALE_KEYED, settlement_mode=mode), body, rng
        )
    )


def test_a_line_that_comes_first_asks_for_the_dispute_s_news(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup) -> None:
        paid = await _paid(setup)
        await start_reading(setup)
        await other_payments(setup)
        theirs = await dispute(setup, paid, push=UNHEARD)
        await settle(setup)
        assert (await our_dispute(setup, theirs)).state == DisputeStatus.NEEDS_RESPONSE
        assert await dispute_lines(setup) == [DisputeLine("dispute", "booked", None)]
        assert await _held(setup) == (paid, 0)

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


# --- refunds beside a dispute -------------------------------------------------------


def test_nothing_is_refunded_while_one_is_open_nor_what_one_took(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup) -> None:
        paid = await _paid(setup)
        order_id = await only_order(setup)
        theirs = await dispute(setup, paid)
        await drain(setup)
        assert await ask(setup, order_id, 1) == NotRefundable("disputed")
        await bank(setup, theirs, "lost")
        assert await ask(setup, order_id, 1) == NotRefundable("taken_by_dispute")
        await bank(setup, theirs, "won")
        assert isinstance(await ask(setup, order_id, 1), RefundMade)

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


def test_a_refund_is_not_tried_again_while_one_is_open(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        paid = await _paid(setup)
        order_id = await only_order(setup)
        made = await made_refund(setup, order_id, 1)
        await drain(setup)
        await end_at_the_psp(setup, (await tries_seen(setup))[0], "failed")
        await drain(setup)
        assert (await tries_seen(setup))[0].state == RefundState.FAILED
        theirs = await dispute(setup, paid)
        await drain(setup)
        assert await again(setup, made.refund_id) == DisputeOpen()
        await bank(setup, theirs, "won")
        assert isinstance(await again(setup, made.refund_id), TriedAgain)

    asyncio.run(
        with_setup(database_url, replace(FAT_SALE_KEYED, refunds="pending"), body, rng)
    )


@pytest.mark.parametrize(("outcome", "refunds"), [("won", 1), ("lost", 0)])
def test_a_cancelled_order_is_refunded_once_its_dispute_is_won(
    database_url: str, outcome: str, refunds: int, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        await make_carrier(setup, CarrierTrackingMode.PUSH_FAT)
        shipment = await labelled_shipment(setup)
        paid = (await attempts_of(setup))[-1].amount.amount_minor
        theirs = await dispute(setup, paid)
        await drain(setup)
        async with await connect(setup.url) as conn, transaction(conn):
            await ask_cancel(conn, shipment.id, ACTOR, setup.clock[0], setup.rng)
        await drain(setup)
        counted = "SELECT count(*) FROM refund WHERE reason = 'cancelled'"
        assert await count_rows(setup.url, counted) == 0
        await bank(setup, theirs, outcome)
        assert await count_rows(setup.url, counted) == refunds
        # A second end finds it done.
        await bank(setup, theirs, "lost" if outcome == "won" else "won")
        assert await count_rows(setup.url, counted) == 1

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


def test_a_return_that_came_back_meanwhile_is_refunded_after(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        return_id = await asked(setup, sold)
        paid = (await attempts_of(setup))[-1].amount.amount_minor
        theirs = await dispute(setup, paid)
        await drain(setup)
        await scan(setup, sold.carrier, await sent_parcel(setup, return_id), whole=True)
        assert await paid_back(setup) == []
        await bank(setup, theirs, "won")
        (refunded,) = await paid_back(setup)
        assert refunded.return_id == return_id

    with_sold(database_url, depot(), body, rng)


def test_a_refund_beside_a_dispute_s_opening_waits_and_is_refused(
    database_url: str,
    rng: random.Random,
) -> None:
    """Pinned: both hold the attempt, so a refund asked while the dispute is being made
    sees it."""

    async def body(setup: Setup) -> None:
        paid = await _paid(setup)
        order_id = await only_order(setup)
        theirs = await dispute(setup, paid, push=UNHEARD)
        said = await first_news(setup, theirs)
        answers: list[RefundMade | NotRefundable] = []

        async def opens(conn: Connection) -> None:
            attempt = await lock_attempt(conn, said.payment_attempt_id)
            await apply_event(conn, attempt, said, setup.clock[0], setup.rng)

        async def refunds(conn: Connection) -> None:
            answers.append(await ask_on(conn, setup, order_id, 1))

        await second_waits(setup.url, opens, refunds)
        assert answers == [NotRefundable("disputed")]

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


def test_a_decision_locks_the_attempt_before_its_dispute(
    database_url: str, rng: random.Random
) -> None:
    """Pinned: the bank's news takes them in that order too."""

    async def body(setup: Setup) -> None:
        theirs = await dispute(setup, await _paid(setup))
        await drain(setup)
        ours = await our_dispute(setup, theirs)

        async def decides(conn: Connection) -> None:
            await decide_dispute(
                conn,
                ours.id,
                1,
                DisputeVerdict(
                    DisputeBearer.MERCHANT, DisputeCause.NOT_AS_DESCRIBED, ""
                ),
                ACTOR,
                setup.clock[0],
                setup.rng,
            )

        async def dispute_is_free(conn: Connection) -> bool:
            return await has_row(
                conn,
                "SELECT 1 FROM dispute WHERE id = %(id)s FOR UPDATE SKIP LOCKED",
                {"id": ours.id},
            )

        await waits_holding_nothing(
            setup.url,
            lambda conn: lock_attempt(conn, ours.attempt_id),
            decides,
            dispute_is_free,
        )

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))
