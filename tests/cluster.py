"""The checkout's own PostgreSQL cluster, which both test suites run on
(~/Desktop/conventions/postgresql.md, Test Cluster). Never the system one:
a parallel run pauses backends with signals, so they must be our processes,
and the soak's checkout runs beside this one.

Its data is in the git-ignored `.pgtest/`; it answers only on a Unix socket
in a short folder under `$XDG_RUNTIME_DIR` (a socket's path is at most 107
bytes). It keeps running between runs, and a reboot stops it.

    uv run python -m tests.cluster    # start it, print the server's version
    "$(pg_config --bindir)"/pg_ctl stop -D .pgtest
"""

import hashlib
import os
import re
import signal
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, NewType

import conventions_core.process_lock
import psycopg
import pytest
from _pytest.capture import CaptureManager
from postgresql_kit import test_cluster
from postgresql_kit.rows_sync import fetch_all
from psycopg.rows import TupleRow


CHECKOUT = Path(__file__).resolve().parent.parent
DATA = CHECKOUT / ".pgtest"
SOCKETS = test_cluster.socket_dir(CHECKOUT, Path(os.environ["XDG_RUNTIME_DIR"]))

DatabaseName = NewType("DatabaseName", str)

type TestDatabase = Literal["mor_test", "mor_test_migrations", "mor_smoke"]


def worker_db(base: TestDatabase, worker: str | None = None) -> DatabaseName:
    """Per-worker database name under pytest-xdist (`PYTEST_XDIST_WORKER`), or
    `base` in a single-process run."""
    active = os.environ.get("PYTEST_XDIST_WORKER", "") if worker is None else worker
    if not active:
        return DatabaseName(base)
    assert re.fullmatch(r"[A-Za-z0-9_]+", active), f"invalid worker id: {active!r}"
    return DatabaseName(f"{base}_{active}")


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


def worker_lock(
    base_lock: RunLock, db_name: DatabaseName, worker: str | None = None
) -> int:
    """Session advisory lock key for `db_name`: `base_lock` in a single-process
    run, or a deterministic positive 56-bit key derived from `db_name` under
    pytest-xdist so workers run concurrently without colliding."""
    active = os.environ.get("PYTEST_XDIST_WORKER", "") if worker is None else worker
    if not active:
        return base_lock
    return int.from_bytes(hashlib.sha256(db_name.encode()).digest()[:7], "big")


TEST_DB = worker_db("mor_test")
SCRATCH_DB = worker_db("mor_test_migrations")
SMOKE_DB = worker_db("mor_smoke")
SUITE_LOCK: int = worker_lock(SUITE_LOCK_BASE, TEST_DB)
SMOKE_LOCK: int = worker_lock(SMOKE_LOCK_BASE, SMOKE_DB)


def _postmaster() -> int | None:
    """The running cluster's process. After a reboot `postmaster.pid` may
    name an unrelated process; PostgreSQL's works in its data folder."""
    try:
        pid = int((DATA / "postmaster.pid").read_text().split("\n", 1)[0])
        folder = Path(f"/proc/{pid}/cwd").readlink()
    except FileNotFoundError, PermissionError:
        return None
    if folder != DATA:
        return None
    return pid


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


def _resume_all_paused_backends() -> None:
    """Resume every paused backend before stopping an older major version:
    `pg_ctl stop` waits on a paused backend forever."""
    postmaster = _postmaster()
    if postmaster is None:
        return
    for pid in _stopped_children(postmaster):
        try:
            os.kill(pid, signal.SIGCONT)
        except ProcessLookupError:
            continue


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
    postmaster = _postmaster()
    if postmaster is None or not databases:
        return []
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


def ensure_cluster() -> None:
    """The cluster made, if this checkout has none of the installed major
    version, and started, unless it answers. Two runs at once take turns on
    a file lock, which the kernel frees when a run dies. PostgreSQL reports no
    deadlock: the scheduler does (`fuzz_check.postgresql_scheduler`)."""
    binaries = test_cluster.binary_dir()
    with conventions_core.process_lock.exclusive(DATA):
        if test_cluster.needs_replacement(DATA, binaries):
            _resume_all_paused_backends()
            test_cluster.discard_old_cluster(DATA, binaries)
        test_cluster.ensure_started(
            DATA, SOCKETS, binaries, scheduler_reports_deadlocks=True
        )


@contextmanager
def only_run(
    key: int, config: pytest.Config, *, databases: tuple[DatabaseName, ...]
) -> Generator[None]:
    """Hold this worker's run lock; while another run has it, wait and say
    so on the terminal (a print would be captured). Once held, resume any
    backend a crashed run left paused on `databases`. A session lock: a run
    that dies frees it with its connection."""
    with connect_sync(ADMIN_URL) as conn:
        if not test_cluster.try_run_lock(conn, key):
            capture = config.pluginmanager.get_plugin("capturemanager")
            assert isinstance(capture, CaptureManager)
            with capture.global_and_fixture_disabled():
                print(
                    "another run in this checkout is using the test database: waiting",
                    flush=True,
                )
            test_cluster.acquire_run_lock(conn, key)
        resume_paused_backends(conn, databases)
        yield


if __name__ == "__main__":
    ensure_cluster()
    with connect_sync(ADMIN_URL) as server:
        print(server.info.parameter_status("server_version"))
