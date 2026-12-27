"""A payout approved, sent through the fake rail and ended (docs/design-payouts.md §6 to
§8): under each guard, by push and by poll, with every fault the fake has."""

import re
import uuid
from dataclasses import dataclass
from datetime import timedelta

import httpx2
import pytest
from postgresql_kit.connection import transaction
from postgresql_kit.rows import one_row, one_value

from mor.db.connect import Connection, connect
from mor.ids import MerchantPayoutId
from mor.merchants.records import KybState
from mor.merchants.store import set_kyb_state
from mor.messaging.guard import DuplicateGuard
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.payouts.approving import NotWaiting, approve
from mor.payouts.records import (
    PayoutCurrency,
    PayoutMethod,
    PayoutRail,
    PayoutState,
    RunState,
)
from mor.payouts.review import PayoutHistory, payout_history
from mor.payouts.settings import (
    NewDestination,
    lock_payee,
    set_destination,
    set_payout_currency,
)
from mor.payouts.transfers import TransferState
from mor.provider_accounts import ProviderAccountKind
from mor.public_ids import payout_public_id
from mor.rails.accounts import create_rail_account
from mor.rails.port import RailAccount, RailProvider, RailStatusMode
from tests.helpers import KEYS, VENDOR_TIMEOUT, count_rows
from tests.payments.support import ACTOR, Setup, drain
from tests.payouts.support import (
    PRICE,
    SAME_SITE,
    deduct,
    next_month,
    runs,
    set_up,
    sgd,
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


async def _rail(
    setup: Setup,
    guard: DuplicateGuard = KEYED,
    mode: RailStatusMode = PUSH,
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
            "rail-secret",
            setup.clock[0],
            setup.rng,
        )
    webhook_url = f"http://mor/webhooks/rail/{account.id}" if mode == PUSH else None
    sent = await setup.wired.control.post(
        f"{account.base_url}/setup",
        json={
            "keyed": guard == KEYED,
            "webhook_url": webhook_url,
            "webhook_secret": account.webhook_secret,
        },
    )
    assert sent.status_code == 204, sent.text
    return account


async def _waiting(
    setup: Setup,
    guard: DuplicateGuard = KEYED,
    mode: RailStatusMode = PUSH,
    most_minor: int | None = None,
) -> MerchantPayoutId:
    """SGD 50.00 that waits for approval."""
    account = await _rail(setup, guard, mode)
    most = None if most_minor is None else Money(most_minor, Currency.SGD)
    await set_up(setup, sgd(1000), rail=PayoutRail(account.id, most))
    run = await next_month(setup)
    assert run.payout_id is not None
    return run.payout_id


def _page(payout_id: MerchantPayoutId) -> str:
    return f"http://mor/staff/payout/{payout_public_id(payout_id)}"


async def _show(setup: Setup, payout_id: MerchantPayoutId) -> str:
    shown = await setup.wired.control.get(_page(payout_id))
    assert shown.status_code == 200, shown.text
    return shown.text


async def _press(
    setup: Setup,
    payout_id: MerchantPayoutId,
    action: str,
    data: dict[str, str] | None = None,
) -> str:
    """A form of the payout's page; the page after it."""
    sent = await setup.wired.control.post(
        f"{_page(payout_id)}/{action}", data=data or {}, headers=SAME_SITE
    )
    assert sent.status_code == 303, sent.text
    after = str(httpx2.URL(_page(payout_id)).join(sent.headers["location"]))
    return (await setup.wired.control.get(after)).text


async def _approve(setup: Setup, payout_id: MerchantPayoutId) -> str:
    """The button of the page as it is now, and what the worker then does."""
    found = re.search(
        r'name="destination" value="([0-9]+)"', await _show(setup, payout_id)
    )
    assert found is not None, "the page has no button"
    after = await _press(setup, payout_id, "approve", {"destination": found[1]})
    await drain(setup)
    return after


async def _history(setup: Setup, payout_id: MerchantPayoutId) -> PayoutHistory:
    async with await connect(setup.url) as conn:
        history = await payout_history(conn, payout_id)
    assert history is not None
    return history


async def _states(setup: Setup, payout_id: MerchantPayoutId) -> list[TransferState]:
    history = await _history(setup, payout_id)
    return [each.state for each in history.instructions]


async def _payout_state(setup: Setup, payout_id: MerchantPayoutId) -> PayoutState:
    return (await _history(setup, payout_id)).facts.state


async def _release(
    setup: Setup,
    payout_id: MerchantPayoutId,
    outcome: str,
    *,
    number: int = 1,
    push: str = "once",
) -> None:
    """What the merchant's bank says, and what we then do, past a daily look."""
    transfer = (await _history(setup, payout_id)).instructions[number - 1]
    theirs = await _theirs(setup, str(transfer.id))
    sent = await setup.wired.control.post(
        f"http://mor/_fake/rail/test-rail/transfers/{theirs}/release",
        json={"outcome": outcome, "push": push},
    )
    assert sent.status_code == 200, sent.text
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


async def _fault(setup: Setup, fault: str) -> None:
    sent = await setup.wired.control.post(
        "http://mor/_fake/rail/fault", json={"account": "test-rail", "fault": fault}
    )
    assert sent.status_code == 204, sent.text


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
    database_url: str, mode: RailStatusMode, guard: DuplicateGuard
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        payout_id = await _waiting(setup, guard, mode)
        await drain(setup)
        assert await _made(setup) == 0  # nothing leaves before a person says so
        assert "it is on its way" in await _approve(setup, payout_id)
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
        # Until the bank shows it leaving (step 5).
        assert await _in_transit(setup) == PRICE
        shown = await _show(setup, payout_id)
        assert "123456789" not in shown
        assert "Approve " not in shown

    with_sold(database_url, None, body)


@BOTH_MODES
def test_a_failed_transfer_gives_the_money_back_and_the_next_month_pays_it(
    database_url: str, mode: RailStatusMode
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        payout_id = await _waiting(setup, mode=mode)
        await _approve(setup, payout_id)
        await _release(setup, payout_id, "failed")
        assert await _payout_state(setup, payout_id) == PayoutState.FAILED
        assert await _in_transit(setup) == 0
        assert await _owed(setup) == PRICE
        assert "beneficiary_account_closed" in await _show(setup, payout_id)
        run = await next_month(setup)
        assert (run.state, run.paid_minor, run.orders) == (
            RunState.PAYOUT_MADE,
            PRICE,
            0,  # they stay with the payout that released them
        )

    with_sold(database_url, None, body)


@BOTH_MODES
def test_money_sent_back_days_after_it_was_paid_is_owed_again(
    database_url: str, mode: RailStatusMode
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        payout_id = await _waiting(setup, mode=mode)
        await _approve(setup, payout_id)
        await _release(setup, payout_id, "paid")
        for _ in range(5):
            await _later(setup)
        await _release(setup, payout_id, "returned")
        assert await _payout_state(setup, payout_id) == PayoutState.RETURNED
        assert await _in_transit(setup) == 0
        assert await _owed(setup) == PRICE

    with_sold(database_url, None, body)


def test_a_polled_rail_is_asked_for_thirty_days_after_it_paid(
    database_url: str,
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        payout_id = await _waiting(setup, mode=POLL)
        await _approve(setup, payout_id)
        await _release(setup, payout_id, "paid")
        polls = "SELECT count(*) FROM outbox WHERE message_type = 'payout_poll_due'"
        for _ in range(32):
            await _later(setup)
        looked = await count_rows(setup.url, polls)
        for _ in range(3):
            await _later(setup)
        assert await count_rows(setup.url, polls) == looked

    with_sold(database_url, None, body)


def test_an_event_twice_forged_or_out_of_order_counts_once(database_url: str) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        payout_id = await _waiting(setup)
        await _approve(setup, payout_id)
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
        history = await _history(setup, payout_id)
        assert history.facts.state == PayoutState.RETURNED
        assert len(history.events) == 2
        assert await _owed(setup) == PRICE

    with_sold(database_url, None, body)


def test_an_event_of_no_transfer_of_ours_is_shown_to_staff(database_url: str) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        payout_id = await _waiting(setup)
        sent = await setup.wired.control.post(
            "http://mor/_fake/rail/test-rail/transfers",
            headers={"Idempotency-Key": "somebody-else"},
            json={
                "reference": "not-ours",
                "amount": "1.00",
                "currency": "SGD",
                "method": "local_transfer",
                "holder": "Synthetic Co",
                "bank": "Test Bank",
                "account_number": "0000",
            },
        )
        theirs = sent.json()["transfer"]["id"]
        await setup.wired.control.post(
            f"http://mor/_fake/rail/test-rail/transfers/{theirs}/release",
            json={"outcome": "paid"},
        )
        await drain(setup)
        listed = (await setup.wired.control.get("http://mor/staff/payouts")).text
        assert "not-ours" in listed
        assert await _payout_state(setup, payout_id) == PayoutState.AWAITING_APPROVAL

    with_sold(database_url, None, body)


# --- answers that are lost -----------------------------------------------------------


@BOTH_GUARDS
@pytest.mark.parametrize("fault", ["timeout_after_work", "fail_500_after_work"])
def test_an_answer_lost_after_the_work_never_pays_twice(
    database_url: str, guard: DuplicateGuard, fault: str
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        payout_id = await _waiting(setup, guard)
        await _fault(setup, fault)
        await _approve(setup, payout_id)
        assert await _made(setup) == 1
        assert await _states(setup, payout_id) == [TransferState.PENDING]
        await _release(setup, payout_id, "paid")
        assert await _payout_state(setup, payout_id) == PayoutState.PAID

    with_sold(database_url, None, body)


def test_a_rail_with_keys_is_sent_a_lost_transfer_again(database_url: str) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        payout_id = await _waiting(setup, KEYED)
        await _fault(setup, "fail_500")
        await _approve(setup, payout_id)
        history = await _history(setup, payout_id)
        assert history.instructions[0].state == TransferState.PENDING
        assert history.instructions[0].sends == 2
        assert await _made(setup) == 1

    with_sold(database_url, None, body)


def test_a_transfer_that_never_left_is_sent_again_whatever_the_guard(
    database_url: str,
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        payout_id = await _waiting(setup, UNKEYED)
        setup.wired.network.refuse_next = 1
        await _approve(setup, payout_id)
        assert await _states(setup, payout_id) == [TransferState.PENDING]
        assert await _made(setup) == 1

    with_sold(database_url, None, body)


def test_a_rail_without_keys_that_shows_nothing_waits_for_a_person(
    database_url: str,
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        payout_id = await _waiting(setup, UNKEYED)
        await _fault(setup, "fail_500")
        await _approve(setup, payout_id)
        assert await _states(setup, payout_id) == [TransferState.NEEDS_PERSON]
        assert await _payout_state(setup, payout_id) == PayoutState.INSTRUCTED
        assert await _in_transit(setup) == PRICE  # it may have left
        listed = (await setup.wired.control.get("http://mor/staff/payouts")).text
        assert "nobody knows whether a transfer was sent" in listed

        transfer = str((await _history(setup, payout_id)).instructions[0].id)
        await _press(setup, payout_id, "look-again", {"transfer": transfer})
        await drain(setup)
        assert await _states(setup, payout_id) == [TransferState.NEEDS_PERSON]
        assert await _made(setup) == 0  # looked, not sent

        await _press(setup, payout_id, "give-up", {"transfer": transfer})
        assert await _payout_state(setup, payout_id) == PayoutState.FAILED
        assert await _owed(setup) == PRICE
        assert await _in_transit(setup) == 0
        again = await _press(setup, payout_id, "give-up", {"transfer": transfer})
        assert "needs nobody any more" in again
        assert await _owed(setup) == PRICE

    with_sold(database_url, None, body)


def test_news_of_a_transfer_a_person_gave_up_takes_the_money_again(
    database_url: str,
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        payout_id = await _waiting(setup, UNKEYED)
        await _fault(setup, "fail_500")
        await _approve(setup, payout_id)
        transfer = str((await _history(setup, payout_id)).instructions[0].id)
        await _press(setup, payout_id, "give-up", {"transfer": transfer})
        # The rail had it all along.
        sent = await setup.wired.control.post(
            "http://mor/_fake/rail/test-rail/transfers",
            headers={"Idempotency-Key": "late"},
            json={
                "reference": transfer,
                "amount": "50.00",
                "currency": "SGD",
                "method": "local_transfer",
                "holder": "Synthetic Co",
                "bank": "Test Bank",
                "account_number": "0123456789",
            },
        )
        assert sent.status_code == 201, sent.text
        await _release(setup, payout_id, "paid")
        assert await _payout_state(setup, payout_id) == PayoutState.PAID
        assert await _in_transit(setup) == PRICE
        assert await _owed(setup) == 0

    with_sold(database_url, None, body)


def test_a_transfer_of_another_amount_waits_for_a_person(database_url: str) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        payout_id = await _waiting(setup)
        await _approve(setup, payout_id)
        async with await connect(setup.url) as conn, transaction(conn):
            await conn.execute(
                "UPDATE fake_vendor.rail_fake_transfer SET amount = '49.00'"
            )
        await _release(setup, payout_id, "paid")
        assert await _states(setup, payout_id) == [TransferState.NEEDS_PERSON]
        assert await _payout_state(setup, payout_id) == PayoutState.INSTRUCTED

    with_sold(database_url, None, body)


def test_a_refused_account_ends_the_transfer(database_url: str) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        payout_id = await _waiting(setup)
        await _fault(setup, "account_refused")
        await _approve(setup, payout_id)
        assert await _payout_state(setup, payout_id) == PayoutState.FAILED
        assert await _made(setup) == 0
        assert await _owed(setup) == PRICE
        assert "account_refused" in await _show(setup, payout_id)

    with_sold(database_url, None, body)


def test_a_payout_above_the_rails_limit_goes_in_parts_and_only_a_failed_one_returns(
    database_url: str,
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        payout_id = await _waiting(setup, most_minor=2000)
        await _approve(setup, payout_id)
        history = await _history(setup, payout_id)
        amounts = [each.amount_minor for each in history.instructions]
        assert amounts == [2000, 2000, 1000]
        await _release(setup, payout_id, "paid", number=1)
        await _release(setup, payout_id, "failed", number=2)
        assert await _payout_state(setup, payout_id) == PayoutState.INSTRUCTED
        assert await _owed(setup) == 2000
        await _release(setup, payout_id, "paid", number=3)
        assert await _payout_state(setup, payout_id) == PayoutState.FAILED
        assert await _in_transit(setup) == 3000

    with_sold(database_url, None, body)


# --- the decision --------------------------------------------------------------------


def test_a_balance_that_shrank_withdraws_it_and_runs_the_month_again(
    database_url: str,
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        payout_id = await _waiting(setup)
        await deduct(setup, sold.order_id, 700)
        assert "It no longer fits" in await _show(setup, payout_id)
        assert "withdrawn: the balance no longer" in await _approve(setup, payout_id)
        assert await _payout_state(setup, payout_id) == PayoutState.WITHDRAWN
        assert await _made(setup) == 0
        again, first = await runs(setup)
        assert (first.payout_id, first.number) == (payout_id, 1)
        assert (again.month, again.number) == (first.month, 2)
        assert again.paid_minor == PRICE - 700
        assert again.payout_id is not None
        await _approve(setup, again.payout_id)
        assert await _in_transit(setup) == PRICE - 700
        # Only the month's first run schedules the next.
        due = "SELECT count(*) FROM outbox WHERE message_type = 'merchant_payout_due'"
        assert await count_rows(setup.url, due) == 2

    with_sold(database_url, None, body)


def test_a_refused_payout_waits_for_the_next_month(database_url: str) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        payout_id = await _waiting(setup)
        assert "a person refused it" in await _press(setup, payout_id, "refuse")
        await drain(setup)
        assert len(await runs(setup)) == 1
        assert await _owed(setup) == PRICE
        assert "decided before" in await _press(
            setup, payout_id, "approve", {"destination": "1"}
        )
        assert "decided before" in await _press(setup, payout_id, "refuse")
        assert await _made(setup) == 0
        assert (await next_month(setup)).paid_minor == PRICE

    with_sold(database_url, None, body)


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
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        payout_id = await _waiting(setup)
        assert "The account changed" not in await _show(setup, payout_id)
        await _move_account(setup, Currency.SGD)
        # From a page that still showed the old one.
        stale = await _press(setup, payout_id, "approve", {"destination": "1"})
        assert "the account changed since" in stale
        assert "The account changed after this payout was made up" in stale
        assert await _payout_state(setup, payout_id) == PayoutState.AWAITING_APPROVAL
        await _approve(setup, payout_id)
        # One approved goes where it was approved for, whatever changes later.
        async with await connect(setup.url) as conn:
            last_four = await one_value(
                conn, "SELECT last_four FROM fake_vendor.rail_fake_transfer", {}, str
            )
        assert last_four == "3210"

    with_sold(database_url, None, body)


def test_a_merchant_now_paid_in_another_currency_gets_a_new_payout(
    database_url: str,
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        payout_id = await _waiting(setup)
        in_vnd = PayoutCurrency(
            PayoutMethod.LOCAL_TRANSFER,
            Money(500_000, Currency.VND),
            Money(10_000, Currency.VND),
        )
        async with await connect(setup.url) as conn, transaction(conn):
            await set_payout_currency(conn, in_vnd, None, ACTOR, setup.clock[0])
        await _move_account(setup, Currency.VND)
        assert "now paid in another currency" in await _approve(setup, payout_id)
        assert (await runs(setup))[0].number == 2
        assert await _owed(setup) == PRICE
        assert await _made(setup) == 0

    with_sold(database_url, None, body)


def test_nothing_is_approved_for_a_suspended_merchant_or_without_a_rail(
    database_url: str,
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
        assert why in await _show(setup, payout_id)
        assert why in await _press(setup, payout_id, "approve", {"destination": "1"})
        async with await connect(setup.url) as conn, transaction(conn):
            await set_kyb_state(
                conn, merchant_id, KybState.APPROVED, ACTOR, now, setup.rng
            )
            await set_payout_currency(conn, sgd(1000), None, ACTOR, now)
        why = "no rail of ours sends this currency"
        assert why in await _show(setup, payout_id)
        assert why in await _press(setup, payout_id, "approve", {"destination": "1"})
        assert await _payout_state(setup, payout_id) == PayoutState.AWAITING_APPROVAL

    with_sold(database_url, None, body)


def test_two_approvals_at_once_send_it_once(database_url: str) -> None:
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

    with_sold(database_url, None, body)


def test_a_forged_or_foreign_form_changes_nothing(database_url: str) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        payout_id = await _waiting(setup)
        page = _page(payout_id)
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

    with_sold(database_url, None, body)


def test_the_sandbox_page_ends_a_transfer(database_url: str) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        payout_id = await _waiting(setup)
        await _approve(setup, payout_id)
        transfer = (await _history(setup, payout_id)).instructions[0]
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

    with_sold(database_url, None, body)
