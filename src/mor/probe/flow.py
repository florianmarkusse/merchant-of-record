"""The probe: a two-step flow through two local consumers.

    start_probe            → started   + probe_started
    probe_echo   on probe_started → echoed    + probe_echoed
    probe_finish on probe_echoed  → finished

It proves the worker runs and reaches the database (`python -m mor.probe`
after a deploy), and it is the flow the messaging fuzzer drives.
"""

import random
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from messaging_kit.outcome import Applied, ConsumerOutcome, Stale
from postgresql_kit.rows import maybe_value, one_row

from mor.audit import Actor, ActorKind
from mor.db.connect import Connection
from mor.ids import ActorId, ProbeId, new_uuid7
from mor.messaging.facts import ProbeEchoedV1, ProbeStartedV1
from mor.messaging.store import append_fact
from mor.probe.records import ProbeState


def after_echo(state: ProbeState) -> Literal[ProbeState.ECHOED] | Stale:
    match state:
        case ProbeState.STARTED:
            return ProbeState.ECHOED
        case ProbeState.ECHOED | ProbeState.FINISHED:
            return Stale()


def after_finish(state: ProbeState) -> Literal[ProbeState.FINISHED] | Stale:
    match state:
        case ProbeState.STARTED:
            # probe_echoed is written only by the step to echoed.
            raise AssertionError("probe_echoed for a probe still started")
        case ProbeState.ECHOED:
            return ProbeState.FINISHED
        case ProbeState.FINISHED:
            return Stale()


async def start_probe(
    conn: Connection, actor: Actor, now: datetime, rng: random.Random
) -> ProbeId:
    probe_id = ProbeId(new_uuid7(now, rng))
    await conn.execute(
        "INSERT INTO probe (id, state, created_at)"
        " VALUES (%(probe)s, 'started', %(now)s)",
        {"probe": probe_id, "now": now},
    )
    await append_fact(conn, ProbeStartedV1(probe_id=probe_id), actor, now, rng)
    return probe_id


async def probe_state(conn: Connection, probe_id: ProbeId) -> ProbeState | None:
    return await maybe_value(
        conn,
        "SELECT state FROM probe WHERE id = %(probe)s",
        {"probe": probe_id},
        ProbeState,
    )


@dataclass(frozen=True)
class LockedProbe:
    """A probe's row, read under its row lock."""

    id: ProbeId
    state: ProbeState


async def lock_probe(conn: Connection, probe_id: ProbeId) -> LockedProbe:
    return await one_row(
        conn,
        "SELECT id, state FROM probe WHERE id = %(probe)s FOR UPDATE",
        {"probe": probe_id},
        LockedProbe,
    )


async def echo(
    conn: Connection, probe: LockedProbe, now: datetime, rng: random.Random
) -> ConsumerOutcome:
    """Consumer `probe_echo`, on probe_started, the probe locked."""
    probe_id = probe.id
    match after_echo(probe.state):
        case Stale() as stale:
            return stale
        case ProbeState.ECHOED as new_state:
            await conn.execute(
                "UPDATE probe SET state = %(state)s, echoed_at = %(now)s"
                " WHERE id = %(probe)s",
                {"state": new_state.value, "now": now, "probe": probe_id},
            )
            await append_fact(
                conn,
                ProbeEchoedV1(probe_id=probe_id),
                Actor(ActorKind.SYSTEM, ActorId("probe_echo")),
                now,
                rng,
            )
            return Applied()


async def finish(
    conn: Connection, probe: LockedProbe, now: datetime
) -> ConsumerOutcome:
    """Consumer `probe_finish`, on probe_echoed, the probe locked."""
    probe_id = probe.id
    match after_finish(probe.state):
        case Stale() as stale:
            return stale
        case ProbeState.FINISHED as new_state:
            await conn.execute(
                "UPDATE probe SET state = %(state)s, finished_at = %(now)s"
                " WHERE id = %(probe)s",
                {"state": new_state.value, "now": now, "probe": probe_id},
            )
            return Applied()
