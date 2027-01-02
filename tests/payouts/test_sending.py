"""A payout approved, sent through the fake rail and ended (docs/design-payouts.md §6 to
§9): under each guard, by push and by poll, with every fault the fake has."""

import random
import uuid
from dataclasses import dataclass, replace
from datetime import timedelta

import pytest
from messaging_kit.outcome import Again
from postgresql_kit.connection import transaction
from postgresql_kit.rows import one_row, one_value

from mor.db.connect import Connection, connect
from mor.ids import MerchantPayoutId
from mor.merchants.records import KybState
from mor.merchants.store import set_kyb_state
from mor.messaging.facts import MerchantPayoutApprovedV1
from mor.messaging.guard import DuplicateGuard
from mor.messaging.routing import ConsumerName
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.payouts.approving import Approved, NotWaiting, approve
from mor.payouts.funding import BalancesCall, ask_balances, complete_fund, prepare_fund
from mor.payouts.records import (
    PayoutMethod,
    PayoutRail,
    PayoutState,
    RunState,
)
from mor.payouts.settings import (
    NewDestination,
    lock_payee,
    set_destination,
    set_payout_currency,
)
from mor.payouts.transfers import TransferState
from mor.rails.accounts import count_use, lock_rail_account
from mor.rails.port import RailStatusMode
from tests.helpers import ENV, KEYS, count_rows
from tests.payments.support import ACTOR, Setup, drain, drain_all_but, words
from tests.payouts.support import (
    IN_VND,
    PRICE,
    SAME_SITE,
    approve_payout,
    deduct,
    history_of,
    make_rail,
    next_month,
    payout_page,
    press,
    press_approve,
    rail_fault,
    release,
    runs,
    send_unasked,
    set_up,
    sgd,
    show_payout,
    top_up,
)
from tests.races import second_waits
from tests.refunds.support import balance_of
from tests.returns.support import Sold, with_sold


KEYED = DuplicateGuard.VENDOR_CONSTRAINT
UNKEYED = DuplicateGuard.NONE
PUSH = RailStatusMode.PUSH
POLL = RailStatusMode.POLL
BOTH_MODES = pytest.mark.parametrize("mode", [PUSH, POLL])
BOTH_GUARDS = pytest.mark.parametrize("guard", [KEYED, UNKEYED])


async def _waiting(
    setup: Setup,
    guard: DuplicateGuard = KEYED,
    mode: RailStatusMode = PUSH,
    most_minor: int | None = None,
) -> MerchantPayoutId:
    """SGD 50.00 that waits for approval."""
    account = await make_rail(setup, guard, mode)
    await top_up(setup, account, Money(1_000_000, Currency.SGD))
    most = None if most_minor is None else Money(most_minor, Currency.SGD)
    await set_up(setup, sgd(1000), rail=PayoutRail(account.id, most))
    run = await next_month(setup)
    assert run.payout_id is not None
    return run.payout_id


async def _states(setup: Setup, payout_id: MerchantPayoutId) -> list[TransferState]:
    history = await history_of(setup, payout_id)
    return [each.state for each in history.instructions]


async def _payout_state(setup: Setup, payout_id: MerchantPayoutId) -> PayoutState:
    return (await history_of(setup, payout_id)).facts.state


async def _release(
    setup: Setup,
    payout_id: MerchantPayoutId,
    outcome: str,
    *,
    number: int = 1,
    push: str = "once",
) -> None:
    """What the merchant's bank says, and what we then do, past a daily look."""
    transfer = (await history_of(setup, payout_id)).instructions[number - 1]
    await release(setup, await _theirs(setup, str(transfer.id)), outcome, push=push)
    await _later(setup)


async def _later(setup: Setup) -> None:
    await drain(setup)
    setup.clock[0] += timedelta(days=1, minutes=1)
    await drain(setup)


async def _theirs(setup: Setup, reference: str) -> str:
    async with await connect(setup.url) as conn:
        return await one_value(
            conn,
            "SELECT id FROM fake_vendor.rail_fake_transfer"
            " WHERE reference = %(reference)s ORDER BY id LIMIT 1",
            {"reference": reference},
            str,
        )


async def _made(setup: Setup) -> int:
    return await count_rows(
        setup.url, "SELECT count(*) FROM fake_vendor.rail_fake_transfer"
    )


