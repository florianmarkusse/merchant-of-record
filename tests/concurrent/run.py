"""What every concurrent flow run shares (docs/design-architecture.md §10,
layer 3; docs/design-replay.md, Parallel runs): the workers, the monitor,
waiting for the outbox to go quiet, and which task goes next.

A run's tasks on the shared scheduler: up to eight workers, each its own
connection running the real `drain_once`, a monitor, and the run's own driver
of vendor and person actions. One statement runs at a time, ours or a fake's,
in an order drawn from the run's seed, so a finding replays. A web request or a
fake runs inside the task that called it, on a connection of its own.
"""

import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import httpx2
import postgresql_kit.connection
from fuzz_check import postgresql_scheduler, scheduler
from messaging_kit.outcome import Failed, Ran
from postgresql_kit.connection import Connect, transaction
from postgresql_kit.rows import one_value

from mor.db.connect import Connection, connect
from mor.dev_vendors.connection import FAKE_OPTIONS
from mor.messaging.worker import drain_once
from tests.helpers import ENV, WorkerCrash, crash


MONITOR = "monitor"
DRIVER = "driver"
# The turn of a task that only looks again.
IDLE = "turn: idle"
# The turn between a vendor's answer and our code reading it.
ANSWERED = "call: answered"
# The monitor looks once so many transactions have committed since.
COMMITS_A_LOOK = 10
# Looks at an outbox that never empties, before the run is called stuck.
LOOKS = 2000
# The last steps of a failure's note: a run has thousands.
STEPS_SHOWN = 400


@dataclass(frozen=True, kw_only=True)
class Pace:
    """How a run interleaves, drawn once for each, so that runs differ in
    kind: a race of two steps needs others to go on for long or hardly at all.
    """

    workers: int
    # How many turns a task goes on at most before another is drawn: outside
    # a transaction, and inside one. There, and at a vendor's answer, it then
    # stands aside for up to so many steps of the others, or until none of
    # them can go, so that theirs commit between its read and its write.
    staying: int
    holding: int
    aside: int


def _drawn_pace(rng: random.Random) -> Pace:
    return Pace(
        workers=rng.choice((8, 5, 3)),
        staying=rng.choice((24, 8, 3)),
        holding=rng.choice((16, 10)),
        aside=rng.choice((1000, 3000)),
    )


@dataclass(kw_only=True)
class Turns:
    """What the pick draws from and remembers."""

    pace: Pace
    rng: random.Random
    steps: int = 0
    # The step at which each task last went.
    last: dict[str, int] = field(default_factory=dict[str, int])
    commits: int = 0
    # Commits with a new delivery and moves of the clock, and how many of them
    # an idle task had seen when it last looked: with none since, it finds
    # nothing new, as a worker that no NOTIFY woke.
    news: int = 0
    writing: set[str] = field(default_factory=set[str])
    seen: dict[str, int] = field(default_factory=dict[str, int])
    # Turns left before the current task gives way (None: it does not), and
    # whether they were drawn inside its transaction.
    left: int | None = None
    holding: bool = False
    # Until which step each task stands aside.
    aside: dict[str, int] = field(default_factory=dict[str, int])


@dataclass(kw_only=True)
class Run:
    """What the tasks of one run share. `clock[0]` is the run's time, moved
    only by the driver (`move_clock`); `done` ends the workers and the
    monitor."""

    url: str
    schedule: postgresql_scheduler.Schedule
    turns: Turns
    open_connection: Connect
    open_at_fakes: Connect
    clock: list[datetime]
    seed: int
    streams: dict[str, random.Random]  # by task (`stream`)
    done: bool = False
    crashes: int = 0
    snapshots: int = 0


def seeded(seed: int, key: str) -> random.Random:
    """A stream for each task, so a switch does not change another's ids."""
    return random.Random(f"{seed}:{key}")


def _turns_drawn(rng: random.Random, most: int) -> int | None:
    """0 is a task that does not give way until its transaction begins or
    ends."""
    drawn = rng.randint(0, most)
    return None if drawn == 0 else drawn


def _ready(turns: Turns, state: scheduler.TaskState) -> bool:
    """Whether the task has something to do, or something new to look at."""
    if state["waiting_for"] != IDLE:
        return True
    name = state["name"]
    if name == MONITOR:
        return turns.commits - turns.seen[name] >= COMMITS_A_LOOK
    return turns.seen[name] < turns.news


def _goes_on(turns: Turns, state: scheduler.TaskState, locks: bool) -> bool:
    """Whether the current task keeps the turn. One that gives way inside a
    transaction or at a vendor's answer stands aside."""
    if state["name"] == MONITOR:
        # Its snapshot is of one moment, whatever goes in between.
        return True
    if state["waiting_for"] == ANSWERED:
        away = turns.rng.randint(0, turns.pace.aside)
        turns.aside[state["name"]] = turns.steps + away
        return away == 0
    if locks and not turns.holding:
        turns.holding = True
        turns.left = _turns_drawn(turns.rng, turns.pace.holding)
    if turns.holding and not locks:
        # Its transaction ended. Else a task drawn not to give way would work
        # off everything due alone, and no two would meet.
        turns.holding = False
        turns.left = _turns_drawn(turns.rng, turns.pace.staying)
    if turns.left is None:
        return True
    if turns.left > 0:
        turns.left -= 1
        return True
    if locks:
        turns.aside[state["name"]] = turns.steps + turns.rng.randint(
            0, turns.pace.aside
        )
    return False


# When a task last had a turn, then its index: the smallest waited longest.
type Place = tuple[int, int]


