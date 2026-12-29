"""What every concurrent flow run shares (docs/design-architecture.md §10,
layer 3; docs/design-replay.md, Parallel runs): the workers, the monitor,
waiting for the outbox to go quiet, which task goes next, and the check that a
run replays.

A run's tasks on the shared scheduler: up to eight workers, each its own
connection running the real `drain_once`, a monitor, and the run's own driver
of vendor and person actions. One statement runs at a time, ours or a fake's,
in an order drawn from the run's seed, so a finding replays. A web request or a
fake runs inside the task that called it, on a connection of its own.
"""

import asyncio
import random
from collections.abc import AsyncGenerator, Awaitable, Callable, Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import httpx2
import postgresql_kit.connection
import psycopg
from fuzz_check import parallel_run, postgresql_scheduler, scheduler, turns
from fuzz_check.parallel_run import Role
from messaging_kit.outcome import Failed, Ran
from postgresql_kit.connection import Connect, transaction
from postgresql_kit.rows import one_value

from mor.db.connect import Connection, connect
from mor.dev_vendors.connection import FAKE_OPTIONS
from mor.messaging.worker import drain_once
from tests.helpers import (
    ENV,
    KEYS,
    TEST_URL,
    Wired,
    WorkerCrash,
    crash,
    empty_tables,
    wire,
)
from tests.run_clock import RUN_START


DRIVER = Role(name="driver", kind="leads", counts=(1,))
# A race of two steps needs many others beside it or hardly any.
WORKER = Role(name="worker", kind="serves", counts=(8, 5, 3))
# It looks once so many transactions have committed since.
MONITOR = Role(name="monitor", kind="observes", counts=(1,), every=10)
# People at the staff pages, in the runs that ask for them: two requests at once
# are two tasks. The driver waits for them (`until_people_left`).
PERSON = Role(name="person", kind="leads", counts=(2,))
# The turn of a task that only looks again.
IDLE = "turn: idle"
# The turn between a vendor's answer and our code reading it.
ANSWERED = "call: answered"
# Looks at an outbox that never empties, before the run is called stuck.
LOOKS = 2000
# How long its tasks go on or stand aside: others for long, or hardly at all.
PACES = turns.Paces(staying=(24, 8, 3), holding=(16, 10), aside=(1000, 3000))
# The seeds a replay test runs twice; at least one of each run's pauses a task.
REPLAYED = (0, 1)
PAUSED = "a task paused at a lock"


@dataclass(kw_only=True)
class Run:
    """What the tasks of one run share. `clock[0]` is the run's time, moved
    only by the driver (`move_clock`)."""

    url: str
    schedule: postgresql_scheduler.Schedule
    shared: parallel_run.Run
    open_connection: Connect
    open_at_fakes: Connect
    clock: list[datetime]
    crashes: int = 0
    snapshots: int = 0
    people_left: int = 0


def new_run(url: str, clock: list[datetime], seed: int, *, people: bool = False) -> Run:
    """`people`: two of them beside the driver, whom `run_concurrently` is then
    given."""
    shared = parallel_run.new_run(
        seed,
        (DRIVER, WORKER, MONITOR, PERSON) if people else (DRIVER, WORKER, MONITOR),
        PACES,
        idle=(IDLE,),
        aside_at=(ANSWERED,),
    )
    # Tasks whose open transaction made a delivery: news once it commits, as a
    # NOTIFY wakes a worker.
    writing: set[str] = set()

    def on_step(step: str) -> None:
        name, _, what = step.partition(": ")
        if " INTRANS: INSERT INTO outbox_delivery" in what:
            writing.add(name)
        # A connection closed in the turn that committed reads as gone.
        if name in writing and what.endswith((": COMMIT", ": its backend is gone")):
            writing.remove(name)
            turns.tell_news(shared.turns)

    schedule = postgresql_scheduler.new_schedule(shared.turns, on_step=on_step)
    return Run(
        url=url,
        schedule=schedule,
        shared=shared,
        open_connection=postgresql_scheduler.gated_connect(schedule),
        open_at_fakes=postgresql_scheduler.gated_connect(
            schedule, extra_options=FAKE_OPTIONS
        ),
        clock=clock,
    )


async def open_ours(run: Run) -> Connection:
    return await connect(run.url, open_connection=run.open_connection)


def stream(run: Run) -> random.Random:
    """The calling task's source of ids and tokens; the start's before the
    tasks run."""
    name = "start"
    if not run.schedule["configuring"]:
        name = scheduler.task_name(run.schedule["core"])
    return parallel_run.stream_of(run.shared, name)


async def answered(run: Run) -> None:
    """A vendor's answer on its way to us: other tasks may go before it is
    read, as during any real call."""
    if not run.schedule["configuring"]:
        await postgresql_scheduler.gate(run.schedule, ANSWERED)


@dataclass(frozen=True)
class Live:
    run: Run
    wired: Wired


