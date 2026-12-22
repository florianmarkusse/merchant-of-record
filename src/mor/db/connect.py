import postgresql_kit.connection
import psycopg
from postgresql_kit.connection import Connect
from psycopg.rows import TupleRow

from mor.db.enums import register_enums
from mor.db.numeric import WholeNumericLoader


type Connection = psycopg.AsyncConnection[TupleRow]


async def connect(
    database_url: str,
    *,
    open_connection: Connect = postgresql_kit.connection.connect,
) -> Connection:
    """A connection of ours: the shared kit's, read-only outside
    `postgresql_kit.connection.transaction` and in UTC, that reads our enums
    and whole numerics. A parallel fuzzer hands in its scheduler's
    `open_connection` (`tests/concurrent/test_probe_runs.py`)."""
    conn = await open_connection(database_url)
    await register_enums(conn)
    conn.adapters.register_loader("numeric", WholeNumericLoader)
    return conn
