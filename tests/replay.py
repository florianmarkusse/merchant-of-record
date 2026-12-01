"""The replay check's trace (the conventions' fuzzing.md, Replay Check;
`deploy/soak.sh`, REPLAY_TARGETS).

The soak runs each flow fuzzer twice on one seed, in two processes that hash
strings differently, the second with other query plans. Each run writes a
trace: what Hypothesis drew and each step's name and arguments, as it prints
them itself at its debug verbosity, and after every step a digest of every
table. Different traces mean that something other than the draws decided a
step or a stored value: the wall clock, a random value, a set's order or a row
order nobody fixed.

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
# Set on the second run.
OTHER_PLANS_ENV = "REPLAY_OTHER_PLANS"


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


async def use_other_plans(database_url: str) -> None:
    """In the check's second run, for every connection opened after this: no
    index and no hash, so a query without `ORDER BY`, or one with ties left,
    returns its rows in another order. PostgreSQL cannot reverse them, as
    SQLite can. The settings go with the database, recreated by every run."""
    if OTHER_PLANS_ENV not in os.environ:
        return
    async with await connect(database_url) as conn, transaction(conn):
        await conn.execute(
            """
            DO $$
            DECLARE
              setting text;
            BEGIN
              FOREACH setting IN ARRAY ARRAY[
                'enable_indexscan', 'enable_indexonlyscan', 'enable_bitmapscan',
                'enable_hashjoin', 'enable_hashagg'
              ]
              LOOP
                EXECUTE format(
                  'ALTER DATABASE %I SET %I = off', current_database(), setting
                );
              END LOOP;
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
