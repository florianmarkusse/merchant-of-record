import asyncio
import random
import uuid
from datetime import UTC, datetime

import psycopg
import pytest
from postgresql_kit.connection import transaction

from mor.audit import Actor, ActorKind
from mor.db.connect import Connection, connect
from mor.ids import (
    ActorId,
    CarrierCode,
    CountryCode,
    JournalEntryId,
    JournalKey,
    MerchantId,
    PspAccountId,
)
from mor.ledger.account import (
    Account,
    MerchantPayable,
    PspClearing,
    PspFeeCollected,
    RevenueMorMargin,
    ShippingPayable,
    TaxPayable,
)
from mor.ledger.entry import JournalEntry, build_entry, credit, debit
from mor.ledger.store import (
    AlreadyRecorded,
    IdempotencyKeyReused,
    Recorded,
    balance,
    record_entry,
)
from mor.money.amount import Money
from mor.money.currency import Currency
from tests.races import second_waits


NOW = datetime(2026, 11, 16, 9, 30, tzinfo=UTC)
SYSTEM = Actor(ActorKind.SYSTEM, ActorId("test"))

CLEARING = PspClearing(PspAccountId(uuid.UUID(int=1)))
GST_SG = TaxPayable(CountryCode("SG"))
SHIPPING = ShippingPayable(CarrierCode("fake_carrier"))
MERCHANT_1 = MerchantPayable(MerchantId(uuid.UUID(int=2)))
MERCHANT_2 = MerchantPayable(MerchantId(uuid.UUID(int=3)))
PSP_FEE = PspFeeCollected()
MARGIN = RevenueMorMargin()


def _sgd(amount_minor: int) -> Money:
    return Money(amount_minor, Currency.SGD)


def _capture(
    key: str, rng: random.Random, merchant_account: Account = MERCHANT_1
) -> JournalEntry:
    """A synthetic SGD capture shaped like design-architecture.md §9: goods
    SGD 100.00 to the merchant, fee and margin on top, shipping, 9% GST."""
    return build_entry(
        idempotency_key=JournalKey(key),
        description="capture",
        effective_at=NOW,
        actor=SYSTEM,
        lines=[
            debit(CLEARING, _sgd(13_386)),
            credit(merchant_account, _sgd(10_000)),
            credit(PSP_FEE, _sgd(340)),
            credit(MARGIN, _sgd(500)),
            credit(SHIPPING, _sgd(1_440)),
            credit(GST_SG, _sgd(1_106)),
        ],
        now=NOW,
        rng=rng,
    )


async def _record_and_commit(url: str, entry: JournalEntry) -> object:
    async with await connect(url) as conn, transaction(conn):
        result = await record_entry(conn, entry)
    return result


async def _balance(url: str, account: Account) -> Money:
    async with await connect(url) as conn:
        return await balance(conn, account, Currency.SGD)


async def _execute_and_commit(url: str, *statements: bytes) -> None:
    async with await connect(url) as conn, transaction(conn):
        for statement in statements:
            await conn.execute(statement)


def test_recorded_entry_shows_in_each_accounts_balance(
    database_url: str, rng: random.Random
) -> None:
    entry = _capture("capture-1", rng)

    result = asyncio.run(_record_and_commit(database_url, entry))

    assert result == Recorded(entry.id)
    assert asyncio.run(_balance(database_url, CLEARING)) == _sgd(13_386)
    assert asyncio.run(_balance(database_url, MERCHANT_1)) == _sgd(-10_000)
    assert asyncio.run(_balance(database_url, GST_SG)) == _sgd(-1_106)


def test_scope_keeps_merchants_apart(database_url: str, rng: random.Random) -> None:
    asyncio.run(_record_and_commit(database_url, _capture("c-1", rng, MERCHANT_1)))
    asyncio.run(_record_and_commit(database_url, _capture("c-2", rng, MERCHANT_1)))
    asyncio.run(_record_and_commit(database_url, _capture("c-3", rng, MERCHANT_2)))

    assert asyncio.run(_balance(database_url, MERCHANT_1)) == _sgd(-20_000)
    assert asyncio.run(_balance(database_url, MERCHANT_2)) == _sgd(-10_000)
    assert asyncio.run(_balance(database_url, CLEARING)) == _sgd(3 * 13_386)


def test_account_without_lines_has_zero_balance(database_url: str) -> None:
    assert asyncio.run(_balance(database_url, MARGIN)) == _sgd(0)


def test_same_entry_recorded_twice_counts_once(
    database_url: str, rng: random.Random
) -> None:
    first = _capture("capture-1", rng)
    # A retry builds the entry again: a new id, the same key and content.
    retry = _capture("capture-1", rng)

    asyncio.run(_record_and_commit(database_url, first))
    result = asyncio.run(_record_and_commit(database_url, retry))

    assert result == AlreadyRecorded(first.id)
    assert asyncio.run(_balance(database_url, CLEARING)) == _sgd(13_386)


