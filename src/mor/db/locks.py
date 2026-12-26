"""Session advisory locks that wait (`postgresql.md`, Locks): work that spans commits,
such as a vendor call between two transactions, holds one, and the connection's death
frees it."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from mor.db.connect import Connection


@asynccontextmanager
async def advisory_lock(conn: Connection, name: str) -> AsyncGenerator[None]:
    """Waits for the lock, outside any transaction, and holds it to the end of the
    block. The key is hashed as the worker's are (`messaging_kit.postgresql_sql`), so
    the name of an aggregate's lock there is the same lock here."""
    await conn.execute(
        "SELECT pg_advisory_lock(hashtextextended(%(name)s, 0)) AS locked",
        {"name": name},
    )
    try:
        yield
    finally:
        await conn.execute(
            "SELECT pg_advisory_unlock(hashtextextended(%(name)s, 0)) AS unlocked",
            {"name": name},
        )
