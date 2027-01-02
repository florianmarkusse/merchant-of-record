"""Rows of one moment show in an order that does not hang on their random ids: by the
vendor's id, the journal key or our own number. Each test makes two such rows whose
ids sort against that order."""

import asyncio
import random
import uuid
from dataclasses import dataclass, replace
from datetime import timedelta

from postgresql_kit.connection import transaction

from mor.bank.review import entries_of
from mor.db.connect import Connection, connect
from mor.disputes.review import dispute_history, waiting_lines
from mor.hosts.records import HostState
from mor.hosts.store import host_named
from mor.ids import (
    HostName,
    JournalEntryId,
    JournalKey,
    PspDisputeId,
    PspLineId,
    RefundId,
    SettlementLineId,
)
from mor.ledger.account import DisputeBorne, MerchantPayable
from mor.ledger.entry import build_entry, credit, debit
from mor.ledger.store import record_entry
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.payouts.records import PayoutRail
from mor.payouts.review import not_arrived
from mor.payouts.run import holds_left
from mor.payouts.told import merchant_payouts
from mor.settlement.fetch import start_settlement_reading
from mor.settlement.review import exceptions_of, settled_of_refund
from tests.bank.support import cut, look_again, open_bank
from tests.disputes.support import dispute, our_dispute
from tests.payments.support import (
    ACTOR,
    FAT_SALE_KEYED,
    Setup,
    drain,
    with_setup,
)
from tests.payouts.support import (
    approve_payout,
    banked,
    make_rail,
    next_month,
    release,
    set_up,
    sgd,
    their_transfer,
    top_up,
)
from tests.refunds.support import made_refund, only_order, paid_order
from tests.returns.support import Sold, with_sold


# Which sorts first by id. In every test the row that should show second by what we
# sort on has `LOW`, so an order read from the ids is the wrong one.
LOW = uuid.UUID("00000000-0000-7000-8000-000000000001")
HIGH = uuid.UUID("ffffffff-ffff-7fff-bfff-ffffffffffff")


@dataclass(frozen=True, kw_only=True)
class _LineLike:
    """A settlement line like one we read, in what differs."""

    id: SettlementLineId
    vendor_line_id: PspLineId
    type: str
    refund_id: RefundId | None
    provider_dispute_id: PspDisputeId | None


async def _copy_line(conn: Connection, like: _LineLike) -> None:
    await conn.execute(
        """
        INSERT INTO settlement_line
          (id, account_id, vendor_line_id, type, vendor_type, provider_payment_id,
           our_reference, currency, gross_numerator, gross_denominator, gross_minor,
           fee_numerator, fee_denominator, fee_minor, rounding, attempt_id, state,
           recorded_at, updated_at, vendor_payout_id, settled_at, refund_id,
           provider_refund_id, provider_dispute_id)
        SELECT %(id)s, account_id, %(line)s, %(type)s::settlement_line_type,
               vendor_type, provider_payment_id, our_reference, currency,
               gross_numerator, gross_denominator, gross_minor, fee_numerator,
               fee_denominator, fee_minor, rounding,
               CASE WHEN %(refund)s::uuid IS NULL THEN attempt_id END, 'waiting',
               recorded_at, updated_at, vendor_payout_id, settled_at, %(refund)s::uuid,
               CASE WHEN %(refund)s::uuid IS NOT NULL THEN 'their-refund' END,
               %(dispute)s
        FROM settlement_line WHERE type = 'capture' AND state = 'booked'
        """,
        {
            "id": like.id,
            "line": like.vendor_line_id,
            "type": like.type,
            "refund": like.refund_id,
            "dispute": like.provider_dispute_id,
        },
    )


def _dispute_line(
    row_id: SettlementLineId, line: PspLineId, theirs: PspDisputeId
) -> _LineLike:
    return _LineLike(
        id=row_id,
        vendor_line_id=line,
        type="dispute",
        refund_id=None,
        provider_dispute_id=theirs,
    )


async def _settled_payment(setup: Setup) -> None:
    await paid_order(setup)
    async with await connect(setup.url) as conn, transaction(conn):
        assert await start_settlement_reading(
            conn, setup.shop.account.id, ACTOR, setup.clock[0], setup.rng
        )
    await cut(setup)
    await look_again(setup)


