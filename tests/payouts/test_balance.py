"""What we owe a merchant and what of it is payable (docs/design-payouts.md §1, §2),
over real orders: each is held until its story is over and its money in our bank."""

import asyncio
import random
import uuid

import psycopg
import pytest
from postgresql_kit.connection import transaction

from mor.carriers.records import CarrierTrackingMode
from mor.db.connect import connect
from mor.disputes.decisions import DisputeDecided
from mor.disputes.records import DisputeBearer, DisputeCause
from mor.merchants.return_settings import KeepIt
from mor.money.currency import Currency
from mor.payouts.balance import CurrencyBalance, MerchantBalance, merchant_balance
from mor.payouts.release import Held, HoldReason, Releasable
from mor.public_ids import merchant_public_id
from mor.refunds.records import RefundReason
from mor.refunds.requests import RefundMade
from mor.refunds.undelivered import refund_undelivered
from mor.returns.requests import approve_claim
from mor.shipments.cancelling import ask_cancel
from mor.shipments.records import TrackingStatus
from tests.bank.support import book_at_bank, cut, look_again, open_bank
from tests.disputes.support import bank, decide, dispute
from tests.payments.support import (
    ACTOR,
    FAT_SALE_KEYED,
    SG_ADDRESS,
    Setup,
    attempts_of,
    drain,
    with_setup,
)
from tests.payouts.support import LATER, PRICE, banked
from tests.refunds.support import balance_of
from tests.returns.support import Sold, asked, claimed, scan, step, with_sold
from tests.shipments.support import labelled_shipment, make_carrier, shipment_of_session


async def _look(setup: Setup) -> MerchantBalance:
    async with await connect(setup.url) as conn:
        return await merchant_balance(conn, setup.shop.merchant_id, setup.clock[0])


async def _reasons(setup: Setup) -> tuple[HoldReason, ...]:
    """Of the only order; none: it is payable."""
    looked = await _look(setup)
    assert len(looked.orders) == 1, looked
    match looked.orders[0].release:
        case Releasable():
            return ()
        case Held(reasons=reasons):
            return reasons


async def _sums(setup: Setup) -> CurrencyBalance:
    looked = await _look(setup)
    assert len(looked.currencies) == 1, looked
    found = looked.currencies[0]
    # Whatever is held, the balance is the ledger's.
    assert found.owed_minor == -await balance_of(setup, "merchant_payable")
    return found


def _sgd(owed: int, held: int) -> CurrencyBalance:
    return CurrencyBalance(
        currency=Currency.SGD,
        owed_minor=owed,
        held_minor=held,
        payable_minor=owed - held,
    )


