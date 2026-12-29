"""An approved payout whose money is in other currencies (docs/design-payouts.md §7):
what is bought, under each guard and with every fault the fake has, and who bears what
it cost."""

from dataclasses import dataclass
from datetime import timedelta
from fractions import Fraction

import pytest
from messaging_kit.outcome import Again, Applied, Done
from postgresql_kit.connection import transaction
from postgresql_kit.rows import fetch_all, one_value

from mor.db.connect import connect
from mor.ids import JournalKey, MerchantPayoutId
from mor.ledger.account import DisputeBorne, FxFeeCollected, MerchantPayable
from mor.ledger.entry import build_entry, credit, debit
from mor.ledger.store import record_entry
from mor.messaging.facts import MerchantPayoutApprovedV1
from mor.messaging.guard import DuplicateGuard
from mor.messaging.routing import ConsumerName
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.payouts.buying import worth_at_reference
from mor.payouts.conversions import conversion_fees_left
from mor.payouts.funding import (
    BalancesCall,
    ask_balances,
    complete_fund,
    prepare_fund,
)
from mor.payouts.records import (
    ConversionState,
    FundingWait,
    PayoutCurrency,
    PayoutMethod,
    PayoutRail,
    PayoutState,
)
from mor.payouts.review import ConversionSeen
from mor.payouts.transfers import TransferState
from mor.public_ids import payout_public_id
from mor.rails.port import RailAccount, RailStatusMode
from tests.helpers import ENV, count_rows
from tests.payments.support import (
    ACTOR,
    Setup,
    drain,
    drain_all_but,
    try_then_refuse,
)
from tests.payouts.support import (
    SAME_SITE,
    approve_payout,
    fresh_rates,
    history_of,
    make_rail,
    next_first,
    next_month,
    press,
    press_approve,
    rail_fault,
    set_up,
    show_payout,
    top_up,
)
from tests.quote.fixtures import CONVERTED, quote_market
from tests.refunds.support import balance_of
from tests.returns.support import Sold, with_sold


KEYED = DuplicateGuard.VENDOR_CONSTRAINT
UNKEYED = DuplicateGuard.NONE
BOTH_GUARDS = pytest.mark.parametrize("guard", [KEYED, UNKEYED])
IN_VND = PayoutCurrency(
    PayoutMethod.LOCAL_TRANSFER,
    Money(500_000, Currency.VND),
    Money(10_000, Currency.VND),
)
VND_PER_USD = Fraction(25600)
PLENTY = Money(100_000, Currency.USD)  # USD 1,000 for some VND 1,000,000


@dataclass(frozen=True)
class _Start:
    account: RailAccount
    payout_id: MerchantPayoutId


async def _waiting(
    setup: Setup,
    guard: DuplicateGuard = KEYED,
    *,
    settles_later: bool = False,
    held: tuple[Money, ...] = (PLENTY,),
) -> _Start:
    """An order in SGD, paid out in VND, waits for approval."""
    account = await make_rail(
        setup, guard, RailStatusMode.PUSH, settles_later=settles_later
    )
    for amount in held:
        await top_up(setup, account, amount)
    await set_up(setup, IN_VND, rail=PayoutRail(account.id, None))
    await fresh_rates(setup, next_first(setup.clock[0]).date())
    run = await next_month(setup)
    assert run.payout_id is not None, run
    return _Start(account, run.payout_id)


async def _conversions(
    setup: Setup, payout_id: MerchantPayoutId
) -> list[ConversionSeen]:
    return (await history_of(setup, payout_id)).conversions


async def _held(setup: Setup) -> dict[str, int]:
    async with await connect(setup.url) as conn:
        rows = await fetch_all(
            conn,
            "SELECT amount_minor, currency FROM fake_vendor.rail_fake_balance"
            " ORDER BY account, currency",
            {},
            Money,
        )
    held: dict[str, int] = {}
    for row in rows:
        held[row.currency] = row.amount_minor
    return held


async def _made(setup: Setup) -> int:
    return await count_rows(
        setup.url, "SELECT count(*) FROM fake_vendor.rail_fake_conversion"
    )


