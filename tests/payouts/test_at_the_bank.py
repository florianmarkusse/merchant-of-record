"""What our bank shows of a payout (docs/design-payouts.md §10): each transfer leaving
and coming back and both sides of each conversion are matched by reference and clear
what was in transit, and a movement that the rail never told us of makes us ask it."""

import random
from dataclasses import dataclass
from datetime import timedelta

import pytest
from postgresql_kit.connection import transaction
from postgresql_kit.rows import fetch_all, one_value

import mor.dev_vendors.connection
from mor.bank.entries import Transfer
from mor.bank.port import BankAccount
from mor.bank.review import linkable
from mor.db.connect import connect
from mor.dev_vendors.bank import move_rail_money
from mor.ids import BankAccountId, BankEntryId, MerchantPayoutId
from mor.messaging.guard import DuplicateGuard
from mor.messaging.routing import ConsumerName
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.payouts.records import ConversionState, PayoutRail, PayoutState
from mor.payouts.review import InTransit, in_transit, unexplained
from mor.payouts.transfers import TransferState
from mor.rails.port import RailAccount, RailStatusMode
from tests.bank.support import BANK, bank_day, book_at_bank, show_rail
from tests.helpers import count_rows
from tests.payments.support import (
    Setup,
    drain,
    drain_all_but,
    try_once,
    try_then_refuse,
    words,
)
from tests.payouts.support import (
    IN_VND,
    PRICE,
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
    release,
    send_unasked,
    set_up,
    sgd,
    show_payout,
    their_transfer,
    top_up,
)
from tests.refunds.support import balance_of
from tests.returns.support import Sold, with_sold


KEYED = DuplicateGuard.VENDOR_CONSTRAINT
UNKEYED = DuplicateGuard.NONE
PUSH = RailStatusMode.PUSH
POLL = RailStatusMode.POLL
CHARGE = 1500  # the fake bank's


@dataclass(frozen=True)
class _Start:
    rail: RailAccount
    payout_id: MerchantPayoutId
    bank: BankAccount


async def _waiting(
    setup: Setup, guard: DuplicateGuard = KEYED, mode: RailStatusMode = PUSH
) -> _Start:
    """SGD 50.00 that waits for approval, and the bank account it is paid from."""
    rail = await make_rail(setup, guard, mode)
    await top_up(setup, rail, Money(1_000_000, Currency.SGD))
    await set_up(setup, sgd(1000), rail=PayoutRail(rail.id, None))
    run = await next_month(setup)
    assert run.payout_id is not None
    return _Start(rail, run.payout_id, await show_rail(setup, rail, Currency.SGD))


async def _release(setup: Setup, outcome: str, *, push: str = "once") -> None:
    await release(setup, await their_transfer(setup), outcome, push=push)
    await drain(setup)


async def _bank_fault(setup: Setup, fault: str) -> None:
    sent = await setup.wired.control.post(
        "http://mor/_fake/rail/test-rail/bank-fault", json={"fault": fault}
    )
    assert sent.status_code == 204, sent.text


async def _transit(setup: Setup) -> list[InTransit]:
    async with await connect(setup.url) as conn:
        return await in_transit(conn)


async def _leaving(setup: Setup) -> int:
    return -await balance_of(setup, "merchant_payout_in_transit")


async def _transfer(setup: Setup, payout_id: MerchantPayoutId) -> TransferState:
    (only,) = (await history_of(setup, payout_id)).instructions
    return only.state


@dataclass(frozen=True)
class _Seen:
    id: BankEntryId
    amount_minor: int


async def _unmatched(setup: Setup) -> list[_Seen]:
    async with await connect(setup.url) as conn:
        return await fetch_all(
            conn,
            "SELECT e.id, e.amount_minor FROM bank_entry e WHERE NOT EXISTS"
            " (SELECT 1 FROM bank_match m WHERE m.entry_id = e.id)"
            " ORDER BY e.amount_minor, e.id",
            {},
            _Seen,
        )


async def _link(
    setup: Setup, bank_id: BankAccountId, entry_id: BankEntryId, what: str
) -> str:
    sent = await setup.wired.control.post(
        f"http://mor/staff/bank/{bank_id}/entries/{entry_id}/link",
        data={"what": what},
        headers=SAME_SITE,
    )
    assert sent.status_code == 303, sent.text
    await drain(setup)
    return sent.headers["location"].replace("+", " ")


# --- a transfer ----------------------------------------------------------------------


