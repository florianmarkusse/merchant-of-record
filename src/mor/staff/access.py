"""Who has staff access and their sealed TOTP authenticator secret
(docs/design-sign-in.md §6). Access is append-only (highest number holds) and checked
on every request so revoking a staff person takes effect at once. Never commits."""

import random
import uuid
from dataclasses import dataclass
from datetime import datetime

from email_kit.address import EmailAddress
from postgresql_kit.rows import fetch_all, has_row, maybe_value, one_value

from mor.audit import Actor
from mor.db.connect import Connection
from mor.ids import PersonId, new_uuid7
from mor.sealed import SecretKeys, seal
from mor.staff.records import StaffAccessState, StaffMember
from mor.staff.totp import new_secret


def totp_place(person_id: PersonId) -> str:
    """What a staff person's sealed TOTP secret is bound to (`mor.sealed`)."""
    return f"staff_totp:{person_id}:secret"


@dataclass(frozen=True)
class StaffEnrolled:
    """Access granted (or kept) and a new TOTP secret sealed."""

    person_id: PersonId
    secret_b32: str


@dataclass(frozen=True)
class AccessRestored:
    """Access granted again, keeping the person's existing TOTP secret."""

    person_id: PersonId


@dataclass(frozen=True)
class AlreadyEnrolled:
    """Already active staff with a TOTP secret, and `--rotate-totp` was not asked."""

    person_id: PersonId


@dataclass(frozen=True)
class StaffRevoked:
    person_id: PersonId


@dataclass(frozen=True)
class NotStaff:
    """Ended before or never given, and nothing was written."""


async def _lock_or_create_person(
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
            "SELECT id FROM person WHERE email = %(email)s FOR NO KEY UPDATE",
            {"email": email},
            uuid.UUID,
        )
    )


async def _state(conn: Connection, person_id: PersonId) -> StaffAccessState | None:
    return await maybe_value(
        conn,
        """
        SELECT state FROM staff_access
        WHERE person_id = %(person)s
        ORDER BY number DESC LIMIT 1
        """,
        {"person": person_id},
        StaffAccessState,
    )


async def is_staff(conn: Connection, person_id: PersonId) -> bool:
    match await _state(conn, person_id):
        case StaffAccessState.GIVEN:
            return True
        case StaffAccessState.ENDED | None:
            return False


async def _change(
    conn: Connection,
    person_id: PersonId,
    state: StaffAccessState,
    actor: Actor,
    now: datetime,
) -> None:
    await conn.execute(
        """
        INSERT INTO staff_access
            (person_id, number, state, changed_at, actor_kind, actor_id)
        SELECT %(person)s, coalesce(max(number), 0) + 1, %(state)s,
               %(now)s, %(actor_kind)s, %(actor_id)s
        FROM staff_access
        WHERE person_id = %(person)s
        """,
        {
            "person": person_id,
            "state": state,
            "now": now,
            "actor_kind": actor.kind,
            "actor_id": actor.id,
        },
    )


async def enroll_staff(
    conn: Connection,
    email: EmailAddress,
    keys: SecretKeys,
    actor: Actor,
    now: datetime,
    rng: random.Random,
    *,
    rotate_totp: bool = False,
) -> StaffEnrolled | AccessRestored | AlreadyEnrolled:
    """Grant staff access and enroll (or rotate) a sealed TOTP secret."""
    person_id = await _lock_or_create_person(conn, email, now, rng)
    was_active = await is_staff(conn, person_id)
    has_totp = await has_row(
        conn,
        "SELECT 1 FROM staff_totp WHERE person_id = %(person)s FOR UPDATE",
        {"person": person_id},
    )
    if was_active and has_totp and not rotate_totp:
        return AlreadyEnrolled(person_id)
    if not was_active:
        await _change(conn, person_id, StaffAccessState.GIVEN, actor, now)
    if has_totp and not rotate_totp:
        return AccessRestored(person_id)
    secret_b32 = new_secret(rng)
    sealed = seal(keys, totp_place(person_id), secret_b32, rng)
    await conn.execute(
        """
        INSERT INTO staff_totp
            (person_id, secret_sealed, sealed_with, enrolled_at, last_used_step)
        VALUES (%(person)s, %(sealed)s, %(sealed_with)s, %(now)s, NULL)
        ON CONFLICT (person_id) DO UPDATE SET
            secret_sealed = EXCLUDED.secret_sealed,
            sealed_with = EXCLUDED.sealed_with,
            enrolled_at = EXCLUDED.enrolled_at,
            last_used_step = NULL
        """,
        {
            "person": person_id,
            "sealed": sealed,
            "sealed_with": keys.current.number,
            "now": now,
        },
    )
    return StaffEnrolled(person_id, secret_b32)


async def revoke_staff(
    conn: Connection, email: EmailAddress, actor: Actor, now: datetime
) -> StaffRevoked | NotStaff:
    raw_id = await maybe_value(
        conn,
        "SELECT id FROM person WHERE email = %(email)s FOR NO KEY UPDATE",
        {"email": email},
        uuid.UUID,
    )
    if raw_id is None:
        return NotStaff()
    person_id = PersonId(raw_id)
    if not await is_staff(conn, person_id):
        return NotStaff()
    await _change(conn, person_id, StaffAccessState.ENDED, actor, now)
    await conn.execute(
        """
        WITH gone AS (
            SELECT token_sha256 FROM staff_session
            WHERE person_id = %(person)s
            ORDER BY token_sha256
            FOR UPDATE
        )
        DELETE FROM staff_session USING gone
        WHERE staff_session.token_sha256 = gone.token_sha256
        """,
        {"person": person_id},
    )
    return StaffRevoked(person_id)


async def staff_members(conn: Connection) -> list[StaffMember]:
    return await fetch_all(
        conn,
        """
        SELECT p.id, p.email, a.changed_at AS since,
               t.enrolled_at AS totp_enrolled_at
        FROM staff_access a
        JOIN person p ON p.id = a.person_id
        LEFT JOIN staff_totp t ON t.person_id = p.id
        WHERE a.state = 'given'
          AND NOT EXISTS (
              SELECT 1 FROM staff_access later
              WHERE later.person_id = a.person_id AND later.number > a.number
          )
        ORDER BY p.email, p.id, a.number
        """,
        {},
        StaffMember,
    )