async def _in_transit(setup: Setup) -> int:
    return -await balance_of(setup, "merchant_payout_in_transit")


async def _owed(setup: Setup) -> int:
    return -await balance_of(setup, "merchant_payable")


# --- sent and ended ------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class _AtTheRail:
    amount: str
    currency: str
    holder: str
    bank: str
    last_four: str


@BOTH_GUARDS
@BOTH_MODES
def test_an_approved_payout_is_sent_once_and_paid(
    database_url: str, mode: RailStatusMode, guard: DuplicateGuard, rng: random.Random
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        payout_id = await _waiting(setup, guard, mode)
        await drain(setup)
        assert await _made(setup) == 0  # nothing leaves before a person says so
        assert "it is sent once its money is there" in await approve_payout(
            setup, payout_id
        )
        assert await _states(setup, payout_id) == [TransferState.PENDING]
        async with await connect(setup.url) as conn:
            sent = await one_row(
                conn,
                "SELECT amount, currency, holder, bank, last_four"
                " FROM fake_vendor.rail_fake_transfer",
                {},
                _AtTheRail,
            )
        assert sent == _AtTheRail(
            amount="50.00",
            currency="SGD",
            holder="Synthetic Co",
            bank="Test Bank",
            last_four="6789",
        )
        await _release(setup, payout_id, "paid")
        assert await _payout_state(setup, payout_id) == PayoutState.PAID
        # No bank account of ours is named as the one that shows it.
        assert await _in_transit(setup) == PRICE
        shown = await show_payout(setup, payout_id)
        assert "123456789" not in shown
        assert "Approve " not in shown

    with_sold(database_url, None, body, rng)


@BOTH_MODES
def test_a_failed_transfer_gives_the_money_back_and_the_next_month_pays_it(
    database_url: str, mode: RailStatusMode, rng: random.Random
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        payout_id = await _waiting(setup, mode=mode)
        await approve_payout(setup, payout_id)
        await _release(setup, payout_id, "failed")
        assert await _payout_state(setup, payout_id) == PayoutState.FAILED
        assert await _in_transit(setup) == 0
        assert await _owed(setup) == PRICE
        assert "beneficiary_account_closed" in await show_payout(setup, payout_id)
        run = await next_month(setup)
        assert (run.state, run.paid_minor, run.orders) == (
            RunState.PAYOUT_MADE,
            PRICE,
            0,  # they stay with the payout that released them
        )

    with_sold(database_url, None, body, rng)


@BOTH_MODES
def test_money_sent_back_days_after_it_was_paid_is_owed_again(
    database_url: str, mode: RailStatusMode, rng: random.Random
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        payout_id = await _waiting(setup, mode=mode)
        await approve_payout(setup, payout_id)
        await _release(setup, payout_id, "paid")
        for _ in range(5):
            await _later(setup)
        await _release(setup, payout_id, "returned")
        assert await _payout_state(setup, payout_id) == PayoutState.RETURNED
        assert await _in_transit(setup) == 0
        assert await _owed(setup) == PRICE

    with_sold(database_url, None, body, rng)


def test_a_polled_rail_is_asked_for_thirty_days_after_it_paid(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        payout_id = await _waiting(setup, mode=POLL)
        await approve_payout(setup, payout_id)
        await _release(setup, payout_id, "paid")
        polls = "SELECT count(*) FROM outbox WHERE message_type = 'payout_poll_due'"
        for _ in range(32):
            await _later(setup)
        looked = await count_rows(setup.url, polls)
        for _ in range(3):
            await _later(setup)
        assert await count_rows(setup.url, polls) == looked

    with_sold(database_url, None, body, rng)


def test_an_event_twice_forged_or_out_of_order_counts_once(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        payout_id = await _waiting(setup)
        await approve_payout(setup, payout_id)
        await _release(setup, payout_id, "paid", push="bad_signature")
        assert await _states(setup, payout_id) == [TransferState.PENDING]
        # Sent back is heard before paid.
        await _release(setup, payout_id, "returned", push="twice")
        assert await _states(setup, payout_id) == [TransferState.RETURNED]
        again = await setup.wired.control.post(
            "http://mor/_fake/rail/test-rail/events/redeliver"
        )
        assert again.json() == {"redelivered": 2}
        await _later(setup)
        history = await history_of(setup, payout_id)
        assert history.facts.state == PayoutState.RETURNED
        assert len(history.events) == 2
        assert await _owed(setup) == PRICE

    with_sold(database_url, None, body, rng)


def test_an_event_of_no_transfer_of_ours_is_shown_to_staff(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        payout_id = await _waiting(setup)
        theirs = await send_unasked(setup, "not-ours", Money(100, Currency.SGD))
        await release(setup, theirs, "paid")
        await drain(setup)
        listed = (await setup.wired.control.get("http://mor/staff/payouts")).text
        assert "not-ours" in listed
        assert await _payout_state(setup, payout_id) == PayoutState.AWAITING_APPROVAL

    with_sold(database_url, None, body, rng)


# --- answers that are lost -----------------------------------------------------------


@BOTH_GUARDS
@pytest.mark.parametrize("fault", ["timeout_after_work", "fail_500_after_work"])
def test_an_answer_lost_after_the_work_never_pays_twice(
    database_url: str, guard: DuplicateGuard, fault: str, rng: random.Random
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        payout_id = await _waiting(setup, guard)
        await rail_fault(setup, fault)
        await approve_payout(setup, payout_id)
        assert await _made(setup) == 1
        assert await _states(setup, payout_id) == [TransferState.PENDING]
        await _release(setup, payout_id, "paid")
        assert await _payout_state(setup, payout_id) == PayoutState.PAID

    with_sold(database_url, None, body, rng)


def test_a_rail_with_keys_is_sent_a_lost_transfer_again(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        payout_id = await _waiting(setup, KEYED)
        await rail_fault(setup, "fail_500")
        await approve_payout(setup, payout_id)
        history = await history_of(setup, payout_id)
        assert history.instructions[0].state == TransferState.PENDING
        assert history.instructions[0].sends == 2
        assert await _made(setup) == 1

    with_sold(database_url, None, body, rng)


def test_a_transfer_that_never_left_is_sent_again_whatever_the_guard(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        payout_id = await _waiting(setup, UNKEYED)
        await press_approve(setup, payout_id)
        await drain_all_but(setup, ConsumerName.RAIL_TRANSFER_CREATE)
        assert await _states(setup, payout_id) == [TransferState.REQUESTED]
        setup.wired.network.refuse_next = 1
        await drain(setup)
        assert await _states(setup, payout_id) == [TransferState.PENDING]
        assert await _made(setup) == 1

    with_sold(database_url, None, body, rng)


def test_a_rail_without_keys_that_shows_nothing_waits_for_a_person(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        payout_id = await _waiting(setup, UNKEYED)
        await rail_fault(setup, "fail_500")
        await approve_payout(setup, payout_id)
        assert await _states(setup, payout_id) == [TransferState.NEEDS_PERSON]
        assert await _payout_state(setup, payout_id) == PayoutState.INSTRUCTED
        assert await _in_transit(setup) == PRICE  # it may have left
        listed = (await setup.wired.control.get("http://mor/staff/payouts")).text
        assert "nobody knows whether a transfer was sent" in listed

        transfer = str((await history_of(setup, payout_id)).instructions[0].id)
        await press(setup, payout_id, "look-again", {"transfer": transfer})
        await drain(setup)
        assert await _states(setup, payout_id) == [TransferState.NEEDS_PERSON]
        assert await _made(setup) == 0  # looked, not sent

        await press(setup, payout_id, "give-up", {"transfer": transfer})
        assert await _payout_state(setup, payout_id) == PayoutState.FAILED
        assert await _owed(setup) == PRICE
        assert await _in_transit(setup) == 0
        again = await press(setup, payout_id, "give-up", {"transfer": transfer})
        assert "needs nobody any more" in again
        assert await _owed(setup) == PRICE

    with_sold(database_url, None, body, rng)


def test_a_person_may_look_again_at_a_transfer_until_it_ended(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        payout_id = await _waiting(setup)
        await approve_payout(setup, payout_id)
        transfer = str((await history_of(setup, payout_id)).instructions[0].id)
        form = {"transfer": transfer}
        button = "Look again for transfer 1"
        for state in (TransferState.PENDING, TransferState.PAID):
            if state == TransferState.PAID:
                await _release(setup, payout_id, "paid")
            assert button in await show_payout(setup, payout_id)
            await press(setup, payout_id, "look-again", form)
            await drain(setup)
            assert await _states(setup, payout_id) == [state]
            said = (await history_of(setup, payout_id)).steps[-1].detail
            assert said == f"looked again: the rail says it is {state}"
        assert await _made(setup) == 1
        await _release(setup, payout_id, "returned")
        assert button not in await show_payout(setup, payout_id)
        after = await press(setup, payout_id, "look-again", form)
        assert "needs nobody any more" in after

    with_sold(database_url, None, body, rng)


def test_looking_again_finds_what_the_rail_never_told_us(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        payout_id = await _waiting(setup)
        await approve_payout(setup, payout_id)
        transfer = str((await history_of(setup, payout_id)).instructions[0].id)
        for outcome, state in (
            ("paid", PayoutState.PAID),
            ("returned", PayoutState.RETURNED),
        ):
            before = await _payout_state(setup, payout_id)
            await _release(setup, payout_id, outcome, push="bad_signature")
            assert await _payout_state(setup, payout_id) == before
            await press(setup, payout_id, "look-again", {"transfer": transfer})
            await drain(setup)
            assert await _payout_state(setup, payout_id) == state
        assert await _owed(setup) == PRICE

    with_sold(database_url, None, body, rng)


def test_a_paid_transfer_the_rail_no_longer_shows_stays_paid(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        payout_id = await _waiting(setup)
        await approve_payout(setup, payout_id)
        await _release(setup, payout_id, "paid")
        async with await connect(setup.url) as conn, transaction(conn):
            await conn.execute(
                "UPDATE fake_vendor.rail_fake_transfer SET reference = 'gone'"
            )
        transfer = str((await history_of(setup, payout_id)).instructions[0].id)
        await press(setup, payout_id, "look-again", {"transfer": transfer})
        await drain(setup)
        assert await _states(setup, payout_id) == [TransferState.PAID]
        assert "does not show the transfer" in await show_payout(setup, payout_id)
        assert await _owed(setup) == 0

    with_sold(database_url, None, body, rng)


# --- what staff are told ------------------------------------------------------------


async def _listed(setup: Setup) -> str:
    shown = await setup.wired.control.get("http://mor/staff/payouts")
    assert shown.status_code == 200, shown.text
    return words(shown.text)


@pytest.mark.parametrize(
    ("method", "days"), [(PayoutMethod.LOCAL_TRANSFER, 3), (PayoutMethod.SWIFT, 7)]
)
def test_a_payout_not_paid_in_time_is_listed_as_late(
    database_url: str, method: PayoutMethod, days: int, rng: random.Random
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        account = await make_rail(setup)
        await top_up(setup, account, Money(1_000_000, Currency.SGD))
        paid_in = replace(sgd(1000), method=method)
        await set_up(setup, paid_in, rail=PayoutRail(account.id, None))
        payout_id = (await next_month(setup)).payout_id
        assert payout_id is not None
        await press_approve(setup, payout_id)
        decision = (await history_of(setup, payout_id)).decision
        assert decision is not None
        await drain(setup)
        setup.clock[0] = decision.decided_at + timedelta(days=days, seconds=-1)
        assert "Late" not in await _listed(setup)
        setup.clock[0] += timedelta(seconds=1)
        assert f"{days} days ago" in await _listed(setup)
        await _release(setup, payout_id, "paid")
        assert "Late" not in await _listed(setup)

    with_sold(database_url, None, body, rng)


def test_a_payout_without_its_money_is_late_too(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        account = await make_rail(setup)
        await set_up(setup, sgd(1000), rail=PayoutRail(account.id, None))
        payout_id = (await next_month(setup)).payout_id
        assert payout_id is not None
        await approve_payout(setup, payout_id)
        assert await _payout_state(setup, payout_id) == PayoutState.FUNDING
        setup.clock[0] += timedelta(days=4)
        assert "Late" in await _listed(setup)

    with_sold(database_url, None, body, rng)


@pytest.mark.parametrize("outcomes", [("failed",), ("paid", "returned")])
def test_a_transfer_that_did_not_arrive_is_listed_until_its_money_is_paid_again(
    database_url: str, outcomes: tuple[str, ...], rng: random.Random
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        payout_id = await _waiting(setup)
        await approve_payout(setup, payout_id)
        for outcome in outcomes:
            assert "Failed or sent back" not in await _listed(setup)
            await _release(setup, payout_id, outcome)
        assert "Failed or sent back" in await _listed(setup)
        again = await next_month(setup)
        assert again.payout_id is not None
        assert "Failed or sent back" not in await _listed(setup)
        await press(setup, again.payout_id, "refuse")  # so it is not paid after all
        assert "Failed or sent back" in await _listed(setup)

    with_sold(database_url, None, body, rng)


# --- news of one given up -----------------------------------------------------------


def test_news_of_a_transfer_a_person_gave_up_takes_the_money_again(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        payout_id = await _waiting(setup, UNKEYED)
        await rail_fault(setup, "fail_500")
        await approve_payout(setup, payout_id)
        transfer = str((await history_of(setup, payout_id)).instructions[0].id)
        await press(setup, payout_id, "give-up", {"transfer": transfer})
        # The rail had it all along.
        await send_unasked(setup, transfer)
        await _release(setup, payout_id, "paid")
        assert await _payout_state(setup, payout_id) == PayoutState.PAID
        assert await _in_transit(setup) == PRICE
        assert await _owed(setup) == 0

    with_sold(database_url, None, body, rng)


def test_a_transfer_of_another_amount_waits_for_a_person(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        payout_id = await _waiting(setup)
        await approve_payout(setup, payout_id)
        async with await connect(setup.url) as conn, transaction(conn):
            await conn.execute(
                "UPDATE fake_vendor.rail_fake_transfer SET amount = '49.00'"
            )
        await _release(setup, payout_id, "paid")
        assert await _states(setup, payout_id) == [TransferState.NEEDS_PERSON]
        assert await _payout_state(setup, payout_id) == PayoutState.INSTRUCTED

    with_sold(database_url, None, body, rng)


def test_a_refused_account_ends_the_transfer(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        payout_id = await _waiting(setup)
        await rail_fault(setup, "account_refused")
        await approve_payout(setup, payout_id)
        assert await _payout_state(setup, payout_id) == PayoutState.FAILED
        assert await _made(setup) == 0
        assert await _owed(setup) == PRICE
        assert "account_refused" in await show_payout(setup, payout_id)

    with_sold(database_url, None, body, rng)


def test_a_payout_above_the_rails_limit_goes_in_parts_and_only_a_failed_one_returns(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        payout_id = await _waiting(setup, most_minor=2000)
        await approve_payout(setup, payout_id)
        history = await history_of(setup, payout_id)
        amounts = [each.amount_minor for each in history.instructions]
        assert amounts == [2000, 2000, 1000]
        await _release(setup, payout_id, "paid", number=1)
        await _release(setup, payout_id, "failed", number=2)
        assert await _payout_state(setup, payout_id) == PayoutState.INSTRUCTED
        assert await _owed(setup) == 2000
        await _release(setup, payout_id, "paid", number=3)
        assert await _payout_state(setup, payout_id) == PayoutState.FAILED
        assert await _in_transit(setup) == 3000

    with_sold(database_url, None, body, rng)


# --- the decision --------------------------------------------------------------------


def test_a_balance_that_shrank_withdraws_it_and_runs_the_month_again(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        payout_id = await _waiting(setup)
        await deduct(setup, sold.order_id, 700)
        assert "It no longer fits" in await show_payout(setup, payout_id)
        assert "withdrawn: the balance no longer" in await approve_payout(
            setup, payout_id
        )
        assert await _payout_state(setup, payout_id) == PayoutState.WITHDRAWN
        assert await _made(setup) == 0
        again, first = await runs(setup)
        assert (first.payout_id, first.number) == (payout_id, 1)
        assert (again.month, again.number) == (first.month, 2)
        assert again.paid_minor == PRICE - 700
        assert again.payout_id is not None
        await approve_payout(setup, again.payout_id)
        assert await _in_transit(setup) == PRICE - 700
        # Only the month's first run schedules the next.
        due = "SELECT count(*) FROM outbox WHERE message_type = 'merchant_payout_due'"
        assert await count_rows(setup.url, due) == 2

    with_sold(database_url, None, body, rng)


def test_a_refused_payout_waits_for_the_next_month(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        payout_id = await _waiting(setup)
        assert "a person refused it" in await press(setup, payout_id, "refuse")
        await drain(setup)
        assert len(await runs(setup)) == 1
        assert await _owed(setup) == PRICE
        assert "decided before" in await press(
            setup, payout_id, "approve", {"destination": "1"}
        )
        assert "decided before" in await press(setup, payout_id, "refuse")
        assert await _made(setup) == 0
        assert (await next_month(setup)).paid_minor == PRICE

    with_sold(database_url, None, body, rng)


async def _move_account(setup: Setup, currency: Currency) -> None:
    new = NewDestination(
        currency=currency,
        holder="Synthetic Co",
        bank="Other Bank",
        account_number="9876543210",
    )
    async with await connect(setup.url) as conn, transaction(conn):
        payee = await lock_payee(conn, setup.shop.merchant_id)
        assert payee is not None
        refused = await set_destination(
            conn, payee, 2, new, KEYS, ACTOR, setup.clock[0], setup.rng
        )
        assert refused is None


def test_an_account_changed_since_is_shown_before_money_goes_there(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        payout_id = await _waiting(setup)
        assert "The account changed" not in await show_payout(setup, payout_id)
        await _move_account(setup, Currency.SGD)
        # From a page that still showed the old one.
        stale = await press(setup, payout_id, "approve", {"destination": "1"})
        assert "the account changed since" in stale
        assert "The account changed after this payout was made up" in stale
        assert await _payout_state(setup, payout_id) == PayoutState.AWAITING_APPROVAL
        await approve_payout(setup, payout_id)
        # One approved goes where it was approved for, whatever changes later.
        async with await connect(setup.url) as conn:
            last_four = await one_value(
                conn, "SELECT last_four FROM fake_vendor.rail_fake_transfer", {}, str
            )
        assert last_four == "3210"

    with_sold(database_url, None, body, rng)


def test_a_merchant_now_paid_in_another_currency_gets_a_new_payout(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        payout_id = await _waiting(setup)
        async with await connect(setup.url) as conn, transaction(conn):
            await set_payout_currency(conn, IN_VND, None, ACTOR, setup.clock[0])
        await _move_account(setup, Currency.VND)
        assert "now paid in another currency" in await approve_payout(setup, payout_id)
        assert (await runs(setup))[0].number == 2
        assert await _owed(setup) == PRICE
        assert await _made(setup) == 0

    with_sold(database_url, None, body, rng)


def test_nothing_is_approved_for_a_suspended_merchant_or_without_a_rail(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        payout_id = await _waiting(setup)
        merchant_id = setup.shop.merchant_id
        now = setup.clock[0]
        async with await connect(setup.url) as conn, transaction(conn):
            await set_kyb_state(
                conn, merchant_id, KybState.SUSPENDED, ACTOR, now, setup.rng
            )
        why = "the merchant is not approved"
        assert why in await show_payout(setup, payout_id)
        assert why in await press(setup, payout_id, "approve", {"destination": "1"})
        async with await connect(setup.url) as conn, transaction(conn):
            await set_kyb_state(
                conn, merchant_id, KybState.APPROVED, ACTOR, now, setup.rng
            )
            await set_payout_currency(conn, sgd(1000), None, ACTOR, now)
        why = "no rail of ours sends this currency"
        assert why in await show_payout(setup, payout_id)
        assert why in await press(setup, payout_id, "approve", {"destination": "1"})
        assert await _payout_state(setup, payout_id) == PayoutState.AWAITING_APPROVAL

    with_sold(database_url, None, body, rng)


def test_two_approvals_at_once_send_it_once(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        payout_id = await _waiting(setup)
        results: list[object] = []

        async def approving(conn: Connection) -> None:
            payee = await lock_payee(conn, setup.shop.merchant_id)
            assert payee is not None
            results.append(
                await approve(
                    conn, payee, payout_id, 1, ACTOR, setup.clock[0], setup.rng
                )
            )

        await second_waits(setup.url, approving, approving)
        assert results[1] == NotWaiting()
        await drain(setup)
        assert await _made(setup) == 1

    with_sold(database_url, None, body, rng)


def test_a_forged_or_foreign_form_changes_nothing(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        payout_id = await _waiting(setup)
        page = payout_page(payout_id)
        control = setup.wired.control
        elsewhere = {"origin": "http://evil"}
        for action in ("approve", "refuse", "look-again", "give-up"):
            refused = await control.post(f"{page}/{action}", headers=elsewhere)
            assert refused.status_code == 403
        transfer = {"transfer": "00000000-0000-0000-0000-000000000000"}
        for action in ("look-again", "give-up"):
            unknown = await control.post(
                f"{page}/{action}", data=transfer, headers=SAME_SITE
            )
            assert unknown.status_code == 404
        bad = await control.post(
            f"{page}/approve", data={"destination": "x"}, headers=SAME_SITE
        )
        assert bad.status_code == 400
        assert await _payout_state(setup, payout_id) == PayoutState.AWAITING_APPROVAL

    with_sold(database_url, None, body, rng)


def test_the_sandbox_page_ends_a_transfer(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        payout_id = await _waiting(setup)
        await approve_payout(setup, payout_id)
        transfer = (await history_of(setup, payout_id)).instructions[0]
        async with await connect(setup.url) as conn:
            account = str(
                await one_value(conn, "SELECT id FROM rail_account", {}, uuid.UUID)
            )
        sandbox = "http://mor/_fake/"
        for button, outcome, state in (
            ("fail", "paid", PayoutState.PAID),
            ("send back", "returned", PayoutState.RETURNED),
        ):
            assert (
                f"{button} {transfer.provider_transfer_id}"
                in (await setup.wired.control.get(sandbox)).text
            )
            sent = await setup.wired.control.post(
                f"{sandbox}sandbox/transfer",
                data={
                    "account_id": account,
                    "provider_transfer_id": str(transfer.provider_transfer_id),
                    "outcome": outcome,
                },
                headers=SAME_SITE,
            )
            assert sent.status_code == 303, sent.text
            await drain(setup)
            assert await _payout_state(setup, payout_id) == state

    with_sold(database_url, None, body, rng)


def test_gathering_its_money_waits_for_the_approval(
    database_url: str, rng: random.Random
) -> None:
    """Pinned: the payout's state is read under its lock."""

    async def body(setup: Setup, _sold: Sold) -> None:
        payout_id = await _waiting(setup)
        fact = MerchantPayoutApprovedV1(payout_id=payout_id)
        prepared: list[object] = []

        async def approves(conn: Connection) -> None:
            payee = await lock_payee(conn, setup.shop.merchant_id)
            assert payee is not None
            done = await approve(
                conn, payee, payout_id, 1, ACTOR, setup.clock[0], setup.rng
            )
            assert done == Approved()

        async def prepares(conn: Connection) -> None:
            prepared.append(await prepare_fund(conn, fact, setup.clock[0], setup.rng))

        await second_waits(setup.url, approves, prepares)
        assert isinstance(prepared[0], BalancesCall)

    with_sold(database_url, None, body, rng)


def test_money_promised_from_the_same_account_meanwhile_is_counted_again(
    database_url: str, rng: random.Random
) -> None:
    """Pinned: another payout used the account after its balance was asked for."""

    async def body(setup: Setup, _sold: Sold) -> None:
        payout_id = await _waiting(setup)
        fact = MerchantPayoutApprovedV1(payout_id=payout_id)
        async with await connect(setup.url) as conn, transaction(conn):
            payee = await lock_payee(conn, setup.shop.merchant_id)
            assert payee is not None
            await approve(conn, payee, payout_id, 1, ACTOR, setup.clock[0], setup.rng)
            call = await prepare_fund(conn, fact, setup.clock[0], setup.rng)
        assert isinstance(call, BalancesCall)
        balances = await ask_balances(setup.wired.http, ENV, call)
        account_id = call.account.id
        ended: list[object] = []

        async def another_uses_it(conn: Connection) -> None:
            await count_use(conn, await lock_rail_account(conn, account_id))

        async def funds(conn: Connection) -> None:
            ended.append(
                await complete_fund(
                    conn, fact, call, balances, setup.clock[0], setup.rng
                )
            )

        await second_waits(setup.url, another_uses_it, funds)
        assert ended == [Again()]

    with_sold(database_url, None, body, rng)
