"""The monthly payout run over real orders (docs/design-payouts.md §3 to §5): what it
pays, holds back, carries over and waits for, and that a month is paid once."""

from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from fractions import Fraction

import httpx2
from postgresql_kit.connection import transaction
from postgresql_kit.rows import fetch_all, one_value

from mor.db.connect import Connection, connect
from mor.ids import JournalKey, MerchantPayoutDestinationId, OrderId
from mor.ledger.account import DisputeBorne, MerchantPayable
from mor.ledger.entry import build_entry, credit, debit
from mor.ledger.store import record_entry
from mor.markets.store import load_market
from mor.merchants.records import KybState
from mor.merchants.store import set_kyb_state
from mor.money.amount import Money
from mor.money.convert import converted_minor
from mor.money.currency import Currency
from mor.money.rounding import RoundingMode
from mor.payouts.balance import merchant_balance
from mor.payouts.records import PayoutCurrency, PayoutMethod, RunState
from mor.payouts.review import RunSeen, recent_runs
from mor.payouts.run import holds_left, run_month
from mor.payouts.settings import (
    NewDestination,
    account_number_place,
    add_payout_currency,
    lock_payee,
    set_destination,
    set_payout_terms,
)
from mor.public_ids import merchant_public_id
from mor.sealed import unseal
from tests.bank.support import book_at_bank, cut, look_again, open_bank
from tests.helpers import KEYS, count_rows
from tests.payments.support import ACTOR, Setup, drain
from tests.quote.fixtures import quote_market
from tests.races import second_waits
from tests.refunds.support import balance_of
from tests.returns.support import Sold, with_sold


PRICE = 5000  # two units of SGD 25
LATER = timedelta(days=60)  # past any return window of the test market
SAME_SITE = {"origin": "http://mor"}


def _sgd(minimum: int, fee: int = 100) -> PayoutCurrency:
    return PayoutCurrency(
        PayoutMethod.LOCAL_TRANSFER,
        Money(minimum, Currency.SGD),
        Money(fee, Currency.SGD),
    )


async def _releasable(setup: Setup) -> None:
    account = await open_bank(setup)
    await cut(setup)
    await look_again(setup)
    await book_at_bank(setup, account)
    await look_again(setup)
    setup.clock[0] += LATER
    await drain(setup)


async def _set_up(
    setup: Setup, paid_in: PayoutCurrency, *, reserve_bps: int | None = 0
) -> None:
    """Its order is safe to pay, and its first run is due on the next 1st."""
    await _releasable(setup)
    async with await connect(setup.url) as conn, transaction(conn):
        now = setup.clock[0]
        await add_payout_currency(conn, paid_in, ACTOR, now)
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


def _next_first(now: datetime) -> datetime:
    after = (now.date().replace(day=1) + timedelta(days=32)).replace(day=1)
    return datetime(after.year, after.month, 1, tzinfo=UTC)


async def _next_month(setup: Setup) -> RunSeen:
    """The clock at the next 1st, its run done; the run."""
    first = _next_first(setup.clock[0])
    setup.clock[0] = first
    await drain(setup)
    runs = await _runs(setup)
    assert runs[0].month == first.date(), runs
    return runs[0]


async def _runs(setup: Setup) -> list[RunSeen]:
    async with await connect(setup.url) as conn:
        return await recent_runs(conn, setup.shop.merchant_id, 50)


async def _reserve(setup: Setup) -> list[int]:
    async with await connect(setup.url) as conn:
        holds = await holds_left(conn, setup.shop.merchant_id)
    left: list[int] = []
    for hold in holds:
        left.append(hold.left.amount_minor)
    # The rows are the ledger's reserve.
    assert sum(left) == -await balance_of(setup, "reserve")
    return left


async def _deduct(setup: Setup, order_id: OrderId, amount_minor: int) -> None:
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


