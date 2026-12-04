"""The replay check's trace (the conventions' fuzzing.md, Replay Check;
`deploy/soak.toml`, `replay_targets`).

The soak runs each flow fuzzer twice on one seed, in two processes that hash
strings differently. Each run writes a trace: what Hypothesis drew and each
step's name and arguments, as it prints them itself at its debug verbosity,
and after every step a digest of every table. Different traces mean that
something other than the draws decided a step or a stored value: the wall
clock, a random value or a set's order. Row order is the row-order check's
(`tests/row_order/`), which proves it.

Off unless `REPLAY_TRACE` names the file to append to."""

import os
import re
from dataclasses import dataclass
from pathlib import Path

from hypothesis import settings
from hypothesis.reporting import with_reporter
from hypothesis.stateful import RuleBasedStateMachine, run_state_machine_as_test
from psycopg.rows import class_row

from mor.db.connect import Connection, connect, transaction


TRACE_ENV = "REPLAY_TRACE"


@dataclass(frozen=True, kw_only=True)
class TableDigest:
    table_name: str
    row_count: int
    digest: str


def _write(line: str) -> None:
    with Path(os.environ[TRACE_ENV]).open("a", encoding="utf-8") as trace:
        trace.write(line + "\n")


def _report(message: object) -> None:
    """What Hypothesis prints, less its engine's summary of each example: that
    repeats the draws and prints its own hashes and addresses, which differ
    per process."""
    text = str(message)
    if re.match(r"\d+ choices -> ", text) is None:
        _write(text)


def run_machine(
    machine: type[RuleBasedStateMachine], machine_settings: settings
) -> None:
    """Every flow fuzzer runs through here."""
    if TRACE_ENV not in os.environ:
        run_state_machine_as_test(machine, settings=machine_settings)
        return
    with with_reporter(_report):
        run_state_machine_as_test(machine, settings=machine_settings)


async def make_digest_view(database_url: str) -> None:
    """`test_support.table_digest`: a row per table that has rows, ours and
    the fakes'. The server lists them, so a new one needs no name here. Once,
    after the migrations. The rows are sorted as text: which comes first in
    the table says nothing."""
    async with await connect(database_url) as conn, transaction(conn):
        await conn.execute(
            """
            DO $$
            DECLARE
              branches text;
            BEGIN
              SELECT string_agg(
                  format(
                    'SELECT %L AS table_name, count(*) AS row_count,'
                    ' md5(string_agg(whole_row::text, E''\\n'''
                    ' ORDER BY whole_row::text)) AS digest'
                    ' FROM %I.%I AS whole_row HAVING count(*) > 0',
                    schemaname || '.' || tablename, schemaname, tablename
                  ),
                  ' UNION ALL ' ORDER BY schemaname, tablename
                )
                INTO branches
              FROM pg_tables
              WHERE schemaname IN ('public', 'fake_vendor')
                AND tablename <> 'schema_migration';
              EXECUTE 'CREATE VIEW test_support.table_digest AS ' || branches;
            END $$
            """
        )


async def table_digests(conn: Connection) -> list[TableDigest]:
    cur = await conn.cursor(row_factory=class_row(TableDigest)).execute(
        "SELECT table_name, row_count, digest FROM test_support.table_digest"
        " ORDER BY table_name, row_count, digest",
        prepare=True,
    )
    return await cur.fetchall()


async def trace_state(conn: Connection) -> None:
    """Every fuzzer calls it after each step and after its drain. A line per
    table, so the first line that differs names the table."""
    if TRACE_ENV not in os.environ:
        return
    for table in await table_digests(conn):
        _write(f"table {table.table_name}: {table.row_count} rows, {table.digest}")
