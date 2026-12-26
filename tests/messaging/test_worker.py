import asyncio
import random
import uuid
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from messaging_kit.outcome import Applied, Failed, Ran, Skipped, Stale
from messaging_kit.postgresql import try_lock_aggregate
from postgresql_kit.connection import transaction

from mor.audit import Actor, ActorKind
from mor.db.connect import Connection, connect
from mor.ids import ActorId, CheckoutSessionId, MerchantId, OrderId, ProbeId
from mor.messaging.delivery import Candidate
from mor.messaging.facts import AggregateType, OrderPaidV1, ProbeStartedV1
from mor.messaging.routing import ConsumerName
from mor.messaging.store import append_fact
from mor.messaging.worker import drain_once, find_candidates, handle_delivery, run_one
from mor.probe.flow import probe_state, start_probe
from mor.probe.records import ProbeState
from tests.helpers import (
    ENV,
    KEYS,
    NO_HTTP,
    advisory_locks_held,
    count_rows,
    crash,
    local_consumer,
)


NOW = datetime(2026, 11, 16, 9, 30, tzinfo=UTC)
CLI = Actor(ActorKind.SYSTEM, ActorId("test"))


async def _start(url: str, rng: random.Random) -> ProbeId:
    async with await connect(url) as conn, transaction(conn):
        probe_id = await start_probe(conn, CLI, NOW, rng)
    return probe_id


async def _state(url: str, probe_id: ProbeId) -> ProbeState | None:
    async with await connect(url) as conn:
        return await probe_state(conn, probe_id)


def _echo_candidate(message_id: uuid.UUID, probe_id: ProbeId) -> Candidate:
    return Candidate(
        message_id=message_id,
        consumer=ConsumerName.PROBE_ECHO,
        aggregate_type=AggregateType.PROBE,
        aggregate_id=probe_id,
    )


async def _only_candidate(conn: Connection, now: datetime) -> Candidate:
    candidates = await find_candidates(conn, now, 10)
    assert len(candidates) == 1
    return candidates[0]


def test_worker_takes_a_probe_through_both_steps(
    database_url: str, rng: random.Random
) -> None:
    async def scenario() -> None:
        probe_id = await _start(database_url, rng)
        async with await connect(database_url) as worker:
            first = await drain_once(worker, NO_HTTP, ENV, KEYS, NOW, rng)
            assert first == [Ran(Applied())]
            assert await _state(database_url, probe_id) == ProbeState.ECHOED
            second = await drain_once(worker, NO_HTTP, ENV, KEYS, NOW, rng)
            assert second == [Ran(Applied())]
            assert await drain_once(worker, NO_HTTP, ENV, KEYS, NOW, rng) == []
        assert await _state(database_url, probe_id) == ProbeState.FINISHED
        assert await count_rows(database_url, "SELECT count(*) FROM outbox") == 2
        assert await count_rows(database_url, "SELECT count(*) FROM inbox") == 2
        assert await advisory_locks_held(database_url) == 0

    asyncio.run(scenario())


def test_one_facts_deliveries_are_found_in_their_consumers_order(
    database_url: str, rng: random.Random
) -> None:
    async def scenario() -> None:
        fact = OrderPaidV1(
            order_id=OrderId(uuid.UUID(int=1)),
            checkout_session_id=CheckoutSessionId(uuid.UUID(int=2)),
            merchant_id=MerchantId(uuid.UUID(int=3)),
        )
        async with await connect(database_url) as conn:
            async with transaction(conn):
                await append_fact(conn, fact, CLI, NOW, rng)
            async with transaction(conn):
                # Behind the others in the table and in the index on this column.
                await conn.execute(
                    "UPDATE outbox_delivery SET not_before = %(later)s"
                    " WHERE consumer = 'invoice_issue'",
                    {"later": NOW + timedelta(seconds=1)},
                )
            found = await find_candidates(conn, NOW + timedelta(seconds=1), 10)
        assert [candidate.consumer for candidate in found] == [
            ConsumerName.INVOICE_ISSUE,
            ConsumerName.SETTLEMENT_LINE_BOOK,
            ConsumerName.SHIPMENT_CREATE,
        ]

    asyncio.run(scenario())


