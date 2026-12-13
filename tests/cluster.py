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

import fcntl
import hashlib
import os
import re
import shutil
import signal
import subprocess
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, LiteralString, cast

import psycopg
import pytest
from _pytest.capture import CaptureManager
from postgresql_kit.rows_sync import fetch_all, one_value
from psycopg.rows import TupleRow


CHECKOUT = Path(__file__).resolve().parent.parent
DATA = CHECKOUT / ".pgtest"
# initdb fills this one, which then becomes DATA: one cut short is no DATA.
NEW_DATA = CHECKOUT / ".pgtest.new"
SETUP_LOCK = CHECKOUT / ".pgtest.lock"
SERVER_LOG = DATA / "server.log"
SOCKETS = (
    Path(os.environ["XDG_RUNTIME_DIR"])
    / f"pgtest-{hashlib.sha256(str(CHECKOUT).encode()).hexdigest()[:12]}"
)

type TestDatabase = Literal["mor_test", "mor_test_migrations", "mor_smoke"]


def worker_db(base: TestDatabase, worker: str | None = None) -> LiteralString:
    """Per-worker database name under pytest-xdist (`PYTEST_XDIST_WORKER`), or
    `base` in a single-process run."""
    active = os.environ.get("PYTEST_XDIST_WORKER", "") if worker is None else worker
    if not active:
        return base
    assert re.fullmatch(r"[A-Za-z0-9_]+", active), f"invalid worker id: {active!r}"
    return cast(LiteralString, f"{base}_{active}")


def url(database: LiteralString) -> str:
    return f"postgresql:///{database}?host={SOCKETS}"


ADMIN_URL = f"postgresql:///postgres?host={SOCKETS}"

# The databases a run drops and recreates: two runs in one checkout would
# empty each other's tables, so each suite's run holds its key on the
# cluster's `postgres` database.
type RunLock = Literal[7_201_100_101, 7_201_100_102]
SUITE_LOCK_BASE: RunLock = 7_201_100_101  # mor_test, mor_test_migrations
SMOKE_LOCK_BASE: RunLock = 7_201_100_102  # mor_smoke


def worker_lock(base_lock: RunLock, db_name: str, worker: str | None = None) -> int:
    """Session advisory lock key for `db_name`: `base_lock` in a single-process
    run, or a deterministic positive 56-bit key derived from `db_name` under
    pytest-xdist so workers run concurrently without colliding."""
    active = os.environ.get("PYTEST_XDIST_WORKER", "") if worker is None else worker
    if not active:
        return base_lock
    return int.from_bytes(hashlib.sha256(db_name.encode()).digest()[:7], "big")


TEST_DB: LiteralString = worker_db("mor_test")
SCRATCH_DB: LiteralString = worker_db("mor_test_migrations")
SMOKE_DB: LiteralString = worker_db("mor_smoke")
SUITE_LOCK: int = worker_lock(SUITE_LOCK_BASE, TEST_DB)
SMOKE_LOCK: int = worker_lock(SMOKE_LOCK_BASE, SMOKE_DB)


def _run(*args: str | Path) -> str:
    done = subprocess.run(args, capture_output=True, text=True, check=False)
    assert done.returncode == 0, f"{args}: {done.stdout}\n{done.stderr}"
    return done.stdout


def _installed_major(bin_dir: Path) -> str:
    # "postgres (PostgreSQL) 18.7 (Ubuntu 18.7-1.pgdg26.04+5)"
    return _run(bin_dir / "postgres", "--version").split()[2].split(".")[0]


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
    conn: psycopg.Connection[TupleRow], databases: tuple[str, ...]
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


def _init(bin_dir: Path) -> None:
    if NEW_DATA.exists():
        shutil.rmtree(NEW_DATA)
    done = subprocess.run(
        [
            bin_dir / "initdb",
            f"--pgdata={NEW_DATA}",
            "--encoding=UTF8",
            "--locale-provider=builtin",
            "--locale=C.UTF-8",
            # The folder of the socket is ours alone.
            "--auth=peer",
            "--no-sync",
        ],
        # initdb takes the cluster's time zone from the shell.
        env={**os.environ, "TZ": "UTC"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, f"initdb: {done.stdout}\n{done.stderr}"
    NEW_DATA.rename(DATA)


def _answers(bin_dir: Path) -> bool:
    ready = subprocess.run(
        [bin_dir / "pg_isready", "--quiet", f"--dbname={ADMIN_URL}"], check=False
    )
    return ready.returncode == 0


def _start(bin_dir: Path) -> None:
    SOCKETS.mkdir(mode=0o700, parents=True, exist_ok=True)
    options = (
        "-c listen_addresses=''"
        f" -c unix_socket_directories='{SOCKETS}'"
        " -c autovacuum=off"
        # deadlock_timeout stays PostgreSQL's default until the scheduler
        # reports deadlocks (docs/plan-conventions.md, step 5).
        " -c lock_timeout=0"
        " -c statement_timeout=0"
    )
    started = subprocess.run(
        [
            bin_dir / "pg_ctl",
            "start",
            "--wait",
            f"--pgdata={DATA}",
            f"--log={SERVER_LOG}",
            f"--options={options}",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    assert started.returncode == 0, f"the test cluster did not start: {SERVER_LOG}"


def ensure_cluster() -> None:
    """The cluster made, if this checkout has none of the installed major
    version, and started, unless it answers. Two runs at once take turns on
    a file lock, which the kernel frees when a run dies."""
    bin_dir = Path(_run("pg_config", "--bindir").strip())
    with SETUP_LOCK.open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        version = DATA / "PG_VERSION"
        if DATA.exists() and version.read_text().strip() != _installed_major(bin_dir):
            if _postmaster() is not None:
                _resume_all_paused_backends()
                _run(bin_dir / "pg_ctl", "stop", "--mode=immediate", f"--pgdata={DATA}")
            shutil.rmtree(DATA)  # test data is disposable
        if not DATA.exists():
            _init(bin_dir)
        if not _answers(bin_dir):
            _start(bin_dir)


@contextmanager
def only_run(
    key: int, config: pytest.Config, *, databases: tuple[str, ...]
) -> Generator[None]:
    """Hold this worker's run lock; while another run has it, wait and say
    so on the terminal (a print would be captured). Once held, resume any
    backend a crashed run left paused on `databases`. A session lock: a run
    that dies frees it with its connection."""
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        taken = one_value(
            conn,
            "SELECT pg_try_advisory_lock(%(key)s)",
            {"key": key},
            bool,
        )
        if not taken:
            capture = config.pluginmanager.get_plugin("capturemanager")
            assert isinstance(capture, CaptureManager)
            with capture.global_and_fixture_disabled():
                print(
                    "another run in this checkout is using the test database: waiting",
                    flush=True,
                )
            conn.execute("SELECT pg_advisory_lock(%(key)s)", {"key": key})
        resume_paused_backends(conn, databases)
        yield


if __name__ == "__main__":
    ensure_cluster()
    with psycopg.connect(ADMIN_URL, autocommit=True) as server:
        print(server.info.parameter_status("server_version"))