async def _their_transfer(setup: Setup) -> str:
    async with await connect(setup.url) as conn:
        return await one_value(
            conn, "SELECT id FROM fake_vendor.rail_fake_transfer", {}, str
        )


async def _sent(setup: Setup, payout_id: MerchantPayoutId) -> bool:
    history = await history_of(setup, payout_id)
    if history.facts.state != PayoutState.INSTRUCTED:
        assert history.instructions == []
        return False
    assert [each.state for each in history.instructions] == [TransferState.PENDING]
    return True


async def _next_day(setup: Setup) -> None:
    setup.clock[0] += timedelta(days=1, minutes=1)
    await drain(setup)


# --- what is bought ------------------------------------------------------------------


@BOTH_GUARDS
def test_what_is_missing_is_bought_exactly_and_the_cost_is_ours(
    database_url: str, guard: DuplicateGuard
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        there = Money(200_000, Currency.VND)
        payout_id = (await _waiting(setup, guard, held=(PLENTY, there))).payout_id
        position = await balance_of(setup, "fx_position", Currency.VND)
        await approve_payout(setup, payout_id)
        assert await _sent(setup, payout_id)
        amount = (await history_of(setup, payout_id)).facts.amount_minor
        (made,) = await _conversions(setup, payout_id)
        missing = amount - there.amount_minor
        assert (made.state, made.bought_minor) == (ConversionState.SETTLED, missing)
        assert made.sold_minor is not None
        # All of it, and nothing more, is there when the transfer leaves.
        assert await _held(setup) == {
            "USD": PLENTY.amount_minor - made.sold_minor,
            "VND": 0,
        }
        worth = worth_at_reference(
            Money(missing, Currency.VND), Currency.USD, VND_PER_USD
        ).amount_minor
        assert made.sold_minor > worth
        usd, vnd = Currency.USD, Currency.VND
        cost = await balance_of(setup, "fx_variance", usd)
        assert cost == made.sold_minor - worth
        assert await balance_of(setup, "fx_position", usd) == worth
        assert await balance_of(setup, "fx_position", vnd) == position - missing
        assert await balance_of(setup, "funds_in_transit", usd) == -made.sold_minor
        assert await balance_of(setup, "funds_in_transit", vnd) == missing
        shown = await show_payout(setup, payout_id)
        assert "What happened to the conversions" in shown

    with_sold(database_url, None, body)


def test_several_currencies_are_sold_the_one_worth_most_first(
    database_url: str,
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        held = (
            Money(1000, Currency.USD),
            Money(2500, Currency.SGD),
            Money(5000, Currency.EUR),
        )
        start = await _waiting(setup, held=held[:2])
        account = start.account
        payout_id = start.payout_id
        await approve_payout(setup, payout_id)
        # Together too little: not one of them is sold.
        history = await history_of(setup, payout_id)
        assert history.facts.waits_for == FundingWait.MONEY
        assert history.conversions == []
        listed = (await setup.wired.control.get("http://mor/staff/payouts")).text
        assert "all that its rail account holds is too little" in listed

        await top_up(setup, account, Money(1500, Currency.EUR))
        after = await press(setup, payout_id, "look-for-money")
        assert "the rail is asked" in after
        await drain(setup)
        assert await _sent(setup, payout_id)
        sold = [each.sell_currency for each in await _conversions(setup, payout_id)]
        assert sold == [Currency.SGD, Currency.EUR, Currency.USD]
        left = await _held(setup)
        assert (left["SGD"], left["EUR"]) == (0, 0)
        assert left["USD"] > 0

    with_sold(database_url, None, body)


def test_too_little_money_waits_and_is_looked_for_every_day(
    database_url: str,
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        start = await _waiting(setup, held=())
        account = start.account
        payout_id = start.payout_id
        await approve_payout(setup, payout_id)
        assert not await _sent(setup, payout_id)
        assert "Look now" in await show_payout(setup, payout_id)
        await top_up(setup, account, PLENTY)
        await drain(setup)
        assert await _made(setup) == 0
        await _next_day(setup)
        assert await _sent(setup, payout_id)
        assert "Look now" not in await show_payout(setup, payout_id)
        again = await press(setup, payout_id, "look-for-money")
        assert "needs nobody any more" in again

    with_sold(database_url, None, body)


def test_rates_too_old_to_convert_at_wait_for_new_ones(database_url: str) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        payout_id = (await _waiting(setup)).payout_id
        setup.clock[0] += timedelta(days=10)
        await approve_payout(setup, payout_id)
        history = await history_of(setup, payout_id)
        assert history.facts.waits_for == FundingWait.RATE
        assert await _made(setup) == 0
        await fresh_rates(setup, next_first(setup.clock[0]).date())
        setup.clock[0] = next_first(setup.clock[0])
        await drain(setup)
        assert await _sent(setup, payout_id)

    with_sold(database_url, None, body)


def test_the_money_of_a_failed_transfer_is_not_bought_again(
    database_url: str,
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        start = await _waiting(setup)
        account = start.account
        payout_id = start.payout_id
        await approve_payout(setup, payout_id)
        transfer = await _their_transfer(setup)
        released = await setup.wired.control.post(
            f"{account.base_url}/transfers/{transfer}/release",
            json={"outcome": "failed"},
        )
        assert released.status_code == 200, released.text
        await drain(setup)
        failed = await history_of(setup, payout_id)
        assert failed.facts.state == PayoutState.FAILED
        await fresh_rates(setup, next_first(setup.clock[0]).date())
        run = await next_month(setup)
        assert run.payout_id is not None, run
        await approve_payout(setup, run.payout_id)
        assert await _sent(setup, run.payout_id)
        assert await _made(setup) == 1

    with_sold(database_url, None, body)


# --- two payouts at one account -------------------------------------------------------


async def _second(setup: Setup, sold: Sold) -> MerchantPayoutId:
    """The next month's, while the first waits for approval."""
    amount = Money(5000, Currency.SGD)
    now = setup.clock[0]
    async with await connect(setup.url) as conn, transaction(conn):
        entry = build_entry(
            JournalKey("test:owed"),
            "test",
            now,
            ACTOR,
            [
                debit(DisputeBorne(), amount),
                credit(MerchantPayable(setup.shop.merchant_id), amount),
            ],
            now,
            setup.rng,
            order_id=sold.order_id,
        )
        await record_entry(conn, entry)
    await fresh_rates(setup, next_first(setup.clock[0]).date())
    run = await next_month(setup)
    assert run.payout_id is not None, run
    return run.payout_id


async def _look(setup: Setup, payout_id: MerchantPayoutId) -> BalancesCall:
    fact = MerchantPayoutApprovedV1(payout_id=payout_id)
    async with await connect(setup.url) as conn, transaction(conn):
        call = await prepare_fund(conn, fact, setup.clock[0], setup.rng)
    assert isinstance(call, BalancesCall)
    return call


@pytest.mark.parametrize("settles_later", [False, True])
def test_two_payouts_never_count_the_same_money(
    database_url: str, *, settles_later: bool
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        for_one = Money(5000, Currency.USD)  # each takes some USD 39
        start = await _waiting(setup, held=(for_one,), settles_later=settles_later)
        account = start.account
        first = start.payout_id
        second = await _second(setup, sold)
        for payout_id in (first, second):
            await press_approve(setup, payout_id)

        # Both look before either writes: both see all of it.
        calls = [await _look(setup, first), await _look(setup, second)]
        outcomes: list[object] = []
        for payout_id, call in zip((first, second), calls, strict=True):
            held = await ask_balances(setup.wired.http, ENV, call)
            fact = MerchantPayoutApprovedV1(payout_id=payout_id)
            async with await connect(setup.url) as conn, transaction(conn):
                outcomes.append(
                    await complete_fund(
                        conn, fact, call, held, setup.clock[0], setup.rng
                    )
                )
        assert outcomes == [Done(Applied()), Again()]

        await drain(setup)
        if settles_later:
            await setup.wired.control.post(
                f"{account.base_url}/conversions/settle", json={}
            )
        await _next_day(setup)
        assert await _sent(setup, first)
        assert not await _sent(setup, second)
        history = await history_of(setup, second)
        assert history.facts.waits_for == FundingWait.MONEY
        assert await _made(setup) == 1

    with_sold(database_url, None, body)


def test_beside_a_conversion_in_doubt_another_payout_waits_its_turn(
    database_url: str,
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        first = (await _waiting(setup, UNKEYED)).payout_id
        second = await _second(setup, sold)
        await rail_fault(setup, "fail_500")
        await approve_payout(setup, first)
        await approve_payout(setup, second)
        history = await history_of(setup, second)
        assert history.facts.waits_for == FundingWait.TURN
        assert await _made(setup) == 0
        (stuck,) = await _conversions(setup, first)
        named = {"conversion": str(stuck.id)}
        await press(setup, first, "give-up-conversion", named)
        await drain(setup)
        assert await _sent(setup, first)
        await _next_day(setup)
        assert await _sent(setup, second)
        assert await _made(setup) == 2

    with_sold(database_url, None, body)


# --- one that settles later ----------------------------------------------------------


@BOTH_GUARDS
def test_transfers_wait_until_what_was_bought_is_there(
    database_url: str, guard: DuplicateGuard
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        start = await _waiting(setup, guard, settles_later=True)
        account = start.account
        payout_id = start.payout_id
        await approve_payout(setup, payout_id)
        await _next_day(setup)
        assert not await _sent(setup, payout_id)
        (made,) = await _conversions(setup, payout_id)
        assert made.state == ConversionState.BOOKED
        settled = await setup.wired.control.post(
            f"{account.base_url}/conversions/settle", json={}
        )
        assert settled.status_code == 204
        await _next_day(setup)
        assert await _sent(setup, payout_id)
        assert await _made(setup) == 1

    with_sold(database_url, None, body)


# --- answers that are lost -----------------------------------------------------------


@BOTH_GUARDS
@pytest.mark.parametrize("fault", ["timeout_after_work", "fail_500_after_work"])
def test_an_answer_lost_after_the_work_never_buys_twice(
    database_url: str, guard: DuplicateGuard, fault: str
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        payout_id = (await _waiting(setup, guard)).payout_id
        await rail_fault(setup, fault)
        await approve_payout(setup, payout_id)
        assert await _made(setup) == 1
        assert await _sent(setup, payout_id)
        (made,) = await _conversions(setup, payout_id)
        assert made.state == ConversionState.SETTLED
        assert made.sends == (2 if guard == KEYED else 1)

    with_sold(database_url, None, body)


def test_a_rail_with_keys_is_asked_again_for_a_lost_conversion(
    database_url: str,
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        payout_id = (await _waiting(setup, KEYED)).payout_id
        await rail_fault(setup, "fail_500")
        await approve_payout(setup, payout_id)
        assert await _sent(setup, payout_id)
        assert await _made(setup) == 1

    with_sold(database_url, None, body)


def test_a_conversion_that_may_be_made_stays_sent_after_a_resend_that_never_left(
    database_url: str,
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        payout_id = (await _waiting(setup, KEYED)).payout_id
        await press_approve(setup, payout_id)
        await drain_all_but(setup, ConsumerName.RAIL_CONVERT)
        await rail_fault(setup, "timeout_after_work")
        await try_then_refuse(setup, ConsumerName.RAIL_CONVERT)
        sent = (
            "SELECT count(*) FROM payout_conversion"
            " WHERE request_state = 'sent' AND sends = 2"
        )
        assert await count_rows(setup.url, sent) == 1
        await drain(setup)
        assert await _sent(setup, payout_id)
        assert await _made(setup) == 1

    with_sold(database_url, None, body)


def test_a_rail_without_keys_that_shows_no_conversion_waits_for_a_person(
    database_url: str,
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        payout_id = (await _waiting(setup, UNKEYED)).payout_id
        await rail_fault(setup, "fail_500")
        await approve_payout(setup, payout_id)
        (stuck,) = await _conversions(setup, payout_id)
        assert stuck.state == ConversionState.NEEDS_PERSON
        assert await _made(setup) == 0
        listed = (await setup.wired.control.get("http://mor/staff/payouts")).text
        assert "nobody knows whether a conversion was made" in listed

        named = {"conversion": str(stuck.id)}
        await press(setup, payout_id, "look-for-conversion", named)
        await drain(setup)
        assert await _made(setup) == 0  # looked, not converted
        assert not await _sent(setup, payout_id)

        await press(setup, payout_id, "give-up-conversion", named)
        await drain(setup)
        states = [each.state for each in await _conversions(setup, payout_id)]
        assert states == [ConversionState.GIVEN_UP, ConversionState.SETTLED]
        assert await _sent(setup, payout_id)
        assert await _made(setup) == 1
        for action in ("look-for-conversion", "give-up-conversion"):
            again = await press(setup, payout_id, action, named)
            assert "needs nobody any more" in again

    with_sold(database_url, None, body)


def test_a_conversion_of_another_payout_is_not_found_here(database_url: str) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        payout_id = (await _waiting(setup)).payout_id
        await approve_payout(setup, payout_id)
        sent = await setup.wired.control.post(
            f"http://mor/staff/payout/{payout_public_id(payout_id)}/give-up-conversion",
            data={"conversion": str(payout_id)},
            headers=SAME_SITE,
        )
        assert sent.status_code == 404

    with_sold(database_url, None, body)


# --- who bears it --------------------------------------------------------------------


def test_the_conversion_fee_is_cleared_once_and_a_refund_later_is_ours(
    database_url: str,
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        collected = -await balance_of(setup, "fx_fee_collected")
        assert collected > 0
        payout_id = (await _waiting(setup)).payout_id
        before = await balance_of(setup, "fx_variance")
        await approve_payout(setup, payout_id)
        assert await _sent(setup, payout_id)
        assert await balance_of(setup, "fx_fee_collected") == 0
        assert await balance_of(setup, "fx_variance") == before - collected

        # A refund gives half of the fee back after the payout.
        half = Money(collected // 2, Currency.SGD)
        now = setup.clock[0]
        async with await connect(setup.url) as conn, transaction(conn):
            lines = [debit(FxFeeCollected(), half), credit(DisputeBorne(), half)]
            entry = build_entry(
                JournalKey("test:refund"),
                "test",
                now,
                ACTOR,
                lines,
                now,
                setup.rng,
                order_id=sold.order_id,
            )
            await record_entry(conn, entry)
        async with await connect(setup.url) as conn:
            left = await conversion_fees_left(conn, setup.shop.merchant_id)
        assert left == [Money(-half.amount_minor, Currency.SGD)]

    with_sold(
        database_url,
        None,
        body,
        price=Money(500_000, Currency.VND),
        market=quote_market({"fees": CONVERTED}),
    )


# --- by hand -------------------------------------------------------------------------


def test_the_sandbox_puts_money_at_a_rail_and_settles_what_it_bought(
    database_url: str,
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        start = await _waiting(setup, settles_later=True, held=())
        named = {"account_id": str(start.account.id)}
        control = setup.wired.control
        page = (await control.get("http://mor/_fake/")).text
        assert "put it in test-rail" in page
        put = await control.post(
            "http://mor/_fake/sandbox/top-up",
            data=named | {"amount": "1000.00", "currency": "USD"},
            headers=SAME_SITE,
        )
        assert put.status_code == 303, put.text
        assert await _held(setup) == {"USD": 100_000}
        await approve_payout(setup, start.payout_id)
        assert not await _sent(setup, start.payout_id)
        settled = await control.post(
            "http://mor/_fake/sandbox/settle", data=named, headers=SAME_SITE
        )
        assert settled.status_code == 303, settled.text
        await _next_day(setup)
        assert await _sent(setup, start.payout_id)

        for action, form in (
            ("top-up", {"amount": "1", "currency": "USD"}),
            ("settle", {}),
        ):
            url = f"http://mor/_fake/sandbox/{action}"
            forged = await control.post(url, data=named | form)
            assert forged.status_code == 403
            nowhere = {"account_id": str(start.payout_id)}
            missed = await control.post(url, data=nowhere | form, headers=SAME_SITE)
            assert "no+fake+rail" in missed.headers["location"].replace("%20", "+")

    with_sold(database_url, None, body)
