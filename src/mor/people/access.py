"""Which merchants' pages a person has (docs/design-sign-in.md §1): read on every
request, so whoever loses one is out at once. Each change is a row, and the highest
number holds. The writers hold the merchant's row lock. Never commits."""

import random
import uuid
from dataclasses import dataclass
from datetime import datetime

from email_kit.address import EmailAddress
from postgresql_kit.rows import fetch_all, maybe_value, one_value

from mor.audit import Actor
from mor.db.connect import Connection
from mor.ids import MerchantId, PersonId, new_uuid7
from mor.merchants.store import lock_merchant
from mor.people.records import MerchantAccessState, PersonWithAccess


@dataclass(frozen=True)
class AccessGiven:
    person_id: PersonId


@dataclass(frozen=True)
class AccessEnded:
    pass


@dataclass(frozen=True)
class HasAccess:
    """Given before, and nothing was written."""


@dataclass(frozen=True)
class HasNoAccess:
    """Ended before or never given, and nothing was written."""


async def _person_at(
    conn: Connection, email: EmailAddress, now: datetime, rng: random.Random
) -> PersonId:
    await conn.execute(
        """
        INSERT INTO person (id, email, created_at)
        VALUES (%(id)s, %(email)s, %(now)s)
        ON CONFLICT (email) DO NOTHING
        """,
        {"id": PersonId(new_uuid7(now, rng)), "email": email, "now": now},
    )
    return PersonId(
        await one_value(
            conn,
            "SELECT id FROM person WHERE email = %(email)s",
            {"email": email},
            uuid.UUID,
        )
    )


async def _state(
    conn: Connection, merchant_id: MerchantId, person_id: PersonId
) -> MerchantAccessState | None:
    return await maybe_value(
        conn,
        """
        SELECT state FROM merchant_access
        WHERE merchant_id = %(merchant)s AND person_id = %(person)s
        ORDER BY number DESC LIMIT 1
        """,
        {"merchant": merchant_id, "person": person_id},
        MerchantAccessState,
    )


async def has_access(
    conn: Connection, merchant_id: MerchantId, person_id: PersonId
) -> bool:
    """Now. Who writes as the person asks it under the merchant's lock, so that nothing
    is written by one whose access ended meanwhile."""
    match await _state(conn, merchant_id, person_id):
        case MerchantAccessState.GIVEN:
            return True
        case MerchantAccessState.ENDED | None:
            return False


async def _change(
    conn: Connection,
    merchant_id: MerchantId,
    person_id: PersonId,
    state: MerchantAccessState,
    actor: Actor,
    now: datetime,
) -> None:
    await conn.execute(
        """
        INSERT INTO merchant_access
            (merchant_id, person_id, number, state, changed_at, actor_kind, actor_id)
        SELECT %(merchant)s, %(person)s, coalesce(max(number), 0) + 1, %(state)s,
               %(now)s, %(actor_kind)s, %(actor_id)s
        FROM merchant_access
        WHERE merchant_id = %(merchant)s AND person_id = %(person)s
        """,
        {
            "merchant": merchant_id,
            "person": person_id,
            "state": state,
            "now": now,
            "actor_kind": actor.kind,
            "actor_id": actor.id,
        },
    )


async def give_access(
    conn: Connection,
    merchant_id: MerchantId,
    email: EmailAddress,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> AccessGiven | HasAccess:
    """The caller knows that there is such a merchant."""
    await lock_merchant(conn, merchant_id)
    person_id = await _person_at(conn, email, now, rng)
    match await _state(conn, merchant_id, person_id):
        case MerchantAccessState.GIVEN:
            return HasAccess()
        case MerchantAccessState.ENDED | None:
            pass
    await _change(conn, merchant_id, person_id, MerchantAccessState.GIVEN, actor, now)
    return AccessGiven(person_id)


async def end_access(
    conn: Connection,
    merchant_id: MerchantId,
    person_id: PersonId,
    actor: Actor,
    now: datetime,
) -> AccessEnded | HasNoAccess:
    """The caller knows that there is such a merchant."""
    await lock_merchant(conn, merchant_id)
    match await _state(conn, merchant_id, person_id):
        case MerchantAccessState.GIVEN:
            pass
        case MerchantAccessState.ENDED | None:
            return HasNoAccess()
    await _change(conn, merchant_id, person_id, MerchantAccessState.ENDED, actor, now)
    return AccessEnded()


async def people_of(
    conn: Connection, merchant_id: MerchantId
) -> list[PersonWithAccess]:
    return await fetch_all(
        conn,
        """
        SELECT p.id, p.email, a.changed_at AS since
        FROM merchant_access a JOIN person p ON p.id = a.person_id
        WHERE a.merchant_id = %(merchant)s AND a.state = 'given'
          AND NOT EXISTS (
              SELECT 1 FROM merchant_access later
              WHERE later.merchant_id = a.merchant_id
                AND later.person_id = a.person_id AND later.number > a.number
          )
        ORDER BY p.email, p.id, a.number
        """,
        {"merchant": merchant_id},
        PersonWithAccess,
    )


@dataclass(frozen=True)
class MerchantOpen:
    id: MerchantId
    display_name: str


async def merchants_of(conn: Connection, person_id: PersonId) -> list[MerchantOpen]:
    """Those whose pages the person has now."""
    return await fetch_all(
        conn,
        """
        SELECT m.id, m.display_name
        FROM merchant_access a JOIN merchant m ON m.id = a.merchant_id
        WHERE a.person_id = %(person)s AND a.state = 'given'
          AND NOT EXISTS (
              SELECT 1 FROM merchant_access later
              WHERE later.merchant_id = a.merchant_id
                AND later.person_id = a.person_id AND later.number > a.number
          )
        ORDER BY m.display_name COLLATE "und-x-icu", m.id, a.number
        """,
        {"person": person_id},
        MerchantOpen,
    )
