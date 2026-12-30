"""A merchant's own address, from asking for it to serving it (docs/design-in-shop.md
§3). What the merchant does comes under its row lock (`LockedEntry`); the rest is one
effect consumer that looks at the name:

    host_look_due (scheduled) ┐
    host_doubted (at once)    ┴▶ host_look: record and page ─▶ the next one due

A look changes nothing outside, so it has no request row and no duplicate guard. One
without an answer says nothing, and is tried again. Never commits."""

import random
from dataclasses import dataclass
from datetime import datetime, timedelta

import httpx2
from messaging_kit.outcome import Applied, Done, NoCall, RetryLater, Stale, StepResult

from mor.audit import Actor, ActorKind
from mor.catalog.entering import LockedEntry
from mor.config import Environment
from mor.db.connect import Connection
from mor.hosts.looking import (
    LeadsElsewhere,
    Look,
    LookAtHost,
    NoAnswer,
    NotOpen,
    Opens,
)
from mor.hosts.records import HostFinding, HostState, HostUse, LockedHost, MerchantHost
from mor.hosts.store import (
    HeldBy,
    hold,
    hosts_of,
    insert_host,
    lock_host,
    move,
    note_look,
)
from mor.ids import ActorId, HostName
from mor.messaging.facts import HostDoubtedV1, HostLookDueV1
from mor.messaging.store import append_fact


LOOKER = Actor(ActorKind.SYSTEM, ActorId("host_look"))


# --- what the merchant does ----------------------------------------------------------


@dataclass(frozen=True)
class Asked:
    pass


@dataclass(frozen=True)
class HasOne:
    """It has an address for that use: it takes that one away first."""


@dataclass(frozen=True)
class HasOtherUse:
    """The name is its address for the other use, and a record leads to one alone."""


async def _one_of(
    conn: Connection, entry: LockedEntry, used_for: HostUse
) -> MerchantHost | None:
    for host in await hosts_of(conn, entry.merchant_id):
        if host.used_for == used_for:
            return host
    return None


async def ask_for_host(
    conn: Connection,
    entry: LockedEntry,
    host: HostName,
    used_for: HostUse,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> Asked | HasOne | HasOtherUse:
    """Whether the name is the merchant's only its record shows, so nobody hears here
    that another merchant asked for it."""
    for held in await hosts_of(conn, entry.merchant_id):
        if held.used_for == used_for:
            return HasOne()
        if held.host == host:
            return HasOtherUse()
    host_id = await insert_host(
        conn, entry.merchant_id, host, used_for, actor, now, rng
    )
    await append_fact(conn, HostLookDueV1(host_id, 1), actor, now, rng)
    return Asked()


@dataclass(frozen=True)
class NotThere:
    """That address was taken away before."""


async def look_now(
    conn: Connection,
    entry: LockedEntry,
    host: str,
    used_for: HostUse,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> Asked | NotThere:
    """`host`: the one the page showed."""
    held = await _one_of(conn, entry, used_for)
    if held is None or held.host != host:
        return NotThere()
    await append_fact(conn, HostDoubtedV1(held.id), actor, now, rng)
    return Asked()


@dataclass(frozen=True)
class Ended:
    pass


async def end_host(
    conn: Connection,
    entry: LockedEntry,
    host: str,
    used_for: HostUse,
    actor: Actor,
    now: datetime,
) -> Ended | NotThere:
    held = await _one_of(conn, entry, used_for)
    if held is None or held.host != host:
        return NotThere()
    await move(conn, await lock_host(conn, held.id), HostState.ENDED, actor, now)
    return Ended()


# --- looking -------------------------------------------------------------------------


@dataclass(frozen=True)
class Looking:
    wanted: HostLookDueV1 | HostDoubtedV1
    look_at_host: LookAtHost


@dataclass(frozen=True)
class LookCall:
    host: LockedHost
    look_at_host: LookAtHost


def _is_wanted(wanted: HostLookDueV1 | HostDoubtedV1, host: LockedHost) -> bool:
    if host.state == HostState.ENDED:
        return False
    match wanted:
        case HostLookDueV1(look_number=number):
            return host.look_number == number
        case HostDoubtedV1():
            return True


def next_look_after(state: HostState, since: timedelta) -> timedelta:
    """`since`: how long it has had that state. A merchant that just set its record sits
    waiting; one that never will is asked about once a day."""
    match state:
        case HostState.SERVING | HostState.ENDED:
            return timedelta(days=1)
        case HostState.ASKED | HostState.POINTING:
            if since < timedelta(hours=1):
                return timedelta(minutes=1)
            if since < timedelta(days=3):
                return timedelta(minutes=10)
            return timedelta(days=1)


async def prepare_look(
    conn: Connection, looking: Looking, now: datetime, rng: random.Random
) -> NoCall | LookCall:
    host = await lock_host(conn, looking.wanted.merchant_host_id)
    if not _is_wanted(looking.wanted, host):
        return NoCall(Stale())
    return LookCall(host, looking.look_at_host)


async def call_look(
    http: httpx2.AsyncClient, environment: Environment, call: LookCall
) -> Look:
    return await call.look_at_host(http, call.host.host, call.host.dns_label)


async def complete_look(
    conn: Connection,
    looking: Looking,
    call: LookCall,
    look: Look,
    now: datetime,
    rng: random.Random,
) -> StepResult:
    host = await lock_host(conn, looking.wanted.merchant_host_id)
    if not _is_wanted(looking.wanted, host):
        return Done(Stale())  # its merchant took it away meanwhile
    found: str | None = None
    match look:
        case NoAnswer(detail=detail):
            return RetryLater(detail)
        case LeadsElsewhere(found=found):
            finding = HostFinding.ELSEWHERE
            state = HostState.ASKED
        case NotOpen():
            finding = HostFinding.NOT_OPEN
            # One that serves goes on: its page may be slow for a moment.
            serves = host.state == HostState.SERVING
            state = HostState.SERVING if serves else HostState.POINTING
        case Opens():
            finding = HostFinding.OPEN
            state = HostState.SERVING
    match state:
        case HostState.ASKED:
            await move(conn, host, state, LOOKER, now)
        case HostState.POINTING | HostState.SERVING:
            held = await hold(conn, host, state, LOOKER, now)
            if isinstance(held, HeldBy):
                # A record names one merchant, so the other's leads elsewhere by now.
                finding, state = HostFinding.ANOTHERS, host.state
                await append_fact(conn, HostDoubtedV1(held.host_id), LOOKER, now, rng)
    number = await note_look(conn, host, finding, found, now)
    changed_at = host.changed_at if state == host.state else now
    await append_fact(
        conn,
        HostLookDueV1(host.id, number),
        LOOKER,
        now,
        rng,
        deliver_at=now + next_look_after(state, now - changed_at),
    )
    return Done(Applied())