def test_a_payout_takes_the_released_order_once_and_holds_back_the_reserve(
    database_url: str,
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        await _set_up(setup, _sgd(1000), reserve_bps=1000)
        run = await _next_month(setup)
        assert (run.state, run.paid_minor, run.transfer_fee_minor, run.orders) == (
            RunState.PAYOUT_MADE,
            4500,
            0,
            1,
        )
        assert await balance_of(setup, "merchant_payable") == 0
        assert await balance_of(setup, "merchant_payout_in_transit") == -4500
        assert await _reserve(setup) == [500]
        page = f"http://mor/staff/payouts/{merchant_public_id(setup.shop.merchant_id)}"
        shown = (await setup.wired.control.get(page)).text
        assert "45.00 SGD waits for approval" in shown
        assert "5.00 SGD" in shown

        # The order stays released, and what comes off it later is a debt.
        assert (await _next_month(setup)).state == RunState.NOTHING_DUE
        await _deduct(setup, sold.order_id, 200)
        async with await connect(setup.url) as conn:
            merchant_id = setup.shop.merchant_id
            looked = await merchant_balance(conn, merchant_id, setup.clock[0])
        assert looked.orders == ()
        assert looked.rest == (Money(-200, Currency.SGD),)
        assert looked.currencies[0].payable_minor == -200

        # The reserve covers it, and what is left ends after its 120 days.
        assert (await _next_month(setup)).state == RunState.NOTHING_DUE
        assert await balance_of(setup, "merchant_payable") == 0
        assert await _reserve(setup) == [300]
        for _ in range(2):
            await _next_month(setup)
        assert await _reserve(setup) == []
        assert (await _runs(setup))[0].state == RunState.CARRIED_OVER
        assert await balance_of(setup, "merchant_payable") == -300

    with_sold(database_url, None, body)


def test_a_debt_beyond_the_reserve_stays_a_debt(database_url: str) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        await _set_up(setup, _sgd(1000), reserve_bps=1000)
        await _next_month(setup)
        await _deduct(setup, sold.order_id, 800)
        assert (await _next_month(setup)).state == RunState.NOTHING_DUE
        assert await _reserve(setup) == []
        assert await balance_of(setup, "merchant_payable") == 300

    with_sold(database_url, None, body)


def test_too_little_is_carried_over_three_months_then_paid_less_the_fee(
    database_url: str,
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        await _set_up(setup, _sgd(PRICE + 1))
        for _ in range(3):
            run = await _next_month(setup)
            assert (run.state, run.left_minor) == (RunState.CARRIED_OVER, PRICE)
            assert await balance_of(setup, "merchant_payable") == -PRICE
        assert await count_rows(setup.url, "SELECT count(*) FROM merchant_payout") == 0
        run = await _next_month(setup)
        assert (run.state, run.paid_minor, run.transfer_fee_minor, run.orders) == (
            RunState.PAYOUT_MADE,
            PRICE - 100,
            100,
            1,
        )
        assert await balance_of(setup, "transfer_fee_collected") == -100

    with_sold(database_url, None, body)


def test_a_payout_in_another_currency_waits_for_a_young_rate(
    database_url: str,
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        in_vnd = PayoutCurrency(
            PayoutMethod.LOCAL_TRANSFER,
            Money(500_000, Currency.VND),
            Money(10_000, Currency.VND),
        )
        await _set_up(setup, in_vnd, reserve_bps=500)
        run = await _next_month(setup)
        assert run.state == RunState.WAITING_FOR_RATE
        assert await balance_of(setup, "merchant_payable") == -PRICE

        # Past the next 1st: the waiting month is still the only one.
        setup.clock[0] += timedelta(days=32)
        await drain(setup)
        assert len(await _runs(setup)) == 1

        market = quote_market()
        rates = tuple(
            replace(fx, as_of=setup.clock[0].date()) for fx in market.fx_rates
        )
        async with await connect(setup.url) as conn, transaction(conn):
            fresh = replace(market, fx_rates=rates)
            await load_market(conn, fresh, "test", ACTOR, setup.clock[0], setup.rng)
        setup.clock[0] += timedelta(days=1)
        await drain(setup)
        after, waited = await _runs(setup)
        rate = Fraction("25600") * Fraction("1.1165") / Fraction("1.4309")
        expected = converted_minor(
            Money(PRICE - 250, Currency.SGD), Currency.VND, rate, RoundingMode.HALF_EVEN
        )
        assert (waited.id, waited.state) == (run.id, RunState.PAYOUT_MADE)
        assert (waited.paid_minor, waited.currency) == (expected, Currency.VND)
        assert after.state == RunState.NOTHING_DUE
        # What it was worth went through `fx_position`; the reserve kept its currency.
        assert await balance_of(setup, "merchant_payable") == 0
        in_transit = await balance_of(setup, "merchant_payout_in_transit", Currency.VND)
        assert in_transit == -expected
        assert await _reserve(setup) == [250]

    with_sold(database_url, None, body)


def test_a_month_is_stopped_without_terms_or_our_approval_and_the_next_still_comes(
    database_url: str,
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        await _set_up(setup, _sgd(1000), reserve_bps=None)
        assert (await _next_month(setup)).state == RunState.NO_TERMS
        merchant_id = setup.shop.merchant_id
        async with await connect(setup.url) as conn, transaction(conn):
            now = setup.clock[0]
            payee = await lock_payee(conn, merchant_id)
            assert payee is not None
            assert await set_payout_terms(conn, payee, 1, 0, ACTOR, now, setup.rng)
            await set_kyb_state(
                conn, merchant_id, KybState.SUSPENDED, ACTOR, now, setup.rng
            )
        assert (await _next_month(setup)).state == RunState.NOT_APPROVED
        assert await balance_of(setup, "merchant_payable") == -PRICE
        async with await connect(setup.url) as conn, transaction(conn):
            await set_kyb_state(
                conn, merchant_id, KybState.APPROVED, ACTOR, now, setup.rng
            )
        assert (await _next_month(setup)).paid_minor == PRICE

    with_sold(database_url, None, body)


def test_two_runs_of_one_month_at_once_pay_it_once(database_url: str) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        await _set_up(setup, _sgd(1000))
        month = _next_first(setup.clock[0]).date()

        async def run(conn: Connection) -> None:
            payee = await lock_payee(conn, setup.shop.merchant_id)
            assert payee is not None
            await run_month(conn, payee, month, setup.clock[0], setup.rng)

        await second_waits(setup.url, run, run)
        assert len(await _runs(setup)) == 1
        assert await balance_of(setup, "merchant_payout_in_transit") == -PRICE
        due = "SELECT count(*) FROM outbox WHERE message_type = 'merchant_payout_due'"
        # The first month's, which nobody delivered here, and one for the month after.
        assert await count_rows(setup.url, due) == 2

    with_sold(database_url, None, body)


@dataclass(frozen=True, kw_only=True)
class _Stored:
    id: MerchantPayoutDestinationId
    account_number: bytes
    sealed_with: int
    last_four: str


async def _post(setup: Setup, form: str, data: dict[str, str]) -> str:
    """Sent from the merchant's page; the page after it."""
    page = f"http://mor/staff/payouts/{merchant_public_id(setup.shop.merchant_id)}"
    sent = await setup.wired.control.post(
        f"{page}/{form}", data=data, headers=SAME_SITE
    )
    assert sent.status_code == 303, sent.text
    shown = await setup.wired.control.get(
        str(httpx2.URL(page).join(sent.headers["location"]))
    )
    assert shown.status_code == 200, shown.text
    return shown.text


def test_staff_set_the_reserve_and_the_account_each_once_per_page_shown(
    database_url: str,
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        async with await connect(setup.url) as conn, transaction(conn):
            await add_payout_currency(conn, _sgd(1000), ACTOR, setup.clock[0])
        assert "at most 10%" in await _post(
            setup, "terms", {"number": "1", "reserve": "10.01"}
        )
        shown = await _post(setup, "terms", {"number": "1", "reserve": "7.5"})
        assert "7.5% of what the newly paid orders add" in shown
        assert "set meanwhile" in await _post(
            setup, "terms", {"number": "1", "reserve": "0"}
        )

        account = {
            "number": "1",
            "currency": "SGD",
            "holder": "Synthetic Co",
            "bank": "Test Bank",
            "account_number": "0123-456 789",
        }
        for changed, why in (
            ({"account_number": "12?456789"}, "6 to 34 letters and digits"),
            ({"holder": " "}, "both needed"),
            ({"currency": "EUR"}, "do not pay out in that currency"),
        ):
            assert why in await _post(setup, "destination", account | changed)
        shown = await _post(setup, "destination", account)
        assert "account ending in 6789" in shown
        assert "123456789" not in shown
        assert "set meanwhile" in await _post(setup, "destination", account)
        async with await connect(setup.url) as conn:
            stored = await fetch_all(
                conn,
                "SELECT id, account_number, sealed_with, last_four"
                " FROM merchant_payout_destination ORDER BY id",
                {},
                _Stored,
            )
        assert len(stored) == 1
        opened = unseal(
            KEYS,
            account_number_place(stored[0].id),
            stored[0].account_number,
            stored[0].sealed_with,
        )
        assert opened == "0123456789"

        # A second account starts no second chain of runs.
        moved = account | {"number": "2", "account_number": "9876543210"}
        assert "ending in 3210" in await _post(setup, "destination", moved)
        async with await connect(setup.url) as conn:
            chains = await one_value(
                conn,
                "SELECT count(*) FROM outbox"
                " WHERE message_type = 'merchant_payout_due'",
                {},
                int,
            )
        assert chains == 1

    with_sold(database_url, None, body)
