"""The bank statement through its edges (docs/design-payments.md §7, the bank
statement): the fake PSP pays out, the fake bank books the credit, the
worker reads both, and the rows and the ledger come out. Every merchant,
buyer and address here is made up."""

import asyncio
import json
import random
import uuid
from datetime import timedelta

import pytest
from postgresql_kit.connection import transaction
from postgresql_kit.rows import has_row, one_value

from mor.bank.inbound import store_inbox
from mor.bank.matching import lock_bank_account
from mor.bank.port import BankAccount
from mor.bank.review import bank_summary
from mor.db.connect import Connection, connect
from mor.dev_vendors.bank import CHARGE_MINOR, DEBIT_MINOR, UNANNOUNCED_MINOR
from mor.ids import (
    BankTransactionId,
    PaymentAttemptId,
    SettlementLineId,
    SettlementPayoutId,
)
from mor.ledger.account import Bank, BankSuspense, PayoutInTransit
from mor.messaging.consumers import run_local
from mor.messaging.facts import SettlementLineReceivedV1, SettlementPayoutReportedV1
from mor.messaging.guard import DuplicateGuard
from mor.messaging.routing import ConsumerName
from mor.payments.attempts import lock_attempt
from mor.psp.port import CaptureMode, SettlementMode, StatusMode
from mor.vendor_inbox import Stored, UndecodableKind
from tests.bank.support import (
    amount_in,
    bank_says,
    book_at_bank,
    cut,
    look_again,
    open_bank,
    paid,
    pay_again,
    start_settlement,
)
from tests.helpers import ENV, count_rows
from tests.payments.support import NOW, Setup, Wiring, drain, drain_all_but, with_setup
from tests.races import waits_holding_nothing
from tests.undecodable import assert_failed_undecodable, rows_written


def _wiring(mode: SettlementMode) -> Wiring:
    return Wiring(
        status_mode=StatusMode.PUSH_FAT,
        capture_mode=CaptureMode.SALE,
        guard=DuplicateGuard.VENDOR_CONSTRAINT,
        settlement_mode=mode,
    )


async def _net(setup: Setup) -> int:
    async with await connect(setup.url) as conn:
        return await one_value(conn, "SELECT net_minor FROM settlement_payout", {}, int)


async def _matches(setup: Setup) -> int:
    return await count_rows(setup.url, "SELECT count(*) FROM bank_match")


async def _the_day(setup: Setup, bank: BankAccount, *bank_faults: str) -> None:
    """A cut, its payout read, the bank's day booked and read."""
    await cut(setup, *bank_faults)
    await look_again(setup)
    await book_at_bank(setup, bank)
    await look_again(setup)


