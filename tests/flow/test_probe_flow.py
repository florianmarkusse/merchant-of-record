"""Layer 2 (design-architecture.md §10): the probe flow as a Hypothesis state
machine against mor_test.

Hypothesis picks the next action: start a probe, run a delivery, crash in
the middle of one (the connection dies before COMMIT), crash while
holding a delivery's row lock, redeliver a handled message, repeat a fact as
a retrying producer would, move the clock. After every action the database
must be in a state the model allows; after draining, every probe is
finished and every effect happened exactly once.

`RuleBasedStateMachine` needs inheritance: allowed in tests only. The
machine owns one event loop and runs our async steps on it.
"""

import asyncio
import random
import uuid
from collections.abc import Coroutine
from dataclasses import dataclass
from datetime import timedelta

from fuzz_check import replay
from hypothesis import settings, strategies
from hypothesis.stateful import (
    RuleBasedStateMachine,
    initialize,
    invariant,
    precondition,
    rule,
)
from messaging_kit.outcome import Failed, Skipped
from postgresql_kit.connection import transaction
from postgresql_kit.rows import one_value
from postgresql_test_kit.digest import table_digests_async
from psycopg.rows import class_row

from mor.audit import Actor, ActorKind
from mor.db.connect import Connection, connect
from mor.ids import ActorId, ProbeId
from mor.messaging.delivery import Candidate
from mor.messaging.facts import AggregateType, ProbeStartedV1
from mor.messaging.routing import ConsumerName
from mor.messaging.store import append_fact
from mor.messaging.worker import find_candidates, handle_delivery, run_one
from mor.probe.flow import start_probe
from mor.probe.records import ProbeState
from tests.budget import Profile, examples
from tests.flow.run_rng import run_rngs
from tests.helpers import (
    ENV,
    KEYS,
    NO_HTTP,
    TEST_URL,
    crash,
    empty_tables,
    local_consumer,
)
from tests.run_clock import RUN_START, check_moments


@dataclass(frozen=True)
class _ProbeRow:
    id: ProbeId
    state: str


@dataclass(frozen=True)
class _EchoCount:
    aggregate_id: uuid.UUID
    count: int


@dataclass(frozen=True)
class _DeliveryRow:
    message_id: uuid.UUID
    consumer: str
    aggregate_id: uuid.UUID


T0 = RUN_START
ACTOR = Actor(ActorKind.SYSTEM, ActorId("fuzz"))
ORDER = [ProbeState.STARTED, ProbeState.ECHOED, ProbeState.FINISHED]


