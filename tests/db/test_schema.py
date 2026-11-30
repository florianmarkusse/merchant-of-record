"""The migrated schema keeps the Storage rules of the shared conventions: no
column default reads the clock, and every timestamp column is `timestamptz`.
The closed sets are in `test_enums.py`. The fakes' schema is held to the same
rules."""

import asyncio
import re
from dataclasses import dataclass

from psycopg.rows import class_row

from mor.db.connect import connect


# Every way a default can read the clock, as PostgreSQL prints it back.
# `'now'::text::timestamptz` reads it on every insert; `uuidv7()` carries it.
READS_THE_CLOCK = re.compile(
    r"\bnow\(|\bclock_timestamp\(|\b(statement|transaction)_timestamp\("
    r"|\btimeofday\(|\bCURRENT_(TIMESTAMP|TIME|DATE)\b"
    r"|\bLOCAL(TIME|TIMESTAMP)\b|'(now|today|tomorrow|yesterday)'|\buuidv7\(",
    re.IGNORECASE,
)


@dataclass(frozen=True, kw_only=True)
class _Column:
    table_schema: str
    table_name: str
    column_name: str
    data_type: str
    column_default: str | None


def _columns(database_url: str) -> list[_Column]:
    async def body() -> list[_Column]:
        async with await connect(database_url) as conn:
            cur = await conn.cursor(row_factory=class_row(_Column)).execute(
                """
                SELECT table_schema, table_name, column_name, data_type,
                       column_default
                FROM information_schema.columns
                WHERE table_schema IN ('public', 'fake_vendor')
                ORDER BY table_schema, table_name, column_name
                """
            )
            return await cur.fetchall()

    columns = asyncio.run(body())
    assert columns, "no columns found"
    return columns


def test_no_column_default_reads_the_clock(database_url: str) -> None:
    found: list[str] = []
    for column in _columns(database_url):
        if column.column_default is None:
            continue
        if READS_THE_CLOCK.search(column.column_default):
            found.append(
                f"{column.table_schema}.{column.table_name}.{column.column_name}:"
                f" {column.column_default}"
            )
    assert found == [], "the insert passes the time, never a default"


def test_every_timestamp_column_has_a_time_zone(database_url: str) -> None:
    found: list[str] = []
    for column in _columns(database_url):
        if column.data_type == "timestamp without time zone":
            found.append(
                f"{column.table_schema}.{column.table_name}.{column.column_name}"
            )
    assert found == [], "these must be timestamptz"