def test_same_key_for_different_content_is_a_bug(
    database_url: str, rng: random.Random
) -> None:
    asyncio.run(
        _record_and_commit(database_url, _capture("capture-1", rng, MERCHANT_1))
    )

    with pytest.raises(IdempotencyKeyReused):
        asyncio.run(
            _record_and_commit(database_url, _capture("capture-1", rng, MERCHANT_2))
        )
    assert asyncio.run(_balance(database_url, MERCHANT_2)) == _sgd(0)


def test_same_key_from_two_connections_at_once_records_once(
    database_url: str,
    rng: random.Random,
) -> None:
    # The second insert waits on the unique key until the first commits, then
    # finds it: no check-then-insert window.
    first = _capture("capture-1", rng)
    second = _capture("capture-1", rng)
    results: list[object] = []

    async def record(conn: Connection, entry: JournalEntry) -> None:
        results.append(await record_entry(conn, entry))

    asyncio.run(
        second_waits(
            database_url,
            lambda one: record(one, first),
            lambda two: record(two, second),
        )
    )

    assert results == [Recorded(first.id), AlreadyRecorded(first.id)]
    assert asyncio.run(_balance(database_url, CLEARING)) == _sgd(13_386)


def _raw_entry_sql(entry_id: JournalEntryId, line_count: int) -> bytes:
    return (
        "INSERT INTO journal_entry (id, idempotency_key, description,"
        " effective_at, recorded_at, actor_kind, actor_id, line_count)"
        f" VALUES ('{entry_id}', 'raw-{entry_id}', 'raw', '{NOW}', '{NOW}',"
        f" 'system', 'test', {line_count})"
    ).encode()


def _raw_line_sql(entry_id: JournalEntryId, line_no: int, amount: int) -> bytes:
    return (
        "INSERT INTO journal_line (entry_id, line_no, account_kind,"
        " account_scope, amount_minor, currency)"
        f" VALUES ('{entry_id}', {line_no}, 'psp_clearing', '', {amount}, 'SGD')"
    ).encode()


def test_database_refuses_an_unbalanced_entry_at_commit(database_url: str) -> None:
    # Bypassing build_entry, as a buggy code path or a hand-written fix would.
    entry_id = JournalEntryId(uuid.UUID(int=4))
    with pytest.raises(psycopg.errors.RaiseException, match="does not balance"):
        asyncio.run(
            _execute_and_commit(
                database_url,
                _raw_entry_sql(entry_id, 2),
                _raw_line_sql(entry_id, 1, 500),
                _raw_line_sql(entry_id, 2, -499),
            )
        )
    assert asyncio.run(_balance(database_url, CLEARING)) == _sgd(0)


def test_database_refuses_an_entry_without_lines_at_commit(
    database_url: str,
) -> None:
    with pytest.raises(psycopg.errors.RaiseException, match="has 0 lines, not 2"):
        asyncio.run(
            _execute_and_commit(
                database_url, _raw_entry_sql(JournalEntryId(uuid.UUID(int=5)), 2)
            )
        )


def test_database_refuses_an_entry_with_fewer_lines_than_it_names(
    database_url: str,
) -> None:
    entry_id = JournalEntryId(uuid.UUID(int=6))
    with pytest.raises(psycopg.errors.RaiseException, match="has 2 lines, not 3"):
        asyncio.run(
            _execute_and_commit(
                database_url,
                _raw_entry_sql(entry_id, 3),
                _raw_line_sql(entry_id, 1, 500),
                _raw_line_sql(entry_id, 2, -500),
            )
        )


def test_database_refuses_balanced_lines_added_to_a_committed_entry(
    database_url: str, rng: random.Random
) -> None:
    entry = _capture("capture-1", rng)
    asyncio.run(_record_and_commit(database_url, entry))

    with pytest.raises(psycopg.errors.RaiseException, match="has 8 lines, not 6"):
        asyncio.run(
            _execute_and_commit(
                database_url,
                _raw_line_sql(entry.id, 7, 500),
                _raw_line_sql(entry.id, 8, -500),
            )
        )


def test_database_refuses_changing_or_deleting_recorded_entries(
    database_url: str,
    rng: random.Random,
) -> None:
    asyncio.run(_record_and_commit(database_url, _capture("capture-1", rng)))

    for statement in [
        b"UPDATE journal_line SET amount_minor = amount_minor * 2",
        b"DELETE FROM journal_line",
        b"UPDATE journal_entry SET description = 'edited'",
        b"DELETE FROM journal_entry",
    ]:
        with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
            asyncio.run(_execute_and_commit(database_url, statement))

    assert asyncio.run(_balance(database_url, CLEARING)) == _sgd(13_386)


def test_same_key_with_another_description_is_a_bug(
    database_url: str, rng: random.Random
) -> None:
    first = _capture("capture-1", rng)
    asyncio.run(_record_and_commit(database_url, first))
    other = build_entry(
        idempotency_key=JournalKey("capture-1"),
        description="another capture",
        effective_at=NOW,
        actor=SYSTEM,
        lines=list(first.lines),
        now=NOW,
        rng=rng,
    )

    with pytest.raises(IdempotencyKeyReused):
        asyncio.run(_record_and_commit(database_url, other))
