"""One delivery: one fact for one consumer. `Candidate` identifies a delivery
with this project's typed enums, and `run_steps` binds the HTTP client and
environment around `messaging_kit.postgresql.run_steps` so no row lock can be
held across a vendor call (design-messaging.md §6)."""

import random
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime

import httpx2
import messaging_kit.postgresql
from messaging_kit.outcome import Deferred, NoCall, Ran, StepResult
from postgresql_kit.connection import transaction

from mor.config import Environment
from mor.db.connect import Connection
from mor.hosts.looking import LookAtHost
from mor.messaging.facts import AggregateType
from mor.messaging.routing import ConsumerName
from mor.sealed import SecretKeys


@dataclass(frozen=True, kw_only=True)
class Candidate:
    """A due, unhandled delivery: one fact for one consumer."""

    message_id: uuid.UUID
    consumer: ConsumerName
    aggregate_type: AggregateType
    aggregate_id: uuid.UUID


@dataclass(frozen=True, kw_only=True)
class EffectRun:
    """What every effect consumer's run shares: the worker's connection
    and HTTP client, the environment, what opens our stored secrets,
    how it looks at a merchant's own address, the delivery, the moment and the
    random source. Built once by the table, handed to `run_steps`."""

    conn: Connection
    http: httpx2.AsyncClient
    environment: Environment
    secret_keys: SecretKeys
    look_at_host: LookAtHost
    candidate: Candidate
    now: datetime
    rng: random.Random


async def run_steps[S, C, R](
    run: EffectRun,
    subject: S,
    *,
    prepare: Callable[[Connection, S, datetime, random.Random], Awaitable[NoCall | C]],
    call: Callable[[httpx2.AsyncClient, Environment, C], Awaitable[R]],
    complete: Callable[
        [Connection, S, C, R, datetime, random.Random], Awaitable[StepResult]
    ],
) -> Ran | Deferred:
    """An effect consumer's run: `prepare` (commit), `call` with no
    transaction open, `complete` (commit), and `prepare` again while
    `complete` says `Again`. The delivery ends or is deferred in the
    transaction of the step that decides it. A crash between any two
    leaves the committed state for the next run's `prepare` to find.

    `subject` is what the fact is about (an id), narrowed by the table.
    The caller holds the aggregate's advisory lock, which keeps every
    other worker off this delivery across the commits."""

    async def _call(prepared: C) -> R:
        return await call(run.http, run.environment, prepared)

    return await messaging_kit.postgresql.run_steps(
        run.conn,
        run.candidate,
        subject,
        run.now,
        run.rng,
        transaction=transaction,
        prepare=prepare,
        call=_call,
        complete=complete,
    )
