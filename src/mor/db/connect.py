from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import psycopg
from psycopg.pq import TransactionStatus
from psycopg.rows import TupleRow

from mor.db.enums import register_enums
from mor.db.numeric import WholeNumericLoader


type Connection = psycopg.AsyncConnection[TupleRow]

# Every connection of ours, and the fakes', reads moments in UTC.
SESSION_OPTIONS = "-c TimeZone=UTC"
# Outside `transaction` a statement is its own transaction, and a read-only
# one: the server refuses a write there, and a row lock, which would be gone
# as soon as it was taken.
READ_ONLY_OPTIONS = f"{SESSION_OPTIONS} -c default_transaction_read_only=on"


async def open_connection(database_url: str, options: str) -> Connection:
    """Autocommit, so nothing begins or commits but `transaction`, which
    begins `READ WRITE` whatever the session's default."""
    conn = await psycopg.AsyncConnection.connect(
        database_url, autocommit=True, options=options
    )
    await conn.set_read_only(False)
    return conn


async def connect(database_url: str) -> Connection:
    """A connection of ours. Session advisory locks are taken outside any
    transaction. Reads need none either: each statement sees its own
    snapshot, as it does inside one (`READ COMMITTED`).

    The session's time zone is UTC, whatever the server's: a `timestamptz`
    is stored as an absolute moment, but read back in the session's zone,
    and every moment inside the process is UTC (`mor.dates`)."""
    conn = await open_connection(database_url, READ_ONLY_OPTIONS)
    await register_enums(conn)
    conn.adapters.register_loader("numeric", WholeNumericLoader)
    return conn


@asynccontextmanager
async def transaction(
    conn: Connection,
) -> AsyncGenerator[psycopg.AsyncTransaction]:
    """The only place that begins, commits or rolls back. It commits at the
    end of the block, a `return` out of it included; an exception rolls
    back. Whoever knows what belongs together opens it, never across an
    outside call.

    A refusal after a write rolls back with `tx.force_rollback = True`.
    Not with `raise psycopg.Rollback()`: pyright takes that to leave the
    function, so it drops the refused case after the block and leaves the
    code for it unchecked."""
    if not conn.autocommit:
        raise AssertionError("a transaction needs an autocommit connection")
    if conn.info.transaction_status != TransactionStatus.IDLE:
        # Inside another, psycopg would make it a savepoint: its end would
        # commit nothing.
        raise AssertionError("a transaction inside another, or a broken connection")
    async with conn.transaction() as tx:
        yield tx
