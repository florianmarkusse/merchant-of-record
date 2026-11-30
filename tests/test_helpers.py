"""The suite's own helpers the fuzzers rely on: the lock check, and a database
that starts the same before every test and example."""

import asyncio

import psycopg

from mor.db.connect import connect
from mor.db.fetch import one_value
from tests.helpers import ADMIN_URL, advisory_locks_held, empty_tables


async def _sequences_used(database_url: str) -> int:
    async with await connect(database_url) as conn:
        return await one_value(
            conn,
            "SELECT count(*) FROM pg_sequences"
            " WHERE schemaname IN ('public', 'fake_vendor')"
            " AND last_value IS NOT NULL",
            None,
            int,
        )


def test_emptying_the_database_restarts_every_sequence(database_url: str) -> None:
    """Those a column owns, and `fake_id`, which no column does."""

    async def body() -> None:
        async with await connect(database_url) as conn:
            await conn.execute(
                "SELECT nextval(format('%%I.%%I', schemaname, sequencename))"
                " FROM pg_sequences"
                " WHERE schemaname IN ('public', 'fake_vendor')"
                " ORDER BY schemaname, sequencename",
                {},
            )
            await conn.commit()
        assert await _sequences_used(database_url) > 1
        await empty_tables(database_url)
        assert await _sequences_used(database_url) == 0

    asyncio.run(body())


def test_a_lock_held_in_another_database_is_not_counted(database_url: str) -> None:
    """Once counted the whole cluster: a lock the sandbox's worker held in
    its own database failed the soak's probe fuzzer."""

    async def body() -> None:
        async with await psycopg.AsyncConnection.connect(
            ADMIN_URL, autocommit=True
        ) as other:
            await other.execute("SELECT pg_advisory_lock(42)")
            assert await advisory_locks_held(database_url) == 0
        async with await psycopg.AsyncConnection.connect(
            database_url, autocommit=True
        ) as same:
            await same.execute("SELECT pg_advisory_lock(42)")
            assert await advisory_locks_held(database_url) == 1

    asyncio.run(body())
