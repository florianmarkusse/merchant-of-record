"""The suite's own helpers the fuzzers rely on: the lock check, and a database
that starts the same before every test and example."""

import asyncio
import os
import signal
from pathlib import Path

import postgresql_kit.rows_sync
import psycopg
from postgresql_kit.connection import transaction
from postgresql_kit.rows import one_value

from mor.db.connect import connect
from tests.cluster import (
    ADMIN_URL,
    SCRATCH_DB,
    SUITE_LOCK,
    SUITE_LOCK_BASE,
    TEST_DB,
    resume_paused_backends,
    worker_db,
    worker_lock,
)
from tests.helpers import advisory_locks_held, empty_tables


async def _sequences_used(database_url: str) -> int:
    async with await connect(database_url) as conn:
        return await one_value(
            conn,
            "SELECT count(*) FROM pg_sequences"
            " WHERE schemaname IN ('public', 'fake_vendor')"
            " AND last_value IS NOT NULL",
            {},
            int,
        )


def test_emptying_the_database_restarts_every_sequence(database_url: str) -> None:
    """Those a column owns, and `fake_id`, which no column does."""

    async def body() -> None:
        async with await connect(database_url) as conn, transaction(conn):
            await conn.execute(
                "SELECT nextval(format('%%I.%%I', schemaname, sequencename))"
                " FROM pg_sequences"
                " WHERE schemaname IN ('public', 'fake_vendor')"
                " ORDER BY schemaname, sequencename",
                {},
            )
        assert await _sequences_used(database_url) > 1
        await empty_tables(database_url)
        assert await _sequences_used(database_url) == 0

    asyncio.run(body())


def test_a_lock_held_in_another_database_is_not_counted(database_url: str) -> None:
    """Such as the run's own (`tests.cluster.only_run`)."""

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


def test_worker_db_and_lock_isolate_xdist_workers() -> None:
    """Single-process runs keep the base names and lock; xdist workers each
    get their own database names and distinct positive advisory lock keys."""
    assert worker_db("mor_test", worker="") == "mor_test"
    assert worker_db("mor_test_migrations", worker="") == "mor_test_migrations"
    serial_db = worker_db("mor_test", worker="")
    assert worker_lock(SUITE_LOCK_BASE, serial_db, worker="") == SUITE_LOCK_BASE

    gw0_db = worker_db("mor_test", worker="gw0")
    gw1_db = worker_db("mor_test", worker="gw1")
    assert gw0_db == "mor_test_gw0"
    assert gw1_db == "mor_test_gw1"
    assert worker_db("mor_test_migrations", worker="gw0") == "mor_test_migrations_gw0"

    gw0_lock = worker_lock(SUITE_LOCK_BASE, gw0_db, worker="gw0")
    gw1_lock = worker_lock(SUITE_LOCK_BASE, gw1_db, worker="gw1")
    assert gw0_lock != SUITE_LOCK_BASE
    assert gw1_lock != SUITE_LOCK_BASE
    assert gw0_lock != gw1_lock
    assert 0 < gw0_lock < 2**63
    assert 0 < gw1_lock < 2**63

    active = os.environ.get("PYTEST_XDIST_WORKER", "")
    if active:
        assert TEST_DB == f"mor_test_{active}"
        assert SCRATCH_DB == f"mor_test_migrations_{active}"
        assert SUITE_LOCK != SUITE_LOCK_BASE
    else:
        assert TEST_DB == "mor_test"
        assert SCRATCH_DB == "mor_test_migrations"
        assert SUITE_LOCK == SUITE_LOCK_BASE


def _proc_state(pid: int) -> str:
    stat = Path(f"/proc/{pid}/stat").read_text()
    return stat.rsplit(")", 1)[1].split()[0]


def _wait_for_state(pid: int, want: str) -> None:
    for _ in range(100_000):
        if _proc_state(pid) == want:
            return
    raise AssertionError(f"pid {pid} did not reach state {want!r}")


def test_resume_paused_backends_only_resumes_target_database(
    database_url: str, scratch_database_url: str
) -> None:
    """Crashed-backend cleanup after acquiring the run lock resumes paused
    backends on this worker's database and leaves other databases paused."""
    with (
        psycopg.connect(ADMIN_URL, autocommit=True) as admin,
        psycopg.connect(database_url, autocommit=True) as target,
        psycopg.connect(scratch_database_url, autocommit=True) as other,
    ):
        target_pid = postgresql_kit.rows_sync.one_value(
            target, "SELECT pg_backend_pid()", {}, int
        )
        other_pid = postgresql_kit.rows_sync.one_value(
            other, "SELECT pg_backend_pid()", {}, int
        )
        try:
            os.kill(target_pid, signal.SIGSTOP)
            os.kill(other_pid, signal.SIGSTOP)
            _wait_for_state(target_pid, "T")
            _wait_for_state(other_pid, "T")

            resumed = resume_paused_backends(admin, (TEST_DB,))
            assert resumed == [target_pid]
            assert _proc_state(other_pid) == "T"
        finally:
            os.kill(target_pid, signal.SIGCONT)
            os.kill(other_pid, signal.SIGCONT)