class ProbeFlow(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.loop = asyncio.new_event_loop()
        self.run(empty_tables(TEST_URL))
        self.worker: Connection = self.run(connect(TEST_URL))
        self.now = T0
        self.rng: random.Random  # drawn by the run's first action
        # The model: the furthest state each probe was seen in. States
        # only move forward.
        self.seen: dict[ProbeId, ProbeState] = {}

    def run[T](self, step: Coroutine[object, object, T]) -> T:
        return self.loop.run_until_complete(step)

    def teardown(self) -> None:
        try:
            if self.seen:
                self.run(self._drain_and_check())
        finally:
            self.run(self.worker.close())
            self.loop.close()

    # --- actions ---------------------------------------------------------

    @initialize(rng=run_rngs())
    def the_run_draws_its_random_source(self, rng: random.Random) -> None:
        self.rng = rng

    @rule()
    def start(self) -> None:
        async def step() -> ProbeId:
            async with await connect(TEST_URL) as conn, transaction(conn):
                probe_id = await start_probe(conn, ACTOR, self.now, self.rng)
            return probe_id

        self.seen[self.run(step())] = ProbeState.STARTED

    @rule(data=strategies.data())
    def run_a_delivery(self, data: strategies.DataObject) -> None:
        candidates = self.run(find_candidates(self.worker, self.now, 50))
        if not candidates:
            return
        candidate = data.draw(strategies.sampled_from(candidates))
        result = self.run(
            run_one(self.worker, NO_HTTP, ENV, KEYS, candidate, self.now, self.rng)
        )
        assert not isinstance(result, Failed), result

    @rule(data=strategies.data())
    def run_any_open_delivery(self, data: strategies.DataObject) -> None:
        # Not only the oldest per aggregate: a worker with an out-of-date
        # candidate list tries whatever it saw.
        open_deliveries = self.run(self._deliveries(handled=False))
        if not open_deliveries:
            return
        candidate = data.draw(strategies.sampled_from(open_deliveries))
        result = self.run(
            run_one(self.worker, NO_HTTP, ENV, KEYS, candidate, self.now, self.rng)
        )
        assert not isinstance(result, Failed), result

    @rule(data=strategies.data())
    def crash_mid_delivery(self, data: strategies.DataObject) -> None:
        candidates = self.run(find_candidates(self.worker, self.now, 50))
        if not candidates:
            return
        candidate = data.draw(strategies.sampled_from(candidates))

        async def step() -> None:
            crashing = await connect(TEST_URL)
            async with transaction(crashing):
                await handle_delivery(
                    crashing,
                    candidate,
                    local_consumer(candidate),
                    ENV,
                    self.now,
                    self.rng,
                )
                await crash(crashing)  # dies before COMMIT

        self.run(step())

    @rule(data=strategies.data())
    def crash_holding_the_delivery(self, data: strategies.DataObject) -> None:
        candidates = self.run(find_candidates(self.worker, self.now, 50))
        if not candidates:
            return
        candidate = data.draw(strategies.sampled_from(candidates))

        async def step() -> None:
            crashing = await connect(TEST_URL)
            async with transaction(crashing):
                await crashing.execute(
                    "SELECT 1 FROM outbox_delivery"
                    " WHERE message_id = %(message_id)s"
                    " AND consumer = %(consumer)s FOR UPDATE",
                    {
                        "message_id": candidate.message_id,
                        "consumer": candidate.consumer,
                    },
                )
                await crash(crashing)

        self.run(step())

    @rule(data=strategies.data())
    def redeliver_a_handled_message(self, data: strategies.DataObject) -> None:
        handled = self.run(self._deliveries(handled=True))
        if not handled:
            return
        candidate = data.draw(strategies.sampled_from(handled))
        result = self.run(
            run_one(self.worker, NO_HTTP, ENV, KEYS, candidate, self.now, self.rng)
        )
        assert result == Skipped("already_handled"), result

    @precondition(lambda self: len(self.seen) > 0)
    @rule(data=strategies.data())
    def producer_repeats_a_fact(self, data: strategies.DataObject) -> None:
        probe_id = data.draw(strategies.sampled_from(list(self.seen)))

        async def step() -> None:
            async with await connect(TEST_URL) as conn, transaction(conn):
                await append_fact(
                    conn, ProbeStartedV1(probe_id=probe_id), ACTOR, self.now, self.rng
                )

        self.run(step())

    @rule(seconds=strategies.integers(min_value=0, max_value=120))
    def clock_moves(self, seconds: int) -> None:
        self.now += timedelta(seconds=seconds)

    # --- checks after every action ---------------------------------------

    @invariant()
    def every_stored_moment_lies_within_the_run(self) -> None:
        self.run(check_moments(self.worker, T0, self.now))

    @invariant()
    def the_trace_holds_the_state(self) -> None:
        if replay.tracing():
            replay.write_table_digests(self.run(table_digests_async(self.worker)))

    @invariant()
    def states_only_move_forward(self) -> None:
        states = self.run(self._states())
        assert set(states) == set(self.seen)
        for probe_id, state in states.items():
            assert ORDER.index(state) >= ORDER.index(self.seen[probe_id])
            self.seen[probe_id] = state

    @invariant()
    def each_probe_is_echoed_at_most_once(self) -> None:
        for count in self.run(self._echo_counts()).values():
            assert count <= 1

    @invariant()
    def no_advisory_lock_is_left_held(self) -> None:
        assert self.run(self._advisory_locks()) == 0

    # --- queries ---------------------------------------------------------

    async def _states(self) -> dict[ProbeId, ProbeState]:
        cur = await self.worker.cursor(row_factory=class_row(_ProbeRow)).execute(
            "SELECT id, state::text AS state FROM probe ORDER BY id"
        )
        states: dict[ProbeId, ProbeState] = {}
        for probe in await cur.fetchall():
            states[probe.id] = ProbeState(probe.state)
        return states

    async def _echo_counts(self) -> dict[ProbeId, int]:
        cur = await self.worker.cursor(row_factory=class_row(_EchoCount)).execute(
            "SELECT aggregate_id, count(*) AS count FROM outbox"
            " WHERE message_type = 'probe_echoed'"
            " GROUP BY aggregate_id ORDER BY aggregate_id"
        )
        counts: dict[ProbeId, int] = {}
        for echoed in await cur.fetchall():
            counts[ProbeId(echoed.aggregate_id)] = echoed.count
        return counts

    async def _advisory_locks(self) -> int:
        return await one_value(
            self.worker,
            "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory'"
            " AND database = (SELECT oid FROM pg_database"
            " WHERE datname = current_database())",
            {},
            int,
        )

    async def _deliveries(self, handled: bool) -> list[Candidate]:
        cur = await self.worker.cursor(row_factory=class_row(_DeliveryRow)).execute(
            "SELECT d.message_id, d.consumer::text AS consumer, d.aggregate_id"
            " FROM outbox_delivery d"
            " WHERE (d.handled_at IS NOT NULL) = %(handled)s"
            " ORDER BY d.seq, d.consumer, d.message_id",
            {"handled": handled},
        )
        deliveries: list[Candidate] = []
        for delivery in await cur.fetchall():
            deliveries.append(
                Candidate(
                    message_id=delivery.message_id,
                    consumer=ConsumerName(delivery.consumer),
                    aggregate_type=AggregateType.PROBE,
                    aggregate_id=delivery.aggregate_id,
                )
            )
        return deliveries

    async def _drain_and_check(self) -> None:
        # Faults off, clock far ahead: everything due must now complete.
        self.now += timedelta(days=1)
        for _ in range(1000):
            candidates = await find_candidates(self.worker, self.now, 50)
            if not candidates:
                break
            for candidate in candidates:
                result = await run_one(
                    self.worker, NO_HTTP, ENV, KEYS, candidate, self.now, self.rng
                )
                assert not isinstance(result, Failed), result
        states = await self._states()
        for state in states.values():
            assert state == ProbeState.FINISHED
        echo_counts = await self._echo_counts()
        for probe_id in states:
            assert echo_counts.get(probe_id) == 1
        unfinished = await one_value(
            self.worker,
            "SELECT count(*) FROM outbox_delivery"
            " WHERE handled_at IS NULL OR last_error IS NOT NULL",
            {},
            int,
        )
        assert unfinished == 0
        assert await self._advisory_locks() == 0
        await check_moments(self.worker, T0, self.now)
        if replay.tracing():
            replay.write_table_digests(await table_digests_async(self.worker))


def test_probe_flow_survives_any_order_of_steps_crashes_and_repeats(
    migrated_test_database: str,
    hypothesis_profile: Profile,
) -> None:
    replay.run_machine(
        ProbeFlow,
        settings(max_examples=examples(hypothesis_profile, 100), deadline=None),
    )
