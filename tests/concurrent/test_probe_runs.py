"""Two workers on the probe flow, scheduled (docs/plan-replay.md, Parallel
runs): one statement at a time, in an order Hypothesis draws, so a finding
shrinks and replays.

A probe's `probe_started` may be there twice, as a retrying producer leaves
it. The two deliveries then meet at the probe's row lock, which nothing but
that lock keeps from echoing the probe twice.
"""

import asyncio
import os
import random
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass

import postgresql_kit.connection
from fuzz_check import postgresql_scheduler, scheduler
from hypothesis import given, settings, strategies
from messaging_kit.outcome import Failed, Ran, RunResult, Skipped
from postgresql_kit.connection import transaction

from mor.audit import Actor, ActorKind
from mor.db.connect import Connection, connect
from mor.messaging.facts import ProbeStartedV1
from mor.messaging.store import append_fact
from mor.messaging.worker import drain_once
from mor.probe.flow import start_probe
from tests.flow import reach
from tests.helpers import ENV, NO_HTTP, advisory_locks_held, count_rows, empty_tables
from tests.run_clock import RUN_START, check_moments


ACTOR = Actor(ActorKind.SYSTEM, "fuzz")
WORKERS = ("worker 1", "worker 2")
MILESTONES = ("a delivery skipped as busy", "a worker paused at a lock")


@dataclass(frozen=True)
class ProbeRun:
    steps: list[str]
    results: list[RunResult]


def seeded(seed: int, key: str) -> random.Random:
    """A stream for each task, so a switch does not change another's ids."""
    return random.Random(f"{seed}:{key}")


async def _start_probes(url: str, facts: list[int], rng: random.Random) -> None:
    """One probe for each entry, with that many `probe_started`."""
    async with await connect(url) as conn, transaction(conn):
        for copies in facts:
            probe_id = await start_probe(conn, ACTOR, RUN_START, rng)
            for _ in range(copies - 1):
                await append_fact(
                    conn, ProbeStartedV1(probe_id=probe_id), ACTOR, RUN_START, rng
                )


async def _work(conn: Connection, rng: random.Random, results: list[RunResult]) -> None:
    """Drains until a round runs nothing. What it left then, the other worker
    held, and that one looks again after it."""
    ran = True
    while ran:
        ran = False
        for result in await drain_once(conn, NO_HTTP, ENV, RUN_START, rng):
            results.append(result)
            if isinstance(result, Ran):
                ran = True


async def _check(url: str, facts: list[int], results: list[RunResult]) -> None:
    for result in results:
        assert not isinstance(result, Failed), result
    probes = len(facts)
    finished = "SELECT count(*) FROM probe WHERE state = 'finished'"
    assert await count_rows(url, finished) == probes
    echoed = "SELECT count(*) FROM outbox WHERE message_type = 'probe_echoed'"
    assert await count_rows(url, echoed) == probes
    unhandled = "SELECT count(*) FROM outbox_delivery WHERE handled_at IS NULL"
    assert await count_rows(url, unhandled) == 0
    # Each fact's one delivery, and each echo's, ran once.
    ran = 0
    for result in results:
        if isinstance(result, Ran):
            ran += 1
    assert ran == sum(facts) + probes
    assert await advisory_locks_held(url) == 0
    async with await connect(url) as conn:
        await check_moments(conn, RUN_START, RUN_START)


async def _run(url: str, facts: list[int], seed: int, pick: scheduler.Pick) -> ProbeRun:
    await empty_tables(url)
    await _start_probes(url, facts, seeded(seed, "start"))
    schedule = postgresql_scheduler.new_schedule(pick)
    gated = postgresql_scheduler.gated_connect(schedule)
    results: list[RunResult] = []
    work: list[scheduler.Work] = []
    for name in WORKERS:
        conn = await connect(url, open_connection=gated)
        work.append(
            {"name": name, "coroutine": _work(conn, seeded(seed, name), results)}
        )
    steps = schedule["core"]["steps"]
    try:
        async with await postgresql_kit.connection.connect(url) as observer:
            await postgresql_scheduler.run(schedule, work, observer)
        await _check(url, facts, results)
    except AssertionError as error:
        error.add_note("\n".join(steps))
        raise
    return ProbeRun(steps, results)


def _paused(steps: list[str]) -> bool:
    for step in steps:
        if " blocked by " in step:
            return True
    return False


def _examples() -> int:
    if os.environ.get("HYPOTHESIS_PROFILE", "dev") == "dev":
        return 40
    return settings().max_examples


def test_two_workers_finish_every_probe_once_in_any_order(
    migrated_test_database: str,
) -> None:
    tally: Counter[str] = Counter()

    @settings(max_examples=_examples())
    @given(
        facts=strategies.lists(strategies.integers(1, 2), min_size=1, max_size=2),
        seed=strategies.integers(0, 2**32 - 1),
        data=strategies.data(),
    )
    def fuzz(facts: list[int], seed: int, data: strategies.DataObject) -> None:
        def pick(count: int, _locks: bool) -> int:
            return data.draw(strategies.integers(0, count - 1))

        ended = asyncio.run(_run(migrated_test_database, facts, seed, pick))
        reached: set[str] = set()
        for result in ended.results:
            if result == Skipped("busy"):
                reached.add("a delivery skipped as busy")
        if _paused(ended.steps):
            reached.add("a worker paused at a lock")
        reach.record(tally, reached)

    fuzz()
    reach.finish("probe-runs", MILESTONES, tally)


def test_a_run_with_a_worker_paused_replays_the_same_steps_twice(
    migrated_test_database: str,
) -> None:
    """Drawn turns, then the same picks twice, each run emptied before it."""
    turns = random.Random(0)
    paused = 0
    for seed in range(10):
        picks: list[int] = []

        def draw(count: int, _locks: bool, drawn: list[int] = picks) -> int:
            drawn.append(turns.randrange(count))
            return drawn[-1]

        first = asyncio.run(_run(migrated_test_database, [2, 1], seed, draw))
        if _paused(first.steps):
            paused += 1
        for _ in range(2):
            left = iter(picks)

            def again(count: int, _locks: bool, script: Iterator[int] = left) -> int:
                turn = next(script)
                assert turn < count, "did not replay"
                return turn

            replayed = asyncio.run(_run(migrated_test_database, [2, 1], seed, again))
            assert replayed == first
            assert next(left, None) is None, "did not replay"
    assert paused > 0, "no run paused a worker"