@asynccontextmanager
async def started(
    seed: int,
    *,
    people: bool = False,
    at_answer: Callable[[Run], Awaitable[None]] = answered,
) -> AsyncGenerator[Live]:
    """A run on emptied tables, our app and the fakes wired to its scheduler. A
    failure inside notes the seed and the last steps. `at_answer`: what happens at a
    vendor's answer."""
    await empty_tables(TEST_URL)
    run = new_run(TEST_URL, [RUN_START], seed, people=people)
    wired = wire(
        TEST_URL,
        lambda: run.clock[0],
        lambda: stream(run),
        open_connection=run.open_connection,
        open_at_fakes=run.open_at_fakes,
        answered=lambda: at_answer(run),
    )
    async with wired.http, wired.control:
        try:
            yield Live(run, wired)
        except (
            AssertionError,
            psycopg.Error,
            httpx2.HTTPError,
            # Not an `Exception`: a deadlock, say.
            scheduler.Finding,
        ) as error:
            error.add_note(f"seed {seed}")
            error.add_note(parallel_run.last_steps(run.schedule["core"]["steps"]))
            raise


def run_reached(run: Run) -> set[str]:
    """The milestones any run can have."""
    reached: set[str] = set()
    if postgresql_scheduler.waited_at_a_lock(run.schedule["core"]["steps"]):
        reached.add(PAUSED)
    if run.crashes > 0:
        reached.add("a worker died at its call")
    return reached


def assert_replays(
    one_run: Callable[[int], Coroutine[Any, Any, parallel_run.Ended]],
) -> None:
    """The same seed again, each run emptied before it, takes the same steps."""
    paused = 0
    for seed in REPLAYED:
        first = asyncio.run(one_run(seed))
        assert asyncio.run(one_run(seed)) == first
        if PAUSED in first.reached:
            paused += 1
    assert paused > 0, "no run paused a task"


def move_clock(run: Run, by: timedelta) -> None:
    run.clock[0] += by
    turns.tell_news(run.shared.turns)


async def idle(run: Run) -> None:
    """The calling task goes on once there is something new to look at, or when
    no task has anything to do."""
    await postgresql_scheduler.gate(run.schedule, IDLE)


async def _worker(run: Run, http: httpx2.AsyncClient) -> None:
    """The worker loop until the run is over. A crash at a vendor call (the
    network scripted by the driver) kills its connection as a dead process
    would, and a new worker takes its place."""
    while not parallel_run.over(run.shared):
        conn = await open_ours(run)
        try:
            while not parallel_run.over(run.shared):
                ran = False
                for result in await drain_once(
                    conn, http, ENV, KEYS, run.clock[0], stream(run), limit=10
                ):
                    assert not isinstance(result, Failed), result
                    if isinstance(result, Ran):
                        ran = True
                if not ran:
                    await idle(run)
        except WorkerCrash:
            run.crashes += 1
            await crash(conn)
            continue
        await conn.close()


async def _monitor(
    run: Run, name: str, checks: Callable[[Connection], Awaitable[None]]
) -> None:
    """The run's checks, each round in one REPEATABLE READ snapshot, so
    each sees one moment of the database, ours and the fakes' alike."""
    async with await open_ours(run) as conn:
        while await parallel_run.due(run.shared, name, lambda: idle(run)):
            async with transaction(conn):
                await conn.execute(
                    "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
                )
                await checks(conn)
            run.snapshots += 1


async def run_concurrently(
    run: Run,
    http: httpx2.AsyncClient,
    checks: Callable[[Connection], Awaitable[None]],
    driver: Callable[[], Awaitable[None]],
    person: Callable[[random.Random], Awaitable[None]] | None = None,
) -> None:
    """The workers and the monitor beside `driver`, until it returns. A raise
    in any of them, or a deadlock, ends the run. `person`: what each of the
    people does, picking from a stream of their own."""

    async def drive(_name: str) -> None:
        await driver()

    async def work_on(_name: str) -> None:
        await _worker(run, http)

    async def monitor(name: str) -> None:
        await _monitor(run, name, checks)

    work = [
        *parallel_run.tasks(run.shared, DRIVER, drive),
        *parallel_run.tasks(run.shared, WORKER, work_on),
        *parallel_run.tasks(run.shared, MONITOR, monitor),
    ]
    if person is not None:

        async def visit(name: str) -> None:
            await person(parallel_run.seeded(run.shared.seed, f"{name} picks"))
            run.people_left += 1
            turns.tell_news(run.shared.turns)

        work.extend(parallel_run.tasks(run.shared, PERSON, visit))
    async with await postgresql_kit.connection.connect(run.url) as observer:
        await postgresql_scheduler.run(run.schedule, work, observer)


async def due_now(conn: Connection, now: datetime) -> int:
    return await one_value(
        conn,
        "SELECT count(*)::int FROM outbox_delivery"
        " WHERE handled_at IS NULL AND not_before <= %(now)s",
        {"now": now},
        int,
    )


async def until_quiet(run: Run) -> None:
    """Wait until no delivery is due at the run's time. One that a worker has
    open still counts: it is handled once committed."""
    async with await open_ours(run) as conn:
        for _ in range(LOOKS):
            if await due_now(conn, run.clock[0]) == 0:
                return
            await idle(run)
    raise AssertionError("the workers never went quiet")


async def until_people_left(run: Run) -> None:
    for _ in range(LOOKS):
        if run.people_left == len(run.shared.names[PERSON.name]):
            return
        await idle(run)
    raise AssertionError("the people never left")


async def drain(run: Run, rounds: int) -> None:
    """The clock past every retry, `rounds` times five minutes, quiet each
    time."""
    for _ in range(rounds):
        move_clock(run, timedelta(minutes=5))
        await until_quiet(run)