def test_a_refunds_lines_of_one_moment_show_by_the_psps_line_id(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        await _settled_payment(setup)
        made = await made_refund(setup, await only_order(setup), 1)
        async with await connect(setup.url) as conn, transaction(conn):
            for row_id, line in ((HIGH, "a"), (LOW, "b")):
                await _copy_line(
                    conn,
                    _LineLike(
                        id=SettlementLineId(row_id),
                        vendor_line_id=PspLineId(line),
                        type="refund",
                        refund_id=made.refund_id,
                        provider_dispute_id=None,
                    ),
                )
        async with await connect(setup.url) as conn:
            shown = await settled_of_refund(conn, made.refund_id)
        assert [row.vendor_line_id for row in shown] == ["a", "b"]

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


def test_exceptions_of_one_moment_show_by_the_psps_line_id(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        await _settled_payment(setup)
        async with await connect(setup.url) as conn, transaction(conn):
            # The newest first: of one moment, the later line id.
            for row_id, line in ((HIGH, "a"), (LOW, "b")):
                like = _dispute_line(
                    SettlementLineId(row_id), PspLineId(line), PspDisputeId("dp_test")
                )
                await _copy_line(conn, like)
                await conn.execute(
                    """
                    INSERT INTO settlement_exception
                      (id, account_id, line_id, kind, detail, created_at)
                    VALUES (%(id)s, %(account)s, %(id)s, 'unknown_type', 'test',
                            %(now)s)
                    """,
                    {
                        "id": row_id,
                        "account": setup.shop.account.id,
                        "now": setup.clock[0],
                    },
                )
        async with await connect(setup.url) as conn:
            shown = await exceptions_of(conn, setup.shop.account.id)
        assert [row.vendor_ref for row in shown] == ["b", "a"]

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


def test_dispute_lines_of_one_moment_show_by_the_psps_line_id(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        await _settled_payment(setup)
        theirs = await dispute(setup, 100)
        await drain(setup)
        ours = await our_dispute(setup, theirs)
        async with await connect(setup.url) as conn, transaction(conn):
            for row_id, line in ((HIGH, "a"), (LOW, "b")):
                like = _dispute_line(SettlementLineId(row_id), PspLineId(line), theirs)
                await _copy_line(conn, like)
        async with await connect(setup.url) as conn:
            waiting = await waiting_lines(conn)
            history = await dispute_history(conn, ours.id, setup.clock[0])
        assert [row.id for row in waiting] == ["a", "b"]
        assert history is not None
        assert [row.id for row in history.settled] == ["a", "b"]

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


def test_bank_entries_of_one_moment_show_by_the_banks_entry_id(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        await paid_order(setup)
        bank = await open_bank(setup)
        await banked(setup, bank)
        async with await connect(setup.url) as conn, transaction(conn):
            # The newest first: of one moment, the later entry id.
            for row_id, entry in ((HIGH, "a"), (LOW, "b")):
                await conn.execute(
                    """
                    INSERT INTO bank_entry
                      (id, bank_account_id, vendor_entry_id, amount_minor, currency,
                       remittance, counterparty, booked_on, balance_after_minor,
                       inbox_id, recorded_at)
                    SELECT %(id)s, bank_account_id, %(entry)s, amount_minor, currency,
                           remittance, counterparty, booked_on, balance_after_minor,
                           inbox_id, recorded_at
                    FROM bank_entry ORDER BY vendor_entry_id LIMIT 1
                    """,
                    {"id": row_id, "entry": entry},
                )
        async with await connect(setup.url) as conn:
            shown = await entries_of(conn, bank.id, 50)
        copies = [row.vendor_entry_id for row in shown if row.id in (HIGH, LOW)]
        assert copies == ["b", "a"]

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


def test_movements_of_one_moment_show_by_their_journal_key(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        await set_up(setup, sgd(1000))
        await next_month(setup)
        now = setup.clock[0]
        async with await connect(setup.url) as conn, transaction(conn):
            for row_id, refund, amount_minor in ((HIGH, "a", 1), (LOW, "b", 2)):
                amount = Money(amount_minor, Currency.SGD)
                entry = build_entry(
                    JournalKey(f"refund:{refund}"),
                    "test",
                    now,
                    ACTOR,
                    [
                        debit(MerchantPayable(setup.shop.merchant_id), amount),
                        credit(DisputeBorne(), amount),
                    ],
                    now,
                    setup.rng,
                    order_id=sold.order_id,
                )
                await record_entry(conn, replace(entry, id=JournalEntryId(row_id)))
        async with await connect(setup.url) as conn:
            told = await merchant_payouts(conn, setup.shop.merchant_id, None, 1)
        movements = told[0].orders[0].movements[-2:]
        assert [each.amount.amount_minor for each in movements] == [-1, -2]

    with_sold(database_url, None, body, rng)


def test_transfers_of_one_moment_that_did_not_arrive_show_by_their_number(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        account = await make_rail(setup)
        await top_up(setup, account, Money(1_000_000, Currency.SGD))
        await set_up(setup, sgd(1000), rail=PayoutRail(account.id, None))
        run = await next_month(setup)
        assert run.payout_id is not None
        await approve_payout(setup, run.payout_id)
        await release(setup, await their_transfer(setup), "failed")
        await drain(setup)
        async with await connect(setup.url) as conn, transaction(conn):
            # The newest first: of one moment, the later part.
            for row_id, number in ((LOW, 7), (HIGH, 8)):
                await conn.execute(
                    """
                    INSERT INTO payout_instruction
                      (id, payout_id, number, rail_account_id, idempotency_key,
                       amount_minor, currency, request_state, sends, state,
                       created_at, updated_at)
                    SELECT %(id)s, payout_id, %(number)s, rail_account_id,
                           'copy:' || %(number)s::text, amount_minor, currency,
                           request_state, sends, state, created_at, updated_at
                    FROM payout_instruction WHERE number = 1
                    """,
                    {"id": row_id, "number": number},
                )
        async with await connect(setup.url) as conn:
            shown = await not_arrived(conn)
        assert [row.number for row in shown] == [8, 7, 1]

    with_sold(database_url, None, body, rng)


def test_the_reserve_of_a_month_run_twice_is_used_from_the_first_run_on(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        await set_up(setup, sgd(1000), reserve_bps=1000)
        await next_month(setup)
        # The month again, as after a withdrawn payout, whose reserve stays held.
        async with await connect(setup.url) as conn, transaction(conn):
            await conn.execute(
                """
                INSERT INTO merchant_payout_run
                  (id, merchant_id, month, number, state, created_at, updated_at)
                SELECT %(id)s, merchant_id, month, number + 1, state, created_at,
                       updated_at
                FROM merchant_payout_run WHERE state = 'payout_made'
                """,
                {"id": LOW},
            )
            await conn.execute(
                """
                INSERT INTO merchant_payout
                  (id, run_id, terms_id, destination_id, state, amount_minor,
                   transfer_fee_minor, currency, created_at, updated_at)
                SELECT %(id)s, %(id)s, terms_id, destination_id, 'withdrawn',
                       amount_minor, transfer_fee_minor, currency, created_at,
                       updated_at
                FROM merchant_payout
                """,
                {"id": LOW},
            )
            await conn.execute(
                """
                INSERT INTO reserve_hold
                  (id, payout_id, currency, amount_minor, ends_at)
                SELECT %(id)s, %(id)s, currency, 1, ends_at FROM reserve_hold
                """,
                {"id": LOW},
            )
        async with await connect(setup.url) as conn:
            holds = await holds_left(conn, setup.shop.merchant_id)
        assert [hold.left.amount_minor for hold in holds] == [500, 1]

    with_sold(database_url, None, body, rng)


def test_a_name_nobody_holds_is_of_whoever_changed_it_last(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        host = HostName("shop.fruit.example")
        now = setup.clock[0]
        async with await connect(setup.url) as conn, transaction(conn):
            for row_id, letter, changed_at in (
                (HIGH, "a", now),
                (LOW, "b", now + timedelta(days=1)),
            ):
                await conn.execute(
                    """
                    INSERT INTO merchant_host
                      (id, merchant_id, host, used_for, state, dns_label, look_number,
                       changed_at, created_at)
                    VALUES (%(id)s, %(merchant)s, %(host)s, 'checkout', %(state)s,
                            %(label)s, 1, %(changed)s, %(now)s)
                    """,
                    {
                        "id": row_id,
                        "merchant": setup.shop.merchant_id,
                        "host": host,
                        "state": HostState.ENDED,
                        "label": "to-" + letter * 26,
                        "changed": changed_at,
                        "now": now,
                    },
                )
        async with await connect(setup.url) as conn:
            named = await host_named(conn, host)
        assert named is not None
        assert named.id == LOW

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))
