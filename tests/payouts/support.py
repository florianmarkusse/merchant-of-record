"""An order that is safe to pay, a merchant with an account, and a month's payout run:
the start of every payout test."""

import re
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import httpx2
from postgresql_kit.connection import transaction

from mor.db.connect import connect
from mor.ids import JournalKey, MerchantPayoutId, OrderId
from mor.ledger.account import DisputeBorne, MerchantPayable
from mor.ledger.entry import build_entry, credit, debit
from mor.ledger.store import record_entry
from mor.markets.store import load_market
from mor.messaging.guard import DuplicateGuard
from mor.money.amount import Money, format_major
from mor.money.currency import Currency
from mor.payouts.records import PayoutCurrency, PayoutMethod, PayoutRail
from mor.payouts.review import PayoutHistory, RunSeen, payout_history, recent_runs
from mor.payouts.settings import (
    NewDestination,
    lock_payee,
    set_destination,
    set_payout_currency,
    set_payout_terms,
)
from mor.provider_accounts import ProviderAccountKind
from mor.public_ids import payout_public_id
from mor.rails.accounts import create_rail_account
from mor.rails.port import RailAccount, RailProvider, RailStatusMode
from tests.bank.support import book_at_bank, cut, look_again, open_bank
from tests.helpers import KEYS, VENDOR_TIMEOUT
from tests.payments.support import ACTOR, Setup, drain
from tests.quote.fixtures import quote_market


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


async def top_up(setup: Setup, account: RailAccount, amount: Money) -> None:
    """Money of ours arrives at the fake rail."""
    sent = await setup.wired.control.post(
        f"{account.base_url}/top-up",
        json={"amount": format_major(amount), "currency": amount.currency.value},
    )
    assert sent.status_code == 204, sent.text


async def make_rail(
    setup: Setup,
    guard: DuplicateGuard = DuplicateGuard.VENDOR_CONSTRAINT,
    mode: RailStatusMode = RailStatusMode.PUSH,
    *,
    settles_later: bool = False,
) -> RailAccount:
    async with await connect(setup.url) as conn, transaction(conn):
        account = await create_rail_account(
            conn,
            "test-rail",
            RailProvider.FAKE,
            ProviderAccountKind.FAKE,
            "http://mor/_fake/rail/test-rail",
            VENDOR_TIMEOUT,
            mode,
            guard,
            guard,
            "rail-secret",
            setup.clock[0],
            setup.rng,
        )
    webhook_url = (
        f"http://mor/webhooks/rail/{account.id}"
        if mode == RailStatusMode.PUSH
        else None
    )
    sent = await setup.wired.control.post(
        f"{account.base_url}/setup",
        json={
            "keyed": guard == DuplicateGuard.VENDOR_CONSTRAINT,
            "webhook_url": webhook_url,
            "webhook_secret": account.webhook_secret,
            "settles_later": settles_later,
        },
    )
    assert sent.status_code == 204, sent.text
    return account


def payout_page(payout_id: MerchantPayoutId) -> str:
    return f"http://mor/staff/payout/{payout_public_id(payout_id)}"


async def show_payout(setup: Setup, payout_id: MerchantPayoutId) -> str:
    shown = await setup.wired.control.get(payout_page(payout_id))
    assert shown.status_code == 200, shown.text
    return shown.text


async def press(
    setup: Setup,
    payout_id: MerchantPayoutId,
    action: str,
    data: dict[str, str] | None = None,
) -> str:
    """A form of the payout's page; the page after it."""
    sent = await setup.wired.control.post(
        f"{payout_page(payout_id)}/{action}", data=data or {}, headers=SAME_SITE
    )
    assert sent.status_code == 303, sent.text
    after = str(httpx2.URL(payout_page(payout_id)).join(sent.headers["location"]))
    return (await setup.wired.control.get(after)).text


async def press_approve(setup: Setup, payout_id: MerchantPayoutId) -> str:
    """The button of the page as it is now."""
    found = re.search(
        r'name="destination" value="([0-9]+)"', await show_payout(setup, payout_id)
    )
    assert found is not None, "the page has no button"
    return await press(setup, payout_id, "approve", {"destination": found[1]})


async def approve_payout(setup: Setup, payout_id: MerchantPayoutId) -> str:
    """The button, and what the worker then does."""
    after = await press_approve(setup, payout_id)
    await drain(setup)
    return after


async def history_of(setup: Setup, payout_id: MerchantPayoutId) -> PayoutHistory:
    async with await connect(setup.url) as conn:
        history = await payout_history(conn, payout_id)
    assert history is not None
    return history


async def rail_fault(setup: Setup, fault: str) -> None:
    sent = await setup.wired.control.post(
        "http://mor/_fake/rail/fault", json={"account": "test-rail", "fault": fault}
    )
    assert sent.status_code == 204, sent.text


async def fresh_rates(setup: Setup, as_of: date) -> None:
    """The test market's rates, dated so."""
    market = quote_market()
    rates = tuple(replace(fx, as_of=as_of) for fx in market.fx_rates)
    async with await connect(setup.url) as conn, transaction(conn):
        fresh = replace(market, fx_rates=rates)
        await load_market(conn, fresh, "test", ACTOR, setup.clock[0], setup.rng)
