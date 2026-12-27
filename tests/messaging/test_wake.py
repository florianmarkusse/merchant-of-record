"""Idle workers wake on NOTIFY, on the next retry, or on the fallback poll."""

import asyncio
import contextlib
import random
from datetime import UTC, datetime, timedelta

import conventions_core.tasks
from conventions_core.tasks import Handle
from messaging_kit.outcome import Failed
from messaging_kit.postgresql import listen, next_retry_at, wait_for_work
from messaging_kit.postgresql_sql import NEXT_RETRY_AT_SQL
from postgresql_kit.connection import transaction
from postgresql_kit.rows import has_row

from mor.audit import Actor, ActorKind
from mor.config import Settings
from mor.db.connect import Connection, connect
from mor.ids import ActorId
from mor.messaging.facts import ProbeStartedV1
from mor.messaging.store import append_fact
from mor.messaging.worker import drain_once, run_worker
from mor.probe.flow import probe_state, start_probe
from mor.probe.records import ProbeState
from tests.helpers import ENV, KEYS, NO_HTTP


NOW = datetime(2026, 11, 17, 9, 30, tzinfo=UTC)
LONG_AGO = datetime(2020, 1, 1, tzinfo=UTC)
ACTOR = Actor(ActorKind.SYSTEM, ActorId("test"))


def test_next_retry_counts_only_deliveries_that_could_run_next(
    database_url: str,
    rng: random.Random,
) -> None:
    async def scenario() -> None:
        async with await connect(database_url) as worker:
            assert await next_retry_at(worker, NOW) is None
            async with await connect(database_url) as conn, transaction(conn):
                probe_id = await start_probe(conn, ACTOR, NOW, rng)
                await conn.execute(
                    "DELETE FROM probe WHERE id = %(probe_id)s", {"probe_id": probe_id}
                )
            results = await drain_once(worker, NO_HTTP, ENV, KEYS, NOW, rng)
            assert len(results) == 1 and isinstance(results[0], Failed)
            # A second fact for the same probe is due now but waits behind
            # the failed one: it must not make the idle wait zero.
            async with await connect(database_url) as conn, transaction(conn):
                await append_fact(
                    conn, ProbeStartedV1(probe_id=probe_id), ACTOR, NOW, rng
                )
            assert await next_retry_at(worker, NOW) == NOW + timedelta(seconds=2)

    asyncio.run(scenario())


def test_a_delivery_committed_before_the_wait_ends_it(
    database_url: str, rng: random.Random
) -> None:
    """Once a worker listens, a delivery that commits before it waits is not
    missed. One that commits during the wait: the running worker, below."""

    async def scenario() -> bool:
        async with await connect(database_url) as worker:
            await listen(worker)
            async with await connect(database_url) as conn, transaction(conn):
                await start_probe(conn, ACTOR, NOW, rng)
            return await wait_for_work(worker, timedelta(seconds=10))

    assert asyncio.run(scenario()) is True


def test_a_rolled_back_delivery_wakes_nobody(
    database_url: str, rng: random.Random
) -> None:
    async def scenario() -> bool:
        async with await connect(database_url) as worker:
            await listen(worker)
            async with await connect(database_url) as conn:
                async with transaction(conn) as tx:
                    await start_probe(conn, ACTOR, NOW, rng)
                    tx.force_rollback = True
            return await wait_for_work(worker, timedelta(seconds=0.3))

    assert asyncio.run(scenario()) is False


async def _until_idle(conn: Connection, worker: Handle[None]) -> None:
    """Until the worker has found nothing to run and read when to look again,
    the last thing it asks before it waits. The count only ends a test whose
    worker never gets there."""
    for _ in range(100_000):
        if await has_row(
            conn,
            "SELECT 1 FROM pg_stat_activity WHERE datname = current_database()"
            " AND state = 'idle' AND query LIKE %(asked)s",
            {"asked": NEXT_RETRY_AT_SQL.partition("%(")[0] + "%"},
        ):
            return
        assert not conventions_core.tasks.ended(worker), "the worker ended"
    raise AssertionError("the worker never went idle")


def test_a_running_worker_wakes_for_a_new_probe_without_its_fallback_poll(
    database_url: str,
    rng: random.Random,
) -> None:
    async def scenario() -> ProbeState | None:
        tasks = conventions_core.tasks.plain()
        worker = tasks["spawn"](
            "worker",
            run_worker(
                Settings(
                    environment=ENV,
                    database_url=database_url,
                    self_url="http://mor",
                    fake_psp_origin="http://psp.mor",
                    storefront_origin="http://{slug}.shops.mor",
                    secret_keys=KEYS,
                ),
                timedelta(days=1),
            ),
        )
        async with await connect(database_url) as conn:
            await _until_idle(conn, worker)
            async with transaction(conn):
                # Long past on the worker's own clock, so due at once.
                probe_id = await start_probe(conn, ACTOR, LONG_AGO, rng)
            state: ProbeState | None = None
            for _ in range(100_000):  # only ends a test whose worker sleeps on
                state = await probe_state(conn, probe_id)
                if state == ProbeState.FINISHED:
                    break
        conventions_core.tasks.cancel(worker)
        await tasks["wait_any"]("the worker's end", [worker])
        with contextlib.suppress(asyncio.CancelledError):
            tasks["result"](worker)
        return state

    assert asyncio.run(scenario()) == ProbeState.FINISHED
