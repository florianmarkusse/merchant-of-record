"""How a fake vendor opens its own connection: on the schema `fake_vendor`,
which stands for the vendor's side (design-architecture.md §6)."""

import postgresql_kit.connection
import psycopg
from psycopg.rows import TupleRow


type FakeConnection = psycopg.AsyncConnection[TupleRow]

FAKE_OPTIONS = "-c search_path=fake_vendor"


async def connect(database_url: str) -> FakeConnection:
    """The fakes' `Connect`, passed down from the entry point. A parallel
    fuzzer hands them its scheduler's, with the same options
    (`tests/concurrent/run.py`)."""
    return await postgresql_kit.connection.connect(
        database_url, extra_options=FAKE_OPTIONS
    )
