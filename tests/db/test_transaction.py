"""Where a transaction begins and ends: only in `transaction`, and what it
leaves behind. Outside one, a write or a row lock is refused, so a caller
that forgot it fails instead of committing statement by statement."""

import asyncio
import random
from datetime import UTC, datetime

import psycopg
import pytest
from postgresql_kit.connection import transaction

from mor.audit import Actor, ActorKind
from mor.db.connect import connect
from mor.ids import ActorId
from mor.probe.flow import start_probe
from tests.helpers import count_rows


ACTOR = Actor(ActorKind.SYSTEM, ActorId("test"))
NOW = datetime(2026, 12, 1, 9, 30, tzinfo=UTC)
PROBES = "SELECT count(*) FROM probe"


def test_a_write_outside_a_transaction_is_refused(
    database_url: str, rng: random.Random
) -> None:
    async def body() -> None:
        async with await connect(database_url) as conn:
            with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
                await start_probe(conn, ACTOR, NOW, rng)
        assert await count_rows(database_url, PROBES) == 0

    asyncio.run(body())


def test_a_row_lock_outside_a_transaction_is_refused(database_url: str) -> None:
    async def body() -> None:
        async with await connect(database_url) as conn:
            with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
                await conn.execute("SELECT id FROM probe FOR UPDATE")

    asyncio.run(body())


def test_a_return_out_of_a_transaction_commits_it(
    database_url: str, rng: random.Random
) -> None:
    async def step() -> None:
        async with await connect(database_url) as conn, transaction(conn):
            await start_probe(conn, ACTOR, NOW, rng)
            return

    async def body() -> None:
        await step()
        assert await count_rows(database_url, PROBES) == 1

    asyncio.run(body())


def test_a_forced_rollback_keeps_nothing_and_goes_on(
    database_url: str, rng: random.Random
) -> None:
    async def body() -> None:
        async with await connect(database_url) as conn:
            async with transaction(conn) as tx:
                await start_probe(conn, ACTOR, NOW, rng)
                tx.force_rollback = True
            # The connection is fit for the next transaction.
            async with transaction(conn):
                await start_probe(conn, ACTOR, NOW, rng)
        assert await count_rows(database_url, PROBES) == 1

    asyncio.run(body())


def test_a_transaction_inside_another_is_refused_and_neither_commits(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body() -> None:
        async with await connect(database_url) as conn:
            with pytest.raises(RuntimeError, match="inside another"):
                async with transaction(conn):
                    await start_probe(conn, ACTOR, NOW, rng)
                    async with transaction(conn):
                        await start_probe(conn, ACTOR, NOW, rng)
        assert await count_rows(database_url, PROBES) == 0

    asyncio.run(body())
