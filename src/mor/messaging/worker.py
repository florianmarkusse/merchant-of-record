"""The worker: runs due deliveries, in no particular order.

    uv run python -m mor.messaging.worker      # DATABASE_URL, default mor_dev

docs/design-messaging.md §4: pick due deliveries, lock the delivery row
(skip it if another worker has it), run the consumer, mark it handled.
An effect consumer also holds the session advisory lock on the fact's
aggregate from `prepare` to `complete`, across its vendor call.
Consumers take facts in any order. A lock guards; time only decides when
to try again (`not_before`)."""

import argparse
import asyncio
import os
import random
import signal
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx2
import messaging_kit.postgresql
import watchfiles
from conventions_core.dates import nato_minute
from messaging_kit.outcome import Failed, Ran, RunResult, Skipped
from messaging_kit.timing import idle_wait
from postgresql_kit.connection import transaction
from watchfiles import PythonFilter
from watchfiles.main import FileChange

from mor.config import Environment, Settings, load_settings
from mor.db.connect import Connection, connect
from mor.hosts.looking import LookAtHost, on_this_machine, over_network
from mor.messaging import consumers
from mor.messaging.delivery import Candidate, EffectRun
from mor.messaging.facts import decode
from mor.messaging.routing import Effect, Local, LocalConsumer, consumer_kind
from mor.sealed import SecretKeys


# An idle worker waits for a NOTIFY on channel `outbox_delivery`
# (0003_delivery_notify.sql), for the next retry to come due, or at most this
# long: notifications sent while no worker listens are not kept, so polling
# stays as the fallback.
FALLBACK_POLL = timedelta(seconds=5)
SOURCE = Path(__file__).resolve().parent.parent.parent  # src/, watched outside prod


async def find_candidates(
    conn: Connection, now: datetime, limit: int
) -> list[Candidate]:
    """Unhandled deliveries that are due, oldest first; one fact's in the
    order its consumers stand in their enum. Reading only: the delivery's row
    lock decides who runs it."""
    return await messaging_kit.postgresql.find_candidates(
        conn, now, limit, row_type=Candidate
    )


async def handle_delivery(
    conn: Connection,
    candidate: Candidate,
    consumer: LocalConsumer,
    environment: Environment,
    now: datetime,
    rng: random.Random,
) -> Ran | Skipped:
    """A local consumer's delivery, in the caller's transaction, under the
    delivery's row lock. Never commits."""
    fact = await messaging_kit.postgresql.open_delivery(conn, candidate, now, decode)
    if isinstance(fact, Skipped):
        return fact
    outcome = await consumers.run_local(conn, consumer, fact, environment, now, rng)
    await messaging_kit.postgresql.finish_delivery(conn, candidate, now)
    return Ran(outcome)


async def run_one(
    conn: Connection,
    http: httpx2.AsyncClient,
    environment: Environment,
    secret_keys: SecretKeys,
    candidate: Candidate,
    now: datetime,
    rng: random.Random,
    look_at_host: LookAtHost = on_this_machine,
) -> RunResult:
    """Run one delivery. A local consumer runs in one transaction under the
    delivery's row lock and locks the rows it changes. An effect consumer
    spans commits, so it also holds the aggregate's advisory lock: without
    it a second worker's `prepare` would take a call still in flight for a
    dead one. `conn` is the worker's own connection, held for its life. Only the
    worker of prod looks at merchants' own addresses over the network."""
    match consumer_kind(candidate.consumer):
        case Local(consumer=local):
            try:
                async with transaction(conn):
                    return await handle_delivery(
                        conn, candidate, local, environment, now, rng
                    )
            except Exception as error:
                return await _record_failure(conn, candidate, repr(error), now)
        case Effect(consumer=effect):
            if not await messaging_kit.postgresql.try_lock_aggregate(conn, candidate):
                return Skipped("busy")
            try:
                # Its own short transaction: the advisory lock keeps every
                # other worker off this delivery until the consumer ends it.
                async with transaction(conn):
                    fact = await messaging_kit.postgresql.open_delivery(
                        conn, candidate, now, decode
                    )
                if isinstance(fact, Skipped):
                    return fact
                run = EffectRun(
                    conn=conn,
                    http=http,
                    environment=environment,
                    secret_keys=secret_keys,
                    look_at_host=look_at_host,
                    candidate=candidate,
                    now=now,
                    rng=rng,
                )
                return await consumers.run_effect(run, effect, fact)
            except Exception as error:
                return await _record_failure(conn, candidate, repr(error), now)
            finally:
                await messaging_kit.postgresql.unlock_aggregate(conn, candidate)