@pytest.mark.parametrize("mode", [PUSH, POLL])
def test_a_transfer_the_bank_shows_leaving_is_no_longer_in_transit(
    database_url: str, mode: RailStatusMode, rng: random.Random
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        start = await _waiting(setup, mode=mode)
        await approve_payout(setup, start.payout_id)
        (waiting,) = await _transit(setup)
        assert (waiting.in_transit_minor, unexplained(waiting)) == (-PRICE, 0)
        await bank_day(setup, start.bank)
        assert await _leaving(setup) == 0
        assert await _transit(setup) == []
        assert await balance_of(setup, "bank_suspense") == 0
        await _release(setup, "paid")
        await bank_day(setup, start.bank)
        assert await _leaving(setup) == 0
        shown = words(await show_payout(setup, start.payout_id))
        assert "transfer 1 left" in shown
        assert "transfer 1 came back" not in shown

    with_sold(database_url, None, body, rng)


@pytest.mark.parametrize("outcomes", [("failed",), ("paid", "returned")])
@pytest.mark.parametrize("bank_first", [False, True])
def test_money_that_comes_back_clears_both_ways_whichever_we_hear_first(
    database_url: str, outcomes: tuple[str, ...], bank_first: bool, rng: random.Random
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        start = await _waiting(setup)
        await approve_payout(setup, start.payout_id)
        for outcome in outcomes[:-1]:
            await _release(setup, outcome)
        # A forged event is refused: the rail's news then only comes when we ask.
        await _release(
            setup, outcomes[-1], push="bad_signature" if bank_first else "once"
        )
        await bank_day(setup, start.bank)
        assert await _transfer(setup, start.payout_id) in (
            TransferState.FAILED,
            TransferState.RETURNED,
        )
        assert await _leaving(setup) == 0
        assert await _transit(setup) == []
        assert await balance_of(setup, "bank_suspense") == 0
        assert -await balance_of(setup, "merchant_payable") == PRICE  # once
        assert await _unmatched(setup) == []

    with_sold(database_url, None, body, rng)


def test_money_back_long_after_a_polled_rail_was_last_asked_is_owed_again(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        start = await _waiting(setup, mode=POLL)
        await approve_payout(setup, start.payout_id)
        await _release(setup, "paid")
        for _ in range(35):
            setup.clock[0] += timedelta(days=1, minutes=1)
            await drain(setup)
        await _release(setup, "returned")
        assert await _transfer(setup, start.payout_id) == TransferState.PAID
        await bank_day(setup, start.bank)
        assert await _transfer(setup, start.payout_id) == TransferState.RETURNED
        assert await _transit(setup) == []
        assert -await balance_of(setup, "merchant_payable") == PRICE

    with_sold(database_url, None, body, rng)


def test_money_back_that_neither_the_rail_nor_the_bank_explains_is_found_by_a_person(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        start = await _waiting(setup, mode=POLL)
        await approve_payout(setup, start.payout_id)
        await _release(setup, "paid")
        await bank_day(setup, start.bank)
        for _ in range(35):
            setup.clock[0] += timedelta(days=1, minutes=1)
            await drain(setup)
        await _bank_fault(setup, "no_reference")
        await _release(setup, "returned")
        await bank_day(setup, start.bank)
        assert await _transfer(setup, start.payout_id) == TransferState.PAID
        (sent,) = (await history_of(setup, start.payout_id)).instructions
        (back,) = await _unmatched(setup)
        what = f"transfer:{sent.id}"
        assert "not linked" in await _link(setup, start.bank.id, back.id, what)

        await press(setup, start.payout_id, "look-again", {"transfer": str(sent.id)})
        await drain(setup)
        assert await _transfer(setup, start.payout_id) == TransferState.RETURNED
        assert -await balance_of(setup, "merchant_payable") == PRICE
        assert "note=linked" in await _link(setup, start.bank.id, back.id, what)
        assert await _transit(setup) == []

    with_sold(database_url, None, body, rng)


def test_a_transfer_a_person_gave_up_is_taken_again_once_the_bank_shows_it(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        start = await _waiting(setup, UNKEYED)
        await rail_fault(setup, "fail_500")
        await approve_payout(setup, start.payout_id)
        (stuck,) = (await history_of(setup, start.payout_id)).instructions
        assert stuck.state == TransferState.NEEDS_PERSON
        await press(setup, start.payout_id, "give-up", {"transfer": str(stuck.id)})
        await drain(setup)
        # It was only slow: the rail sends it after all.
        await send_unasked(setup, str(stuck.id))
        assert await _transfer(setup, start.payout_id) == TransferState.GIVEN_UP
        assert -await balance_of(setup, "merchant_payable") == PRICE
        await bank_day(setup, start.bank)
        assert await _transfer(setup, start.payout_id) == TransferState.PENDING
        history = await history_of(setup, start.payout_id)
        assert history.facts.state == PayoutState.INSTRUCTED
        assert await balance_of(setup, "merchant_payable") == 0
        assert await _transit(setup) == []

    with_sold(database_url, None, body, rng)


def test_a_transfer_given_up_and_made_after_all_is_found_by_looking_again(
    database_url: str,
    rng: random.Random,
) -> None:
    """The bank tells nothing where a person linked another entry to it before."""

    async def body(setup: Setup, _sold: Sold) -> None:
        start = await _waiting(setup, UNKEYED)
        await rail_fault(setup, "fail_500")
        await approve_payout(setup, start.payout_id)
        (stuck,) = (await history_of(setup, start.payout_id)).instructions
        named = {"transfer": str(stuck.id)}
        await press(setup, start.payout_id, "give-up", named)
        await press(setup, start.payout_id, "look-again", named)
        await drain(setup)
        assert await _transfer(setup, start.payout_id) == TransferState.GIVEN_UP
        assert -await balance_of(setup, "merchant_payable") == PRICE

        await send_unasked(setup, str(stuck.id))
        await press(setup, start.payout_id, "look-again", named)
        await drain(setup)
        assert await _transfer(setup, start.payout_id) == TransferState.PENDING
        assert await balance_of(setup, "merchant_payable") == 0

    with_sold(database_url, None, body, rng)


# --- what the bank gets wrong --------------------------------------------------------


def test_a_charge_beside_a_transfer_stays_in_transit_and_is_shown(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        start = await _waiting(setup)
        await _bank_fault(setup, "charge")
        await approve_payout(setup, start.payout_id)
        await bank_day(setup, start.bank)
        (left,) = await _transit(setup)
        assert (left.in_transit_minor, left.awaited_minor) == (CHARGE, 0)
        page = await setup.wired.control.get("http://mor/staff/payouts")
        text = words(page.text)
        assert "In transit" in text and "Unexplained" in text and "15.00" in text

    with_sold(database_url, None, body, rng)


def test_a_charge_never_takes_all_that_comes_back(
    database_url: str, rng: random.Random
) -> None:
    """Of the fake: the entry would be gone, with no fault to say so."""

    async def body(setup: Setup, _sold: Sold) -> None:
        start = await _waiting(setup)
        async with (
            await mor.dev_vendors.connection.connect(setup.url) as conn,
            transaction(conn),
        ):
            await move_rail_money(
                conn,
                start.bank.name,
                "TRANSFER RETURNED",
                CHARGE,
                "ref",
                "trf",
                "charge",
            )
        await bank_day(setup, start.bank)
        assert [each.amount_minor for each in await _unmatched(setup)] == [CHARGE]

    with_sold(database_url, None, body, rng)


def test_a_transfer_listed_twice_by_the_bank_is_matched_once(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        start = await _waiting(setup)
        await _bank_fault(setup, "listed_twice")
        await approve_payout(setup, start.payout_id)
        await bank_day(setup, start.bank)
        assert await _transit(setup) == []
        matches = "SELECT count(*) FROM bank_match WHERE instruction_id IS NOT NULL"
        assert await count_rows(setup.url, matches) == 1

    with_sold(database_url, None, body, rng)


def test_a_transfer_sent_twice_by_the_rail_is_left_for_a_person(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        start = await _waiting(setup, UNKEYED)
        await approve_payout(setup, start.payout_id)
        (sent,) = (await history_of(setup, start.payout_id)).instructions
        await send_unasked(setup, str(sent.id))
        await bank_day(setup, start.bank)
        assert [each.amount_minor for each in await _unmatched(setup)] == [-PRICE] * 2
        first = (await _unmatched(setup))[0]
        note = await _link(setup, start.bank.id, first.id, f"transfer:{sent.id}")
        assert "note=linked" in note
        # The other stays in suspense: money of ours that left once too often.
        assert await _transit(setup) == []
        (other,) = await _unmatched(setup)
        note = await _link(setup, start.bank.id, other.id, f"transfer:{sent.id}")
        assert "not linked" in note

    with_sold(database_url, None, body, rng)


def test_a_person_links_a_transfer_and_its_return_that_name_nothing(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        start = await _waiting(setup)
        await _bank_fault(setup, "no_reference")
        await approve_payout(setup, start.payout_id)
        await _bank_fault(setup, "no_reference")
        await _release(setup, "failed")
        await bank_day(setup, start.bank)
        (sent,) = (await history_of(setup, start.payout_id)).instructions
        out, back = await _unmatched(setup)
        assert (out.amount_minor, back.amount_minor) == (-PRICE, PRICE)
        what = f"transfer:{sent.id}"
        # The rail says it failed, so its debit is no choice, nor its return yet.
        assert "not linked" in await _link(setup, start.bank.id, back.id, what)
        page = f"http://mor/staff/bank/{start.bank.id}"
        assert what not in (await setup.wired.control.get(page)).text

    with_sold(database_url, None, body, rng)


def test_a_person_links_a_transfer_that_names_nothing(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        start = await _waiting(setup)
        await _bank_fault(setup, "no_reference")
        await approve_payout(setup, start.payout_id)
        await bank_day(setup, start.bank)
        assert await _leaving(setup) == PRICE
        (sent,) = (await history_of(setup, start.payout_id)).instructions
        (seen,) = await _unmatched(setup)
        what = f"transfer:{sent.id}"
        page = f"http://mor/staff/bank/{start.bank.id}"
        offered = (await setup.wired.control.get(page)).text
        assert f'value="{what}"' in offered
        assert "note=linked" in await _link(setup, start.bank.id, seen.id, what)
        assert await _transit(setup) == []
        shown = words((await setup.wired.control.get(page)).text)
        assert "transfer 1 of a merchant's payout" in shown

    with_sold(database_url, None, body, rng)


def test_a_transfer_that_may_have_left_can_be_linked_after_a_resend_that_never_did(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        start = await _waiting(setup)
        await rail_fault(setup, "timeout_after_work")
        await press_approve(setup, start.payout_id)
        await drain_all_but(setup, ConsumerName.RAIL_TRANSFER_CREATE)
        await try_then_refuse(setup, ConsumerName.RAIL_TRANSFER_CREATE)
        (sent,) = (await history_of(setup, start.payout_id)).instructions
        assert (sent.state, sent.sends) == (TransferState.REQUESTED, 2)
        async with await connect(setup.url) as conn:
            choices = await linkable(conn, start.bank.id)
        assert Transfer(sent.id) in [choice.named for choice in choices]

    with_sold(database_url, None, body, rng)


# --- the rail's own id ---------------------------------------------------------------


def test_an_entry_with_the_rails_id_alone_matches_once_the_rail_told_us_it(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        start = await _waiting(setup)
        await _bank_fault(setup, "rail_id_only")
        # The answer is lost after the work, so we do not know the rail's id.
        await rail_fault(setup, "fail_500_after_work")
        await press_approve(setup, start.payout_id)
        await drain_all_but(setup, ConsumerName.RAIL_TRANSFER_CREATE)
        await try_once(setup, ConsumerName.RAIL_TRANSFER_CREATE)
        await book_at_bank(setup, start.bank)
        setup.clock[0] += timedelta(hours=1, minutes=1)
        await drain_all_but(setup, ConsumerName.RAIL_TRANSFER_CREATE)
        assert len(await _unmatched(setup)) == 1
        await drain(setup)
        assert await _unmatched(setup) == []
        assert await _transit(setup) == []

    with_sold(database_url, None, body, rng)


# --- a conversion --------------------------------------------------------------------


@dataclass(frozen=True)
class _Bought:
    payout_id: MerchantPayoutId
    dollars: BankAccount
    dong: BankAccount


async def _in_vnd(
    setup: Setup, guard: DuplicateGuard = KEYED, *, settles_later: bool = False
) -> _Bought:
    """An order in SGD, paid out in VND bought with dollars, waits for approval."""
    rail = await make_rail(setup, guard, settles_later=settles_later)
    await top_up(setup, rail, Money(100_000, Currency.USD))
    dollars = await show_rail(setup, rail, Currency.USD)
    dong = await show_rail(setup, rail, Currency.VND)
    await set_up(setup, IN_VND, rail=PayoutRail(rail.id, None))
    await fresh_rates(setup, next_first(setup.clock[0]).date())
    run = await next_month(setup)
    assert run.payout_id is not None, run
    return _Bought(run.payout_id, dollars, dong)


async def _nothing_left(setup: Setup) -> None:
    assert await _transit(setup) == []
    for kind in ("funds_in_transit", "merchant_payout_in_transit", "bank_suspense"):
        for currency in (Currency.USD, Currency.VND):
            assert await balance_of(setup, kind, currency) == 0, (kind, currency)


@pytest.mark.parametrize("settles_later", [False, True])
def test_after_a_payout_in_another_currency_nothing_is_in_transit(
    database_url: str, settles_later: bool, rng: random.Random
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        start = await _in_vnd(setup, settles_later=settles_later)
        await approve_payout(setup, start.payout_id)
        if settles_later:
            await bank_day(setup, start.dollars, start.dong)
            # What was sold left, what was bought has still to come.
            (_payout, bought) = await _transit(setup)
            assert bought.in_transit_minor == bought.awaited_minor > 0
            settled = await setup.wired.control.post(
                "http://mor/_fake/rail/test-rail/conversions/settle"
            )
            assert settled.status_code == 204
            setup.clock[0] += timedelta(days=1)
            await drain(setup)
        await _release(setup, "paid")
        await bank_day(setup, start.dollars, start.dong)
        await _nothing_left(setup)
        shown = words(await show_payout(setup, start.payout_id))
        assert "conversion 1: what it sold left" in shown
        assert "conversion 1: what it bought came in" in shown

    with_sold(database_url, None, body, rng)


def test_a_conversion_a_person_gave_up_is_booked_once_the_bank_shows_it(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        start = await _in_vnd(setup, UNKEYED)
        await rail_fault(setup, "fail_500")
        await approve_payout(setup, start.payout_id)
        (stuck,) = (await history_of(setup, start.payout_id)).conversions
        assert stuck.state == ConversionState.NEEDS_PERSON
        named = {"conversion": str(stuck.id)}
        await press(setup, start.payout_id, "give-up-conversion", named)
        await drain(setup)
        # It was only slow: the rail makes it after all.
        late = await setup.wired.control.post(
            "http://mor/_fake/rail/test-rail/conversions",
            json={
                "reference": str(stuck.id),
                "sell_currency": "USD",
                "buy_currency": "VND",
                "buy_amount": str(stuck.asked_minor),
            },
            headers={"Idempotency-Key": "late"},
        )
        assert late.status_code == 201, late.text
        await bank_day(setup, start.dollars, start.dong)
        states = [
            each.state
            for each in (await history_of(setup, start.payout_id)).conversions
        ]
        assert states == [ConversionState.SETTLED, ConversionState.SETTLED]
        await _nothing_left(setup)
        entries = (
            "SELECT count(*) FROM journal_entry"
            " WHERE idempotency_key LIKE 'payout-conversion:%%'"
        )
        assert await count_rows(setup.url, entries) == 2

    with_sold(database_url, None, body, rng)


# --- a carrier -----------------------------------------------------------------------


def test_a_person_links_a_debit_to_the_carrier_it_paid(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        start = await _waiting(setup)
        await approve_payout(setup, start.payout_id)
        async with await connect(setup.url) as conn:
            carrier = await one_value(
                conn,
                "SELECT carrier FROM carrier_account ORDER BY carrier LIMIT 1",
                {},
                str,
            )
        await _debit(setup, 2500)
        await bank_day(setup, start.bank)
        (seen,) = await _unmatched(setup)
        assert "not linked" in await _link(
            setup, start.bank.id, seen.id, "carrier:nobody"
        )
        note = await _link(setup, start.bank.id, seen.id, f"carrier:{carrier}")
        assert "note=linked" in note
        assert await balance_of(setup, "carrier_payable") == 2500
        assert await balance_of(setup, "bank_suspense") == 0
        page = await setup.wired.control.get(f"http://mor/staff/bank/{start.bank.id}")
        assert f"paid to carrier {carrier}" in words(page.text)

    with_sold(database_url, None, body, rng)


async def _debit(setup: Setup, amount_minor: int) -> None:
    """A payment of ours that the bank shows with a text of its own."""
    async with await connect(setup.url) as conn, transaction(conn):
        await conn.execute(
            "INSERT INTO fake_vendor.bank_fake_transaction"
            " (account, amount_minor, description, counterparty, state, faults)"
            " VALUES (%(bank)s, %(amount)s, 'INVOICE 77', 'A carrier', 'pending',"
            " '{}')",
            {"bank": BANK, "amount": -amount_minor},
        )
