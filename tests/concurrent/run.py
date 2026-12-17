"""What every concurrent flow run shares (docs/plan-architecture.md §10,
layer 3): the workers, the monitor, waiting for the outbox to go quiet, the
seed and the number of runs.

A run is one event loop with many tasks: eight workers, each its own
connection running the real worker loop (`drain_once`), a monitor, and the
run's own driver of vendor and person actions. Every await on the database
or on the in-process fakes is a point where another task runs, so steps
interleave statement by statement. Not Hypothesis: the timing is not
reproducible, so nothing is replayed or shrunk. The driver's actions come
from a seed, which a failure carries as a note.
"""

import asyncio
import os
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import LiteralString

import httpx2
from messaging_kit.outcome import Failed, Ran
from postgresql_kit.connection import transaction
from postgresql_kit.rows import one_value

from mor.db.connect import Connection, connect
from mor.messaging.worker import drain_once
from tests.helpers import ENV, WorkerCrash, crash


WORKERS = 8
# Wall-clock bounds, only against a hang: a run that never goes quiet.
QUIET_WITHIN_S = 60.0


@dataclass(kw_only=True)
class Run:
    """What the tasks of one run share. `clock[0]` is the run's time, moved
    only by the driver; `stop` ends the workers and the monitor; `failed`
    collects every delivery that raised, each a bug."""

    url: str
    http: httpx2.AsyncClient
    clock: list[datetime]
    rng: random.Random  # what the run's ids and tokens come from
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    failed: list[Failed] = field(default_factory=list[Failed])
    crashes: int = 0
    snapshots: int = 0


def seeds(name: str) -> list[int]:
    """The seeds to run: `CONCURRENT_SEED` replays one; the soak profile
    runs `SOAK_EXAMPLES` fresh ones, `uv run pytest` one. Printed, so a
    passing run can be repeated too."""
    given = os.environ.get("CONCURRENT_SEED")
    if given is not None:
        return [int(given)]
    count = 1
    if os.environ.get("HYPOTHESIS_PROFILE", "dev") == "soak":
        count = int(os.environ.get("SOAK_EXAMPLES", "1"))
    fresh = random.SystemRandom()
    chosen: list[int] = []
    for _ in range(count):
        chosen.append(fresh.randrange(2**32))
    print(f"{name} seeds: {chosen}")
    return chosen


async def _worker(run: Run) -> None:
    """The worker loop until `stop`. A crash at a vendor call (the network
    scripted by the driver) kills its connection as a dead process would,
    and a new worker takes its place."""
    while not run.stop.is_set():
        conn = await connect(run.url)
        try:
            while not run.stop.is_set():
                ran = False
                for result in await drain_once(
                    conn, run.http, ENV, run.clock[0], run.rng, limit=10
                ):
                    if isinstance(result, Failed):
                        run.failed.append(result)
                    if isinstance(result, Ran):
                        ran = True
                if not ran:
                    await asyncio.sleep(0.005)
        except WorkerCrash:
            run.crashes += 1
            await crash(conn)
            continue
        await conn.close()


async def _monitor(run: Run, checks: Callable[[Connection], Awaitable[None]]) -> None:
    """The run's checks, each round in one REPEATABLE READ snapshot, so
    each sees one moment of the database, ours and the fakes' alike."""
    async with await connect(run.url) as conn:
        while not run.stop.is_set():
            async with transaction(conn):
                await conn.execute(
                    "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
                )
                await checks(conn)
            run.snapshots += 1
            await asyncio.sleep(0)


# Stretching: on a third of the rows written to our tables, the writing
# transaction sleeps up to 10 ms first. Parallel connections alone rarely
# land a step's read and its commit far enough apart for another step to
# finish in between (a planted race went unseen in 40 runs without it).
# Test only: installed for a run and dropped after it.
STRETCH = """
CREATE FUNCTION stretch_for_concurrent_run() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  IF random() < 0.33 THEN
    PERFORM pg_sleep(random() * 0.01);
  END IF;
  RETURN NEW;
END $$;
DO $$
DECLARE target record;
BEGIN
  FOR target IN SELECT tablename FROM pg_tables
                WHERE schemaname = 'public' AND tablename <> 'schema_migrations'
                ORDER BY tablename
  LOOP
    EXECUTE format(
      'CREATE TRIGGER stretch_for_concurrent_run BEFORE INSERT OR UPDATE'
      ' ON public.%I FOR EACH ROW EXECUTE FUNCTION stretch_for_concurrent_run()',
      target.tablename);
  END LOOP;
END $$;
"""
UNSTRETCH = "DROP FUNCTION IF EXISTS stretch_for_concurrent_run() CASCADE"


async def _stretch(url: str, sql: LiteralString) -> None:
    async with await connect(url) as conn, transaction(conn):
        await conn.execute(sql)


async def run_concurrently(
    run: Run,
    checks: Callable[[Connection], Awaitable[None]],
    driver: Callable[[], Awaitable[None]],
) -> None:
    """The workers and the monitor beside `driver`, until it returns, with
    writes stretched. A raise in any of them ends the rest."""

    async def drive_then_stop() -> None:
        try:
            await driver()
        finally:
            run.stop.set()

    await _stretch(run.url, UNSTRETCH)  # left by a run that was killed
    await _stretch(run.url, STRETCH)
    try:
        async with asyncio.TaskGroup() as group:
            for _ in range(WORKERS):
                group.create_task(_worker(run))
            group.create_task(_monitor(run, checks))
            group.create_task(drive_then_stop())
    finally:
        await _stretch(run.url, UNSTRETCH)
    assert run.failed == [], f"deliveries raised: {run.failed}"


async def _due(conn: Connection, now: datetime) -> int:
    return await one_value(
        conn,
        "SELECT count(*)::int FROM outbox_delivery"
        " WHERE handled_at IS NULL AND not_before <= %(now)s",
        {"now": now},
        int,
    )


async def until_quiet(run: Run) -> None:
    """Wait until no delivery is due at the run's time, twice in a row a
    moment apart (one may be open on a worker, not yet handled)."""
    async with await connect(run.url) as conn:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + QUIET_WITHIN_S
        quiet = 0
        while quiet < 2:
            assert loop.time() < deadline, "the workers never went quiet"
            if await _due(conn, run.clock[0]) == 0:
                quiet += 1
            else:
                quiet = 0
            await asyncio.sleep(0.02)


async def drain(run: Run, rounds: int) -> None:
    """The clock past every retry, `rounds` times five minutes, quiet each
    time."""
    for _ in range(rounds):
        run.clock[0] += timedelta(minutes=5)
        await until_quiet(run)


async def pause(rng: random.Random) -> None:
    """Between two driver actions: none, a yield, or a few milliseconds of
    the workers' time."""
    await asyncio.sleep(rng.choice((0, 0, 0.001, 0.005)))
