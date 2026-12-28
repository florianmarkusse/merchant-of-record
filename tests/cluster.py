"""The checkout's own PostgreSQL cluster, which both test suites run on
(~/Desktop/conventions/postgresql.md, Test Cluster). Never the system one:
a parallel run pauses backends with signals, so they must be our processes,
and the soak's checkout runs beside this one.

Its data is in RAM, or in the git-ignored `.pgtest/` when RAM is short; it
answers only on a Unix socket in a short folder under `$XDG_RUNTIME_DIR` (a
socket's path is at most 107 bytes). It runs while a process is inside
`running`: the last to leave stops it and deletes its data.

    uv run python -m tests.cluster    # print the server's version
"""

import hashlib
import os
import re
import signal
import sys
from collections.abc import Generator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, NewType

import psycopg
import pytest
from postgresql_kit import test_cluster
from postgresql_kit.rows_sync import fetch_all
from psycopg.rows import TupleRow


CHECKOUT = Path(__file__).resolve().parent.parent
DATA = CHECKOUT / ".pgtest"
SOCKETS = test_cluster.socket_dir(CHECKOUT, Path(os.environ["XDG_RUNTIME_DIR"]))

# The terminal's file descriptor, kept by each suite's `pytest_configure`.
TERMINAL = pytest.StashKey[int]()

# This process's name under pytest-xdist, empty in a single-process run.
WORKER = os.environ.get("PYTEST_XDIST_WORKER", "")

DatabaseName = NewType("DatabaseName", str)

type TestDatabase = Literal["mor_test", "mor_test_migrations", "mor_smoke"]


def worker_db(base: TestDatabase, worker: str) -> DatabaseName:
    """Per-worker database name under pytest-xdist, or `base` in a
    single-process run."""
    if not worker:
        return DatabaseName(base)
    assert re.fullmatch(r"[A-Za-z0-9_]+", worker), f"invalid worker id: {worker!r}"
    return DatabaseName(f"{base}_{worker}")


def url(database: DatabaseName) -> str:
    return f"postgresql:///{database}?host={SOCKETS}"


ADMIN_URL = f"postgresql:///postgres?host={SOCKETS}"


def connect_sync(database_url: str) -> psycopg.Connection[TupleRow]:
    """A blocking connection to the test cluster, for its setup and the checks
    that read the schema: autocommit, and it may write. An async test takes
    `mor.db.connect.connect`, or `postgresql_kit.connection.connect` where a
    database has none of our enums."""
    return psycopg.connect(database_url, autocommit=True)


# The databases a run drops and recreates: two runs in one checkout would
# empty each other's tables, so each suite's run holds its key on the
# cluster's `postgres` database.
type RunLock = Literal[7_201_100_101, 7_201_100_102]
SUITE_LOCK_BASE: RunLock = 7_201_100_101  # mor_test, mor_test_migrations
SMOKE_LOCK_BASE: RunLock = 7_201_100_102  # mor_smoke


def worker_lock(base_lock: RunLock, db_name: DatabaseName, worker: str) -> int:
    """Session advisory lock key for `db_name`: `base_lock` in a single-process
    run, or a deterministic positive 56-bit key derived from `db_name` under
    pytest-xdist so workers run concurrently without colliding."""
    if not worker:
        return base_lock
    return int.from_bytes(hashlib.sha256(db_name.encode()).digest()[:7], "big")


TEST_DB = worker_db("mor_test", WORKER)
SCRATCH_DB = worker_db("mor_test_migrations", WORKER)
SMOKE_DB = worker_db("mor_smoke", WORKER)
SUITE_LOCK: int = worker_lock(SUITE_LOCK_BASE, TEST_DB, WORKER)
SMOKE_LOCK: int = worker_lock(SMOKE_LOCK_BASE, SMOKE_DB, WORKER)


def _stopped_children(postmaster: int) -> list[int]:
    """Child PIDs of `postmaster` currently in stopped (`T`) state."""
    stopped: list[int] = []
    for process in sorted(Path("/proc").glob("[0-9]*")):
        try:
            stat = (process / "stat").read_text()
        except FileNotFoundError, ProcessLookupError:
            continue
        # "pid (name) state parent …": the name may hold spaces and brackets.
        state, parent = stat.rsplit(")", 1)[1].split()[:2]
        if state == "T" and int(parent) == postmaster:
            stopped.append(int(process.name))
    return stopped


@dataclass(frozen=True)
class _BackendPid:
    pid: int


def resume_paused_backends(
    conn: psycopg.Connection[TupleRow], databases: tuple[DatabaseName, ...]
) -> list[int]:
    """A backend a crashed run left paused keeps its locks. Once we hold this
    worker's run lock, resume every stopped child of the cluster's postmaster
    connected to one of `databases`, leaving other workers' databases untouched.
    A resumed backend whose client is gone exits by itself."""
    if not databases:
        return []
    pid_file = test_cluster.data_folder(conn) / "postmaster.pid"
    postmaster = int(pid_file.read_text().split("\n", 1)[0])
    stopped = set(_stopped_children(postmaster))
    if not stopped:
        return []
    rows = fetch_all(
        conn,
        "SELECT DISTINCT pid FROM pg_stat_activity"
        " WHERE datname = ANY(%(databases)s) ORDER BY pid",
        {"databases": list(databases)},
        _BackendPid,
    )
    resumed: list[int] = []
    for row in rows:
        if row.pid in stopped:
            try:
                os.kill(row.pid, signal.SIGCONT)
            except ProcessLookupError:
                continue
            resumed.append(row.pid)
    return resumed


def running() -> AbstractContextManager[test_cluster.Started]:
    """The checkout's cluster, for as long as this process uses it. PostgreSQL
    reports no deadlock: the scheduler does (`fuzz_check.postgresql_scheduler`)."""
    return test_cluster.running(
        DATA,
        SOCKETS,
        test_cluster.binary_dir(),
        ram=test_cluster.ram_folder(CHECKOUT),
        scheduler_reports_deadlocks=True,
    )


def _say(terminal: int, message: str) -> None:
    os.write(terminal, f"{message}\n".encode())


@contextmanager
def only_run(
    key: int, terminal: int, *, databases: tuple[DatabaseName, ...]
) -> Generator[None]:
    """The cluster, running, and this worker's run lock held on it; while
    another run has the lock, wait and say so on `terminal`. Once held, resume
    any backend a crashed run left paused on `databases`. A session lock: a run
    that dies frees it with its connection."""
    with running() as started:
        if started.is_new:
            _say(terminal, f"PostgreSQL test cluster {started.why}")
        with connect_sync(ADMIN_URL) as conn:
            if not test_cluster.try_run_lock(conn, key):
                _say(
                    terminal,
                    "another run in this checkout is using the test database: waiting",
                )
                test_cluster.acquire_run_lock(conn, key)
            resume_paused_backends(conn, databases)
            yield


if __name__ == "__main__":
    with running() as started:
        if started.is_new:
            print(f"PostgreSQL test cluster {started.why}", file=sys.stderr)
        with connect_sync(ADMIN_URL) as server:
            print(server.info.parameter_status("server_version"))