async def _record_failure(
    conn: Connection, candidate: Candidate, error: str, now: datetime
) -> Failed:
    async with transaction(conn):
        not_before = await messaging_kit.postgresql.defer_delivery(
            conn, candidate, error, now
        )
    return Failed(error, not_before)


async def drain_once(
    conn: Connection,
    http: httpx2.AsyncClient,
    environment: Environment,
    secret_keys: SecretKeys,
    now: datetime,
    rng: random.Random,
    limit: int = 100,
    look_at_host: LookAtHost = on_this_machine,
) -> list[RunResult]:
    """Try each due candidate once. Returns what happened to each."""
    results: list[RunResult] = []
    for candidate in await find_candidates(conn, now, limit):
        results.append(
            await run_one(
                conn,
                http,
                environment,
                secret_keys,
                candidate,
                now,
                rng,
                look_at_host,
            )
        )
    return results


async def run_worker(settings: Settings, fallback_poll: timedelta) -> None:
    """Drain until nothing runs, then wait for a notification, the next
    retry or the fallback poll. Runs until cancelled or killed: a step in
    flight rolls back, and its advisory lock goes with the connection."""
    match settings.environment:
        case Environment.PROD:
            look_at_host = over_network(settings)
        case Environment.DEV | Environment.TEST:
            look_at_host = on_this_machine
    async with (
        await connect(settings.database_url) as conn,
        httpx2.AsyncClient() as http,
    ):
        await messaging_kit.postgresql.listen(conn)
        while True:
            now = datetime.now(UTC)
            rng = random.SystemRandom()
            results = await drain_once(
                conn,
                http,
                settings.environment,
                settings.secret_keys,
                now,
                rng,
                look_at_host=look_at_host,
            )
            ran = False
            for result in results:
                if isinstance(result, Failed):
                    retry_at = nato_minute(result.not_before)
                    print(f"failed: {result.error}; retry at {retry_at}")
                if isinstance(result, Ran):
                    ran = True
            if not ran:
                retry_at = await messaging_kit.postgresql.next_retry_at(conn, now)
                await messaging_kit.postgresql.wait_for_work(
                    conn, idle_wait(now, retry_at, fallback_poll)
                )


def _run(settings: Settings) -> None:
    """One worker process. Started by watchfiles outside prod, which stops
    it with SIGINT on a change: a crash the worker is built to survive."""
    # A shell's background job starts with SIGINT ignored, and children
    # keep that: the worker would then only stop when killed (seen
    # 19-Nov-2026). Python's own handler makes SIGINT stop it again.
    signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        asyncio.run(run_worker(settings, FALLBACK_POLL))
    except KeyboardInterrupt:  # Ctrl-C, or a reload
        pass


def _reloading(changes: set[FileChange]) -> None:
    paths: list[str] = []
    for _change, path in changes:
        paths.append(Path(path).relative_to(SOURCE).as_posix())
    print(f"worker: {', '.join(sorted(paths))} changed, restarting", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="BorderTabby outbox worker.")
    parser.add_argument(
        "--no-reload",
        action="store_true",
        help="Run directly without watchfiles (for systemd units outside prod).",
    )
    args = parser.parse_args(sys.argv[1:])
    settings = load_settings(os.environ)
    if settings.environment == Environment.PROD or args.no_reload:
        _run(settings)
    else:
        # Restarted on a change under src/; a reload does not migrate,
        # load markets or seed.
        watchfiles.run_process(
            SOURCE,
            target=_run,
            args=(settings,),
            watch_filter=PythonFilter(),
            callback=_reloading,
        )