def test_an_order_is_held_until_it_is_settled_banked_and_past_its_window(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        account = await open_bank(setup)
        assert await _reasons(setup) == ("return_window_open", "not_settled")
        assert await _sums(setup) == _sgd(PRICE, PRICE)

        await cut(setup)
        await look_again(setup)
        assert await _reasons(setup) == ("return_window_open", "not_in_bank")
        await book_at_bank(setup, account)
        await look_again(setup)
        assert await _reasons(setup) == ("return_window_open",)
        assert await _sums(setup) == _sgd(PRICE, PRICE)

        setup.clock[0] += LATER
        assert await _reasons(setup) == ()
        assert await _sums(setup) == _sgd(PRICE, 0)
        looked = await _look(setup)
        assert looked.orders[0].order_id == sold.order_id

    with_sold(database_url, None, body, rng)


def test_a_polled_delivery_is_held_until_its_last_look(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        await banked(setup, await open_bank(setup))
        setup.clock[0] += LATER
        assert await _reasons(setup) == ("delivery_still_checked",)
        await drain(setup)
        assert await _reasons(setup) == ()

    with_sold(database_url, None, body, rng, mode=CarrierTrackingMode.POLL)


def test_a_parcel_not_sent_or_on_its_way_holds_its_order(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        await banked(setup, await open_bank(setup))
        assert await _reasons(setup) == ("not_sent",)
        await scan(setup, sold.carrier, await shipment_of_session(setup), whole=False)
        assert await _reasons(setup) == ("on_its_way",)

    with_sold(database_url, None, body, rng, arrives=False)


def test_a_return_holds_the_order_until_its_buyer_is_refunded(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        await banked(setup, await open_bank(setup))
        claim = await claimed(setup, sold)
        setup.clock[0] += LATER
        assert await _reasons(setup) == ("return_open",)
        assert await _sums(setup) == _sgd(PRICE, PRICE)

        await step(setup, approve_claim, claim)
        assert await _reasons(setup) == ()
        left = await _sums(setup)
        assert 0 < left.owed_minor < PRICE
        assert left.held_minor == 0

    with_sold(database_url, KeepIt(), body, rng)


def test_a_refund_of_a_held_order_comes_off_what_it_holds(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        await banked(setup, await open_bank(setup))
        await asked(setup, sold)
        assert await _reasons(setup) == ("return_window_open",)
        left = await _sums(setup)
        assert left.held_minor == left.owed_minor < PRICE

    with_sold(database_url, KeepIt(), body, rng)


def test_a_dispute_holds_the_order_until_it_is_decided_who_bears_it(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        await banked(setup, await open_bank(setup))
        paid = (await attempts_of(setup))[-1].amount.amount_minor
        theirs = await dispute(setup, paid)
        await drain(setup)
        setup.clock[0] += LATER
        assert await _reasons(setup) == ("dispute_open",)

        await bank(setup, theirs, "lost")
        assert await _reasons(setup) == ("loss_undecided",)
        decided = await decide(setup, theirs, 1, DisputeBearer.OURS, DisputeCause.FRAUD)
        assert isinstance(decided, DisputeDecided), decided
        assert await _reasons(setup) == ()
        assert await _sums(setup) == _sgd(PRICE, 0)

        # Won after all, and lost again: a new loss nobody decided on.
        await bank(setup, theirs, "won")
        assert await _reasons(setup) == ()
        await bank(setup, theirs, "lost")
        assert await _reasons(setup) == ("loss_undecided",)

    with_sold(database_url, None, body, rng)


def test_a_lost_parcel_is_payable_in_full_once_its_buyer_is_refunded(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        await banked(setup, await open_bank(setup))
        assert await _reasons(setup) == ("undelivered_not_refunded",)
        shipment = await shipment_of_session(setup)
        async with await connect(setup.url) as conn, transaction(conn):
            made = await refund_undelivered(
                conn,
                shipment.id,
                TrackingStatus.LOST,
                RefundReason.LOST,
                ACTOR,
                setup.clock[0],
                setup.rng,
            )
        assert isinstance(made, RefundMade), made
        await drain(setup)
        assert await _reasons(setup) == ()
        assert await _sums(setup) == _sgd(PRICE, 0)

    buyer = SG_ADDRESS | {"line1": f"LOST {SG_ADDRESS['line1']}"}
    with_sold(database_url, None, body, rng, buyer=buyer)


def test_a_cancelled_orders_debt_is_not_held(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        await make_carrier(setup, CarrierTrackingMode.PUSH_FAT)
        shipment = await labelled_shipment(setup)
        await banked(setup, await open_bank(setup))
        async with await connect(setup.url) as conn, transaction(conn):
            await ask_cancel(conn, shipment.id, ACTOR, setup.clock[0], setup.rng)
        assert await _reasons(setup) == ("not_sent",)
        await drain(setup)
        assert await _reasons(setup) == ()
        # The merchant's price is gone, and it bears our fees.
        left = await _sums(setup)
        assert left.payable_minor == left.owed_minor < 0

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


def test_the_database_refuses_a_merchants_line_without_an_order(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        entry_id = uuid.UUID(int=9)
        with pytest.raises(psycopg.errors.RaiseException, match="names no order"):
            async with await connect(setup.url) as conn, transaction(conn):
                await conn.execute(
                    """
                    INSERT INTO journal_entry
                      (id, idempotency_key, description, effective_at, recorded_at,
                       actor_kind, actor_id, line_count)
                    VALUES (%(id)s, 'raw', 'raw', %(now)s, %(now)s, 'system', 'test',
                            2)
                    """,
                    {"id": entry_id, "now": setup.clock[0]},
                )
                await conn.execute(
                    """
                    INSERT INTO journal_line
                      (entry_id, line_no, account_kind, account_scope, amount_minor,
                       currency)
                    VALUES (%(id)s, 1, 'merchant_payable', %(merchant)s, -500, 'SGD'),
                           (%(id)s, 2, 'rounding', '', 500, 'SGD')
                    """,
                    {"id": entry_id, "merchant": str(setup.shop.merchant_id)},
                )
        assert await _sums(setup) == _sgd(PRICE, PRICE)

    with_sold(database_url, None, body, rng)


def test_the_staff_page_says_why_an_order_is_held(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        listing = await setup.wired.control.get("http://mor/staff/payouts")
        assert listing.status_code == 200
        assert listing.text.count("50.00 SGD") == 2  # owed and held
        public_id = merchant_public_id(setup.shop.merchant_id)
        page = await setup.wired.control.get(f"http://mor/staff/payouts/{public_id}")
        assert "held: the buyer can still return it; the PSP has not" in page.text
        for unknown in ("nobody", f"mer_{'0' * 32}"):
            missing = await setup.wired.control.get(
                f"http://mor/staff/payouts/{unknown}"
            )
            assert missing.status_code == 404, unknown

    with_sold(database_url, None, body, rng)