def test_a_handled_delivery_is_not_run_again(
    database_url: str, rng: random.Random
) -> None:
    async def scenario() -> None:
        await _start(database_url, rng)
        async with await connect(database_url) as worker:
            candidate = await _only_candidate(worker, NOW)
            assert await run_one(
                worker, NO_HTTP, ENV, KEYS, candidate, NOW, rng
            ) == Ran(Applied())
            # Picked before the run finished, as a second worker would have.
            assert await run_one(
                worker, NO_HTTP, ENV, KEYS, candidate, NOW, rng
            ) == Skipped("already_handled")
        count = await count_rows(database_url, "SELECT count(*) FROM outbox")
        assert count == 2

    asyncio.run(scenario())


def test_a_later_fact_of_one_aggregate_may_run_first_and_the_other_is_stale(
    database_url: str,
    rng: random.Random,
) -> None:
    async def scenario() -> None:
        probe_id = await _start(database_url, rng)
        # The same fact appended again, as a producer retrying would.
        async with await connect(database_url) as conn, transaction(conn):
            repeat_id = await append_fact(
                conn, ProbeStartedV1(probe_id=probe_id), CLI, NOW, rng
            )
        repeat = _echo_candidate(repeat_id, probe_id)
        async with await connect(database_url) as worker:
            candidates = await find_candidates(worker, NOW, 10)
            assert len(candidates) == 2
            first = candidates[0]
            assert first.message_id != repeat_id
            # No order per aggregate: the later one runs, the older is stale.
            assert await run_one(worker, NO_HTTP, ENV, KEYS, repeat, NOW, rng) == Ran(
                Applied()
            )
            assert await run_one(worker, NO_HTTP, ENV, KEYS, first, NOW, rng) == Ran(
                Stale()
            )
        echoed = "SELECT count(*) FROM outbox WHERE message_type = 'probe_echoed'"
        assert await count_rows(database_url, echoed) == 1

    asyncio.run(scenario())


def test_two_aggregates_proceed_independently(
    database_url: str, rng: random.Random
) -> None:
    async def scenario() -> None:
        first = await _start(database_url, rng)
        second = await _start(database_url, rng)
        async with await connect(database_url) as worker:
            results = await drain_once(worker, NO_HTTP, ENV, KEYS, NOW, rng)
        assert results == [Ran(Applied()), Ran(Applied())]
        assert await _state(database_url, first) == ProbeState.ECHOED
        assert await _state(database_url, second) == ProbeState.ECHOED

    asyncio.run(scenario())


def test_a_failing_consumer_is_retried_later_and_holds_only_its_aggregate(
    database_url: str,
    rng: random.Random,
) -> None:
    async def scenario() -> None:
        broken = await _start(database_url, rng)
        healthy = await _start(database_url, rng)
        # A real fault, not a patched function: the probe's row is gone.
        async with await connect(database_url) as conn, transaction(conn):
            await conn.execute(
                "DELETE FROM probe WHERE id = %(probe_id)s", {"probe_id": broken}
            )
        async with await connect(database_url) as worker:
            results = await drain_once(worker, NO_HTTP, ENV, KEYS, NOW, rng)
            assert len(results) == 2
            failed = results[0]
            assert isinstance(failed, Failed)
            # The delivery row names the aggregate; the error, the read
            # that found nothing.
            assert "FROM probe WHERE id" in failed.error
            assert failed.not_before == NOW + timedelta(seconds=2)
            assert results[1] == Ran(Applied())
            assert await _state(database_url, healthy) == ProbeState.ECHOED

            # The row is put back; before not_before nothing is due for it.
            async with await connect(database_url) as conn, transaction(conn):
                await conn.execute(
                    "INSERT INTO probe (id, state, created_at)"
                    " VALUES (%(id)s, 'started', %(created_at)s)",
                    {"id": broken, "created_at": NOW},
                )
            soon = NOW + timedelta(seconds=1)
            pending = await find_candidates(worker, soon, 10)
            assert broken not in [c.aggregate_id for c in pending]
            later = NOW + timedelta(seconds=3)
            # The broken probe's echo, on its retry, and the healthy finish.
            assert await drain_once(worker, NO_HTTP, ENV, KEYS, later, rng) == [
                Ran(Applied()),
                Ran(Applied()),
            ]
        assert await _state(database_url, broken) == ProbeState.ECHOED

    asyncio.run(scenario())