def _choose(schedule: postgresql_scheduler.Schedule, turns: Turns, locks: bool) -> int:
    """The current task goes on for the turns drawn for it. Then another is
    drawn among those with something to do. When none has anything to do,
    whoever waited longest looks again."""
    able = postgresql_scheduler.candidates(schedule)
    waited: list[Place] = []
    ready: list[Place] = []
    for index, state in enumerate(able):
        place = (turns.last.get(state["name"], 0), index)
        waited.append(place)
        if _ready(turns, state):
            ready.append(place)
    if not ready:
        return min(waited)[1]
    current = able[0]
    here = (
        current["name"] == schedule["core"]["current"]
        and current["waiting_for"] != IDLE
    )
    if here and _goes_on(turns, current, locks):
        return 0
    others: list[Place] = []
    for place in ready:
        if turns.aside.get(able[place[1]]["name"], 0) <= turns.steps:
            others.append(place)
    if not others:
        turns.aside.clear()
        others = ready
    others.sort()
    chosen = turns.rng.choice(others)[1]
    turns.left = _turns_drawn(turns.rng, turns.pace.staying)
    turns.holding = False
    return chosen


def new_run(url: str, clock: list[datetime], seed: int) -> Run:
    rng = seeded(seed, "turns")
    turns = Turns(pace=_drawn_pace(rng), rng=rng)

    def pick(_count: int, locks: bool) -> int:
        return _choose(schedule, turns, locks)

    def on_step(step: str) -> None:
        name, _, what = step.partition(": ")
        turns.steps += 1
        turns.last[name] = turns.steps
        if " INTRANS: INSERT INTO outbox_delivery" in what:
            turns.writing.add(name)
        # A connection closed in the turn that committed reads as gone.
        if name != MONITOR and what.endswith((": COMMIT", ": its backend is gone")):
            turns.commits += 1
            if name in turns.writing:
                turns.writing.remove(name)
                turns.news += 1

    schedule = postgresql_scheduler.new_schedule(pick, on_step=on_step)
    return Run(
        url=url,
        schedule=schedule,
        turns=turns,
        open_connection=postgresql_scheduler.gated_connect(schedule),
        open_at_fakes=postgresql_scheduler.gated_connect(
            schedule, extra_options=FAKE_OPTIONS
        ),
        clock=clock,
        seed=seed,
        streams={},
    )


async def open_ours(run: Run) -> Connection:
    return await connect(run.url, open_connection=run.open_connection)


def stream(run: Run) -> random.Random:
    """The calling task's source of ids and tokens; the start's before the
    tasks run."""
    name = "start"
    if not run.schedule["configuring"]:
        name = scheduler.task_name(run.schedule["core"])
    if name not in run.streams:
        run.streams[name] = seeded(run.seed, name)
    return run.streams[name]


async def answered(run: Run) -> None:
    """A vendor's answer on its way to us: other tasks may go before it is
    read, as during any real call."""
    if not run.schedule["configuring"]:
        await postgresql_scheduler.gate(run.schedule, ANSWERED)


def move_clock(run: Run, by: timedelta) -> None:
    run.clock[0] += by
    run.turns.news += 1


async def idle(run: Run) -> None:
    """The calling task goes on once there is something new to look at, or when
    no task has anything to do."""
    name = scheduler.task_name(run.schedule["core"])
    run.turns.seen[name] = run.turns.commits if name == MONITOR else run.turns.news
    await postgresql_scheduler.gate(run.schedule, IDLE)


async def _worker(run: Run, http: httpx2.AsyncClient) -> None:
    """The worker loop until the driver is done. A crash at a vendor call (the
    network scripted by the driver) kills its connection as a dead process
    would, and a new worker takes its place."""
    while not run.done:
        conn = await open_ours(run)
        try:
            while not run.done:
                ran = False
                for result in await drain_once(
                    conn, http, ENV, run.clock[0], stream(run), limit=10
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


async def _monitor(run: Run, checks: Callable[[Connection], Awaitable[None]]) -> None:
    """The run's checks, each round in one REPEATABLE READ snapshot, so
    each sees one moment of the database, ours and the fakes' alike."""
    async with await open_ours(run) as conn:
        while not run.done:
            async with transaction(conn):
                await conn.execute(
                    "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
                )
                await checks(conn)
            run.snapshots += 1
            await idle(run)


async def run_concurrently(
    run: Run,
    http: httpx2.AsyncClient,
    checks: Callable[[Connection], Awaitable[None]],
    driver: Callable[[], Awaitable[None]],
) -> None:
    """The workers and the monitor beside `driver`, until it returns. A raise
    in any of them, or a deadlock, ends the run."""

    async def drive() -> None:
        await driver()
        run.done = True

    work: list[scheduler.Work] = [{"name": DRIVER, "coroutine": drive()}]
    for number in range(1, run.turns.pace.workers + 1):
        work.append({"name": f"worker {number}", "coroutine": _worker(run, http)})
    work.append({"name": MONITOR, "coroutine": _monitor(run, checks)})
    async with await postgresql_kit.connection.connect(run.url) as observer:
        await postgresql_scheduler.run(run.schedule, work, observer)


def last_steps(run: Run) -> str:
    steps = run.schedule["core"]["steps"]
    return "\n".join([f"the last of {len(steps)} steps:", *steps[-STEPS_SHOWN:]])


def paused_at_a_lock(run: Run) -> bool:
    for step in run.schedule["core"]["steps"]:
        if " blocked by " in step:
            return True
    return False


async def _due(conn: Connection, now: datetime) -> int:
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
            if await _due(conn, run.clock[0]) == 0:
                return
            await idle(run)
    raise AssertionError("the workers never went quiet")


async def drain(run: Run, rounds: int) -> None:
    """The clock past every retry, `rounds` times five minutes, quiet each
    time."""
    for _ in range(rounds):
        move_clock(run, timedelta(minutes=5))
        await until_quiet(run)
