"""Merchants' own addresses and their states (docs/design-in-shop.md §3). A merchant's
forms hold its row lock, then the address's; a look holds the address's alone. Never
commits.

    asked ─▶ pointing ─▶ serving     its record leads to us; then it opened
      ▲──────────┴──────────┘        the record leads elsewhere
    each ─▶ ended                    its merchant took it away
"""

import random
from dataclasses import dataclass
from datetime import datetime

import psycopg.errors
from postgresql_kit.connection import savepoint
from postgresql_kit.rows import all_values, fetch_all, fetch_one, one_value

from mor.audit import Actor
from mor.db.connect import Connection
from mor.hosts.names import new_dns_label
from mor.hosts.records import (
    HostFinding,
    HostState,
    HostUse,
    LockedHost,
    MerchantHost,
)
from mor.ids import HostName, MerchantHostId, MerchantId, new_uuid7


_COLUMNS = (
    "id, merchant_id, host, used_for, state, dns_label, look_number, finding, found,"
    " looked_at, changed_at"
)


async def hosts_of(conn: Connection, merchant_id: MerchantId) -> list[MerchantHost]:
    """Those it has now, one of a use at most."""
    return await fetch_all(
        conn,
        f"SELECT {_COLUMNS} FROM merchant_host"
        " WHERE merchant_id = %(merchant)s AND state <> 'ended'"
        " ORDER BY used_for, id",
        {"merchant": merchant_id},
        MerchantHost,
    )


async def host_named(conn: Connection, host: HostName) -> MerchantHost | None:
    """Whose name this is, if we answer there; else any that asked for it, now or
    before, so that nothing of ours is ever shown under a merchant's name."""
    return await fetch_one(
        conn,
        f"SELECT {_COLUMNS} FROM merchant_host WHERE host = %(host)s"
        " ORDER BY state IN ('pointing', 'serving') DESC, changed_at DESC, id DESC"
        " LIMIT 1",
        {"host": host},
        MerchantHost,
    )


async def answered_names(conn: Connection) -> list[HostName]:
    """Each name we answer at, which alone may have a certificate: its record leads
    here, so nobody makes us ask an authority for one that does not."""
    found = await all_values(
        conn,
        "SELECT host FROM merchant_host WHERE state IN ('pointing', 'serving')"
        " ORDER BY host, id",
        {},
        str,
    )
    names: list[HostName] = []
    for name in found:
        names.append(HostName(name))
    return names


async def served_host(
    conn: Connection, merchant_id: MerchantId, used_for: HostUse
) -> HostName | None:
    """Where the merchant's buyers are sent, if to an address of its own."""
    for host in await hosts_of(conn, merchant_id):
        if host.used_for == used_for and host.state == HostState.SERVING:
            return host.host
    return None


async def lock_host(conn: Connection, host_id: MerchantHostId) -> LockedHost:
    found = await fetch_one(
        conn,
        f"SELECT {_COLUMNS} FROM merchant_host WHERE id = %(id)s FOR UPDATE",
        {"id": host_id},
        LockedHost,
    )
    assert found is not None, "a fact or a form names it, and none is ever removed"
    return found


async def _record_change(
    conn: Connection,
    host_id: MerchantHostId,
    state: HostState,
    actor: Actor,
    now: datetime,
) -> None:
    """Under the address's row lock, which gives the number."""
    number = await one_value(
        conn,
        "SELECT coalesce(max(number), 0) + 1 AS number FROM merchant_host_change"
        " WHERE merchant_host_id = %(host)s",
        {"host": host_id},
        int,
    )
    await conn.execute(
        """
        INSERT INTO merchant_host_change
          (merchant_host_id, number, state, changed_at, actor_kind, actor_id)
        VALUES (%(host)s, %(number)s, %(state)s, %(now)s, %(actor_kind)s, %(actor_id)s)
        """,
        {
            "host": host_id,
            "number": number,
            "state": state,
            "now": now,
            "actor_kind": actor.kind,
            "actor_id": actor.id,
        },
    )


async def insert_host(
    conn: Connection,
    merchant_id: MerchantId,
    host: HostName,
    used_for: HostUse,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> MerchantHostId:
    """Under the merchant's row lock, which has none for that use."""
    host_id = MerchantHostId(new_uuid7(now, rng))
    await conn.execute(
        """
        INSERT INTO merchant_host
          (id, merchant_id, host, used_for, state, dns_label, look_number, changed_at,
           created_at)
        VALUES (%(id)s, %(merchant)s, %(host)s, %(used_for)s, %(state)s, %(label)s, 1,
                %(now)s, %(now)s)
        """,
        {
            "id": host_id,
            "merchant": merchant_id,
            "host": host,
            "used_for": used_for,
            "state": HostState.ASKED,
            "label": new_dns_label(rng),
            "now": now,
        },
    )
    await _record_change(conn, host_id, HostState.ASKED, actor, now)
    return host_id


async def move(
    conn: Connection, host: LockedHost, state: HostState, actor: Actor, now: datetime
) -> None:
    if host.state == state:
        return
    await conn.execute(
        "UPDATE merchant_host SET state = %(state)s, changed_at = %(now)s"
        " WHERE id = %(id)s",
        {"state": state, "now": now, "id": host.id},
    )
    await _record_change(conn, host.id, state, actor, now)


@dataclass(frozen=True)
class Held:
    pass


@dataclass(frozen=True)
class HeldBy:
    """We still answer there for another merchant."""

    host_id: MerchantHostId


async def hold(
    conn: Connection, host: LockedHost, state: HostState, actor: Actor, now: datetime
) -> Held | HeldBy:
    """Its record leads to us, so the name is its merchant's: `pointing` or `serving`,
    unless another still has it. The unique index decides."""
    try:
        async with savepoint(conn):
            await move(conn, host, state, actor, now)
    except psycopg.errors.UniqueViolation:
        other = await host_named(conn, host.host)
        assert other is not None, "the index names it, or it ended a moment ago"
        return HeldBy(other.id)
    return Held()


async def note_look(
    conn: Connection,
    host: LockedHost,
    finding: HostFinding,
    found: str | None,
    now: datetime,
) -> int:
    """What a look saw. Gives the number of the next, so that one scheduled before is
    not taken."""
    number = host.look_number + 1
    await conn.execute(
        "UPDATE merchant_host SET finding = %(finding)s, found = %(found)s,"
        " looked_at = %(now)s, look_number = %(number)s WHERE id = %(id)s",
        {
            "finding": finding,
            "found": found,
            "now": now,
            "number": number,
            "id": host.id,
        },
    )
    return number