@pytest.mark.parametrize("mode", list(SettlementMode))
def test_a_payout_matched_to_its_credit_moves_from_transit_to_the_bank(
    database_url: str, mode: SettlementMode, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        bank = await open_bank(setup)
        await paid(setup)
        await pay_again(setup)
        await _the_day(setup, bank)

        net = await _net(setup)
        assert await _matches(setup) == 1
        assert await amount_in(setup, PayoutInTransit(setup.shop.account.id)) == 0
        assert await amount_in(setup, BankSuspense(bank.id)) == 0
        assert await amount_in(setup, Bank(bank.id)) == net
        assert await bank_says(setup, bank) == net

        # Read again: nothing new, nothing booked twice.
        await look_again(setup)
        assert await count_rows(setup.url, "SELECT count(*) FROM bank_entry") == 1
        assert await _matches(setup) == 1

    asyncio.run(with_setup(database_url, _wiring(mode), body, rng))


def test_a_credit_read_before_its_payout_waits_in_suspense_then_matches(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup) -> None:
        bank = await open_bank(setup, read_settlement=False)
        await paid(setup)
        await cut(setup)
        await book_at_bank(setup, bank)
        await look_again(setup)
        assert await count_rows(setup.url, "SELECT count(*) FROM bank_entry") == 1
        assert await _matches(setup) == 0
        credit = await amount_in(setup, Bank(bank.id))
        assert await amount_in(setup, BankSuspense(bank.id)) == -credit

        await start_settlement(setup)
        await look_again(setup)

        assert await _matches(setup) == 1
        assert await amount_in(setup, BankSuspense(bank.id)) == 0
        assert await amount_in(setup, PayoutInTransit(setup.shop.account.id)) == 0

    asyncio.run(with_setup(database_url, _wiring(SettlementMode.FILE), body, rng))


@pytest.mark.parametrize("fault", ["no_reference", "reference_cut"])
def test_a_credit_without_its_reference_stays_in_suspense_for_a_person(
    database_url: str, fault: str, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        bank = await open_bank(setup)
        await paid(setup)
        await _the_day(setup, bank, fault)

        net = await _net(setup)
        assert await _matches(setup) == 0
        assert await amount_in(setup, Bank(bank.id)) == net
        assert await amount_in(setup, BankSuspense(bank.id)) == -net
        assert await amount_in(setup, PayoutInTransit(setup.shop.account.id)) == net

    asyncio.run(with_setup(database_url, _wiring(SettlementMode.FILE), body, rng))


def test_a_short_credit_is_matched_and_the_charge_stays_in_transit(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup) -> None:
        bank = await open_bank(setup)
        await paid(setup)
        await _the_day(setup, bank, "short")

        net = await _net(setup)
        assert await _matches(setup) == 1
        assert await amount_in(setup, Bank(bank.id)) == net - CHARGE_MINOR
        assert await amount_in(setup, BankSuspense(bank.id)) == 0
        assert (
            await amount_in(setup, PayoutInTransit(setup.shop.account.id))
            == CHARGE_MINOR
        )

    asyncio.run(with_setup(database_url, _wiring(SettlementMode.FILE), body, rng))


def test_a_credit_that_never_arrives_leaves_the_payout_in_transit(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup) -> None:
        bank = await open_bank(setup)
        await paid(setup)
        await _the_day(setup, bank, "never_arrives")

        assert await count_rows(setup.url, "SELECT count(*) FROM bank_entry") == 0
        assert await amount_in(
            setup, PayoutInTransit(setup.shop.account.id)
        ) == await _net(setup)

    asyncio.run(with_setup(database_url, _wiring(SettlementMode.FILE), body, rng))


def test_a_transaction_listed_twice_is_booked_once(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        bank = await open_bank(setup)
        await paid(setup)
        await _the_day(setup, bank, "listed_twice")

        assert await count_rows(setup.url, "SELECT count(*) FROM bank_entry") == 1
        assert await _matches(setup) == 1
        assert await amount_in(setup, Bank(bank.id)) == await bank_says(setup, bank)

    asyncio.run(with_setup(database_url, _wiring(SettlementMode.FILE), body, rng))


@pytest.mark.parametrize(
    ("fault", "stray"),
    [("unannounced", UNANNOUNCED_MINOR), ("unexpected_debit", -DEBIT_MINOR)],
)
def test_an_entry_no_payout_explains_is_booked_and_left_in_suspense(
    database_url: str, fault: str, stray: int, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        bank = await open_bank(setup)
        await paid(setup)
        await _the_day(setup, bank, fault)

        net = await _net(setup)
        assert await _matches(setup) == 1
        assert await amount_in(setup, Bank(bank.id)) == net + stray
        assert await amount_in(setup, Bank(bank.id)) == await bank_says(setup, bank)
        assert await amount_in(setup, BankSuspense(bank.id)) == -stray
        assert await amount_in(setup, PayoutInTransit(setup.shop.account.id)) == 0

    asyncio.run(with_setup(database_url, _wiring(SettlementMode.FILE), body, rng))


def test_a_bank_that_fails_a_read_is_read_again_later(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        bank = await open_bank(setup)
        await paid(setup)
        await cut(setup)
        await look_again(setup)
        await book_at_bank(setup, bank)
        for fault in ("fail_500", "timeout"):
            scripted = await setup.wired.control.post(
                "http://mor/_fake/bank/faults",
                json={"account": bank.name, "fault": fault},
            )
            assert scripted.status_code == 204
        await look_again(setup)
        await look_again(setup)

        assert await _matches(setup) == 1
        assert await amount_in(setup, Bank(bank.id)) == await bank_says(setup, bank)

    asyncio.run(with_setup(database_url, _wiring(SettlementMode.FILE), body, rng))


def _transaction(transaction_id: BankTransactionId, amount: str) -> dict[str, object]:
    return {
        "transactionId": transaction_id,
        "amount": amount,
        "currency": "SGD",
        "balanceAfterMutation": "10.00",
        "descriptionLines": ["made up"],
        "counterPartyName": "Example Co.",
        "bookDate": "2043-11-18",
    }


def test_the_balance_shown_is_of_the_page_read_last_whatever_the_clock_said(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup) -> None:
        bank = await open_bank(setup)
        async with await connect(setup.url) as conn, transaction(conn):
            for entry_id, balance_after, stored_at in (
                ("BT-1", "10.00", NOW),
                ("BT-2", "20.00", NOW - timedelta(minutes=1)),
            ):
                listed = _transaction(BankTransactionId(entry_id), "10.00")
                page = json.dumps(
                    {
                        "transactions": [
                            listed | {"balanceAfterMutation": balance_after}
                        ],
                        "nextPageKey": None,
                        "hasMore": False,
                    }
                ).encode()
                stored = await store_inbox(conn, bank.id, page, stored_at, setup.rng)
                assert isinstance(stored, Stored)
        await drain(setup)
        async with await connect(setup.url) as conn:
            summary = await bank_summary(conn, bank.id)
        assert summary is not None
        assert summary.bank_balance_minor == 2000 == summary.ledger_minor

    asyncio.run(with_setup(database_url, _wiring(SettlementMode.FILE), body, rng))


def test_an_undecodable_bank_page_fails_its_delivery_and_books_nothing(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup) -> None:
        bank = await open_bank(setup)
        # A good transaction, then one of a part of a cent.
        page = json.dumps(
            {
                "transactions": [
                    _transaction(BankTransactionId("BT-1"), "10.00"),
                    _transaction(BankTransactionId("BT-2"), "0.001"),
                ],
                "nextPageKey": None,
                "hasMore": False,
            }
        ).encode()
        async with await connect(setup.url) as conn, transaction(conn):
            stored = await store_inbox(conn, bank.id, page, NOW, setup.rng)
        assert isinstance(stored, Stored)
        await drain(setup, may_fail=True)
        decoder = ConsumerName.BANK_INBOX_DECODE
        await assert_failed_undecodable(
            setup.url, decoder, UndecodableKind.BANK_TRANSACTIONS, stored.inbox_id
        )
        assert await rows_written(setup.url, decoder) == 0
        assert await amount_in(setup, Bank(bank.id)) == 0

    asyncio.run(with_setup(database_url, _wiring(SettlementMode.FILE), body, rng))


def test_a_match_locks_the_bank_account_before_the_payout(
    database_url: str, rng: random.Random
) -> None:
    """Pinned: two matches at one account would else deadlock."""

    async def body(setup: Setup) -> None:
        bank = await open_bank(setup)
        await paid(setup)
        await cut(setup)
        await look_again(setup)
        async with await connect(setup.url) as conn:
            payout_id = SettlementPayoutId(
                await one_value(conn, "SELECT id FROM settlement_payout", {}, uuid.UUID)
            )
        reported = SettlementPayoutReportedV1(
            settlement_payout_id=payout_id, psp_account_id=setup.shop.account.id
        )

        async def matches(conn: Connection) -> None:
            await run_local(
                conn,
                ConsumerName.BANK_ENTRY_MATCH,
                reported,
                ENV,
                setup.clock[0],
                setup.rng,
            )

        async def payout_is_free(conn: Connection) -> bool:
            return await has_row(
                conn,
                "SELECT 1 FROM settlement_payout WHERE id = %(id)s"
                " FOR UPDATE SKIP LOCKED",
                {"id": payout_id},
            )

        await waits_holding_nothing(
            setup.url,
            lambda conn: lock_bank_account(conn, bank.id),
            matches,
            payout_is_free,
        )

    asyncio.run(with_setup(database_url, _wiring(SettlementMode.API), body, rng))


def test_a_settled_line_is_locked_after_its_attempt(
    database_url: str, rng: random.Random
) -> None:
    """Pinned: an order's payment locks the attempt, then its lines."""

    async def body(setup: Setup) -> None:
        await open_bank(setup)
        await paid(setup)
        await cut(setup)
        setup.clock[0] += setup.shop.account.settlement_interval
        await drain_all_but(setup, ConsumerName.SETTLEMENT_LINE_BOOK)
        async with await connect(setup.url) as conn:
            line_id = SettlementLineId(
                await one_value(conn, "SELECT id FROM settlement_line", {}, uuid.UUID)
            )
            attempt_id = PaymentAttemptId(
                await one_value(conn, "SELECT id FROM payment_attempt", {}, uuid.UUID)
            )
        received = SettlementLineReceivedV1(
            settlement_line_id=line_id, psp_account_id=setup.shop.account.id
        )

        async def books(conn: Connection) -> None:
            await run_local(
                conn,
                ConsumerName.SETTLEMENT_LINE_BOOK,
                received,
                ENV,
                setup.clock[0],
                setup.rng,
            )

        async def line_is_free(conn: Connection) -> bool:
            return await has_row(
                conn,
                "SELECT 1 FROM settlement_line WHERE id = %(id)s"
                " FOR UPDATE SKIP LOCKED",
                {"id": line_id},
            )

        await waits_holding_nothing(
            setup.url,
            lambda conn: lock_attempt(conn, attempt_id),
            books,
            line_is_free,
        )

    asyncio.run(with_setup(database_url, _wiring(SettlementMode.API), body, rng))
