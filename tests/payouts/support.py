"""An order that is safe to pay, a merchant with an account, and a month's payout run:
the start of every payout test."""

from datetime import UTC, datetime, timedelta

from postgresql_kit.connection import transaction

from mor.db.connect import connect
from mor.ids import JournalKey, OrderId
from mor.ledger.account import DisputeBorne, MerchantPayable
from mor.ledger.entry import build_entry, credit, debit
from mor.ledger.store import record_entry
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.payouts.records import PayoutCurrency, PayoutMethod, PayoutRail
from mor.payouts.review import RunSeen, recent_runs
from mor.payouts.settings import (
    NewDestination,
    lock_payee,
    set_destination,
    set_payout_currency,
    set_payout_terms,
)
from tests.bank.support import book_at_bank, cut, look_again, open_bank
from tests.helpers import KEYS
from tests.payments.support import ACTOR, Setup, drain


PRICE = 5000  # two units of SGD 25
LATER = timedelta(days=60)  # past any return window of the test market
SAME_SITE = {"origin": "http://mor"}


def sgd(minimum: int, fee: int = 100) -> PayoutCurrency:
    return PayoutCurrency(
        PayoutMethod.LOCAL_TRANSFER,
        Money(minimum, Currency.SGD),
        Money(fee, Currency.SGD),
    )


async def releasable(setup: Setup) -> None:
    account = await open_bank(setup)
    await cut(setup)
    await look_again(setup)
    await book_at_bank(setup, account)
    await look_again(setup)
    setup.clock[0] += LATER
    await drain(setup)


async def set_up(
    setup: Setup,
    paid_in: PayoutCurrency,
    *,
    reserve_bps: int | None = 0,
    rail: PayoutRail | None = None,
) -> None:
    """Its order is safe to pay, and its first run is due on the next 1st."""
    await releasable(setup)
    async with await connect(setup.url) as conn, transaction(conn):
        now = setup.clock[0]
        await set_payout_currency(conn, paid_in, rail, ACTOR, now)
        payee = await lock_payee(conn, setup.shop.merchant_id)
        assert payee is not None
        if reserve_bps is not None:
            assert await set_payout_terms(
                conn, payee, 1, reserve_bps, ACTOR, now, setup.rng
            )
        currency = paid_in.minimum.currency
        new = NewDestination(
            currency=currency,
            holder="Synthetic Co",
            bank="Test Bank",
            account_number="0123-456 789",
        )
        assert (
            await set_destination(conn, payee, 1, new, KEYS, ACTOR, now, setup.rng)
            is None
        )


def next_first(now: datetime) -> datetime:
    after = (now.date().replace(day=1) + timedelta(days=32)).replace(day=1)
    return datetime(after.year, after.month, 1, tzinfo=UTC)


async def next_month(setup: Setup) -> RunSeen:
    """The clock at the next 1st, its run done; the run."""
    first = next_first(setup.clock[0])
    setup.clock[0] = first
    await drain(setup)
    done = await runs(setup)
    assert done[0].month == first.date(), done
    return done[0]


async def runs(setup: Setup) -> list[RunSeen]:
    async with await connect(setup.url) as conn:
        return await recent_runs(conn, setup.shop.merchant_id, 50)


async def deduct(setup: Setup, order_id: OrderId, amount_minor: int) -> None:
    """A deduction from an order, as a lost dispute makes one."""
    amount = Money(amount_minor, Currency.SGD)
    async with await connect(setup.url) as conn, transaction(conn):
        entry = build_entry(
            JournalKey(f"test:{setup.clock[0]}"),
            "test",
            setup.clock[0],
            ACTOR,
            [
                debit(MerchantPayable(setup.shop.merchant_id), amount),
                credit(DisputeBorne(), amount),
            ],
            setup.clock[0],
            setup.rng,
            order_id=order_id,
        )
        await record_entry(conn, entry)
