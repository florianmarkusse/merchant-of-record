"""Two steps at once in a test of their own, in an order the test decides.

- `second_waits`, for steps that take a connection: the first holds its
  transaction open until PostgreSQL says the second waits on it.
- `waits_holding_nothing`, for the order in which a step takes two locks.
- `new_race` and `run_race`, for steps that open connections of their own (a
  web request, a worker): on the shared scheduler, one statement at a time, in
  the order the pick gives (docs/design-replay.md, Parallel runs).

The runs of whole flows are in `tests/concurrent/`.
"""

import random
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from datetime import datetime

import conventions_core.tasks
import httpx2
import postgresql_kit.connection
from conventions_core.tasks import Handle
from fuzz_check import postgresql_scheduler, scheduler
from messaging_kit.outcome import Ran, RunResult
from postgresql_kit.connection import Connect, transaction
from postgresql_kit.rows import one_value

from mor.db.connect import Connection, connect
from mor.dev_vendors.connection import FAKE_OPTIONS
from mor.messaging.worker import drain_once
from tests.helpers import ENV, KEYS


async def until_blocked[T](
    observer: Connection, waiting: Connection, step: Handle[T]
) -> None:
    """Until `step`, on the connection `waiting`, waits on a lock. The count
    only ends a test whose step stands still elsewhere; each look is a round
    trip, in which the step runs on."""
    for _ in range(100_000):
        blocked = await one_value(
            observer,
            "SELECT cardinality(pg_blocking_pids(%(pid)s)) > 0",
            {"pid": waiting.info.backend_pid},
            bool,
        )
        if blocked:
            return
        if conventions_core.tasks.ended(step):
            conventions_core.tasks.plain_result(step)
            break
    raise AssertionError("the second step never waited for the first")


async def second_waits(
    url: str,
    first: Callable[[Connection], Awaitable[object]],
    second: Callable[[Connection], Awaitable[object]],
) -> None:
    """Both steps at once: the second waits until the first commits."""
    tasks = conventions_core.tasks.plain()
    async with (
        await connect(url) as one,
        await connect(url) as two,
        await connect(url) as observer,
    ):

        async def second_step() -> None:
            async with transaction(two):
                await second(two)

        async with transaction(one):
            await first(one)
            waiting = tasks["spawn"]("second step", second_step())
            await until_blocked(observer, two, waiting)
        await tasks["wait_any"]("the second step", [waiting])
        tasks["result"](waiting)


async def waits_holding_nothing(
    url: str,
    first_lock: Callable[[Connection], Awaitable[object]],
    step: Callable[[Connection], Awaitable[object]],
    second_is_free: Callable[[Connection], Awaitable[bool]],
) -> None:
    """`step` takes two locks, the first before the second: while it waits for the
    first, nobody holds the second. In the other order, a step that holds the first and
    wants the second would deadlock. `second_is_free` asks with `SKIP LOCKED`."""
    tasks = conventions_core.tasks.plain()
    async with (
        await connect(url) as one,
        await connect(url) as two,
        await connect(url) as observer,
    ):

        async def waiting_step() -> None:
            async with transaction(two):
                await step(two)

        async with transaction(one):
            await first_lock(one)
            waiting = tasks["spawn"]("the step", waiting_step())
            await until_blocked(observer, two, waiting)
            free = await second_is_free(one)
        await tasks["wait_any"]("the step", [waiting])
        tasks["result"](waiting)
        assert free, "it held its second lock while it waited for its first"


@dataclass(frozen=True, kw_only=True)
class Race:
    """What its steps open their connections with, ours and the fakes'. One
    opened before `run_race` configures itself without taking turns."""

    schedule: postgresql_scheduler.Schedule
    open_connection: Connect
    open_at_fakes: Connect


def new_race(pick: scheduler.Pick) -> Race:
    schedule = postgresql_scheduler.new_schedule(pick)
    return Race(
        schedule=schedule,
        open_connection=postgresql_scheduler.gated_connect(schedule),
        open_at_fakes=postgresql_scheduler.gated_connect(
            schedule, extra_options=FAKE_OPTIONS
        ),
    )


def turns_from(rng: random.Random) -> scheduler.Pick:
    """Any task that can go, each as likely, at every turn."""

    def pick(count: int, _locks: bool) -> int:
        return rng.randrange(count)

    return pick


def second_stops_at(turn: int) -> scheduler.Pick:
    """The second of two steps goes first and stops after so many turns until the first
    one is done, or waits for it. An index of 0 stays with the step that just went, so
    each change of step is one pick of the other."""
    taken = 0

    def pick(count: int, _locks: bool) -> int:
        nonlocal taken
        taken += 1
        changes = turn > 0 and taken in (1, turn + 1)
        return count - 1 if changes else 0

    return pick


async def run_race(
    url: str, race: Race, steps: list[Coroutine[object, object, None]]
) -> None:
    """Every step to its end. A raise in one, or a deadlock, ends the race
    and shows the turns taken."""
    work: list[scheduler.Work] = []
    for number, step in enumerate(steps, start=1):
        work.append({"name": f"step {number}", "coroutine": step})
    try:
        async with await postgresql_kit.connection.connect(url) as observer:
            await postgresql_scheduler.run(race.schedule, work, observer)
    except (Exception, scheduler.Finding) as error:
        error.add_note("\n".join(race.schedule["core"]["steps"]))
        raise


def waited_at_a_lock(race: Race) -> bool:
    return postgresql_scheduler.waited_at_a_lock(race.schedule["core"]["steps"])


async def work_until_idle(
    conn: Connection,
    http: httpx2.AsyncClient,
    now: datetime,
    rng: random.Random,
    results: list[RunResult],
    limit: int = 100,
) -> None:
    """One worker of several, until a round runs nothing. What it left then,
    another worker held, and that one looks again after it."""
    ran = True
    while ran:
        ran = False
        for result in await drain_once(conn, http, ENV, KEYS, now, rng, limit):
            results.append(result)
            if isinstance(result, Ran):
                ran = True