def test_a_worker_skips_a_delivery_another_holds_until_it_dies(
    database_url: str,
    rng: random.Random,
) -> None:
    async def scenario() -> None:
        probe_id = await _start(database_url, rng)
        async with await connect(database_url) as worker:
            candidate = await _only_candidate(worker, NOW)
            other = await connect(database_url)
            async with transaction(other):
                await other.execute(
                    "SELECT 1 FROM outbox_delivery WHERE message_id = %(message_id)s"
                    " FOR UPDATE",
                    {"message_id": candidate.message_id},
                )
                assert await run_one(
                    worker, NO_HTTP, ENV, KEYS, candidate, NOW, rng
                ) == Skipped("busy")
                # The holder's connection dies: no timeout, the lock is gone.
                await crash(other)
            assert await run_one(
                worker, NO_HTTP, ENV, KEYS, candidate, NOW, rng
            ) == Ran(Applied())
        assert await _state(database_url, probe_id) == ProbeState.ECHOED

    asyncio.run(scenario())


def test_a_local_consumer_runs_while_another_holds_its_aggregate(
    database_url: str,
    rng: random.Random,
) -> None:
    """The aggregate's advisory lock is for effects mid-call; a local
    consumer locks its own rows and does not wait for it."""

    async def scenario() -> None:
        probe_id = await _start(database_url, rng)
        async with await connect(database_url) as worker:
            candidate = await _only_candidate(worker, NOW)
            other = await connect(database_url)
            assert await try_lock_aggregate(other, candidate)
            assert await run_one(
                worker, NO_HTTP, ENV, KEYS, candidate, NOW, rng
            ) == Ran(Applied())
            await crash(other)
        assert await _state(database_url, probe_id) == ProbeState.ECHOED

    asyncio.run(scenario())


def test_a_crash_before_commit_leaves_nothing_and_frees_the_delivery(
    database_url: str,
    rng: random.Random,
) -> None:
    async def scenario() -> None:
        probe_id = await _start(database_url, rng)
        crashing = await connect(database_url)
        candidate = await _only_candidate(crashing, NOW)
        async with transaction(crashing):
            assert await handle_delivery(
                crashing, candidate, local_consumer(candidate), ENV, NOW, rng
            ) == Ran(Applied())
            await crash(crashing)  # dies before COMMIT

        assert await _state(database_url, probe_id) == ProbeState.STARTED
        assert await advisory_locks_held(database_url) == 0
        async with await connect(database_url) as worker:
            assert await run_one(
                worker, NO_HTTP, ENV, KEYS, candidate, NOW, rng
            ) == Ran(Applied())
        echoed = "SELECT count(*) FROM outbox WHERE message_type = 'probe_echoed'"
        assert await count_rows(database_url, echoed) == 1

    asyncio.run(scenario())


def test_database_refuses_reopening_a_handled_delivery_or_editing_a_fact(
    database_url: str,
    rng: random.Random,
) -> None:
    async def scenario() -> None:
        await _start(database_url, rng)
        async with await connect(database_url) as worker:
            await drain_once(worker, NO_HTTP, ENV, KEYS, NOW, rng)
        for statement, message in [
            (b"UPDATE outbox_delivery SET handled_at = NULL", "already handled"),
            (b"DELETE FROM outbox_delivery", "never deleted"),
            (b"UPDATE outbox SET payload = '{}'", "append-only"),
            (b"DELETE FROM inbox", "append-only"),
        ]:
            async with await connect(database_url) as conn:
                with pytest.raises(psycopg.errors.RaiseException, match=message):
                    async with transaction(conn):
                        await conn.execute(statement)

    asyncio.run(scenario())
