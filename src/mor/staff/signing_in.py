"""Two-factor staff sign-in: 6-digit email code + RFC 6238 TOTP authenticator app
(docs/design-sign-in.md §6).

Decided under row locks: the person's as a code is asked for, the code's and TOTP
secret's as it is answered. Never commits."""

import hashlib
import hmac
import random
from dataclasses import dataclass
from datetime import datetime, timedelta

from email_kit.address import EmailAddress
from postgresql_kit.rows import fetch_one, has_row, one_value

from mor.db.connect import Connection
from mor.ids import PersonId, StaffSignInCodeId, new_uuid7
from mor.people.records import Person
from mor.sealed import SecretKeys, unseal
from mor.staff.access import is_staff, totp_place
from mor.staff.totp import matching_step


STAFF_CODE_LIFETIME = timedelta(minutes=10)
STAFF_MOST_WRONG_ANSWERS = 3  # the table's CHECK holds it too
STAFF_CODES_COUNTED_FOR = timedelta(days=1)
STAFF_MOST_CODES = 20  # for one staff person in that time
STAFF_SESSION_LIFETIME = timedelta(hours=12)


def new_staff_code_id(now: datetime, rng: random.Random) -> StaffSignInCodeId:
    """Made for an unknown address too, so its page looks like any other."""
    return StaffSignInCodeId(new_uuid7(now, rng))


async def ask_staff_code(
    conn: Connection,
    code_id: StaffSignInCodeId,
    email: EmailAddress,
    now: datetime,
    rng: random.Random,
) -> str | None:
    """The 6-digit email code to send, or None when the address is not enrolled staff
    or hit the daily limit (never revealed to the caller)."""
    person = await fetch_one(
        conn,
        "SELECT id, email FROM person WHERE email = %(email)s FOR NO KEY UPDATE",
        {"email": email},
        Person,
    )
    if person is None or not await is_staff(conn, person.id):
        return None
    has_totp = await has_row(
        conn,
        "SELECT 1 FROM staff_totp WHERE person_id = %(person)s",
        {"person": person.id},
    )
    if not has_totp:
        return None
    counted_from = now - STAFF_CODES_COUNTED_FOR
    await conn.execute(
        """
        WITH old AS (
            SELECT id FROM staff_sign_in_code
            WHERE person_id = %(person)s AND created_at <= %(counted_from)s
            ORDER BY id
            FOR UPDATE
        )
        DELETE FROM staff_sign_in_code USING old
        WHERE staff_sign_in_code.id = old.id
        """,
        {"person": person.id, "counted_from": counted_from},
    )
    asked = await one_value(
        conn,
        "SELECT count(*) FROM staff_sign_in_code WHERE person_id = %(person)s",
        {"person": person.id},
        int,
    )
    if asked >= STAFF_MOST_CODES:
        return None
    code = f"{rng.randrange(1_000_000):06d}"
    await conn.execute(
        """
        INSERT INTO staff_sign_in_code
            (id, person_id, code, wrong_answers, created_at, expires_at)
        VALUES (%(id)s, %(person)s, %(code)s, 0, %(now)s, %(expires_at)s)
        """,
        {
            "id": code_id,
            "person": person.id,
            "code": code,
            "now": now,
            "expires_at": now + STAFF_CODE_LIFETIME,
        },
    )
    return code


@dataclass(frozen=True, kw_only=True)
class _StaffCodeRow:
    person_id: PersonId
    code: str
    wrong_answers: int
    expires_at: datetime
    used_at: datetime | None


@dataclass(frozen=True, kw_only=True)
class _StaffTotpRow:
    secret_sealed: bytes
    sealed_with: int
    last_used_step: int | None


def _digest(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


async def _open_session(
    conn: Connection, person_id: PersonId, now: datetime, rng: random.Random
) -> str:
    await conn.execute(
        """
        WITH over AS (
            SELECT token_sha256 FROM staff_session
            WHERE person_id = %(person)s AND expires_at <= %(now)s
            ORDER BY token_sha256
            FOR UPDATE
        )
        DELETE FROM staff_session USING over
        WHERE staff_session.token_sha256 = over.token_sha256
        """,
        {"person": person_id, "now": now},
    )
    token = rng.randbytes(32).hex()
    await conn.execute(
        """
        INSERT INTO staff_session (token_sha256, person_id, created_at, expires_at)
        VALUES (%(digest)s, %(person)s, %(now)s, %(expires_at)s)
        """,
        {
            "digest": _digest(token),
            "person": person_id,
            "now": now,
            "expires_at": now + STAFF_SESSION_LIFETIME,
        },
    )
    return token


async def _count_wrong(conn: Connection, code_id: StaffSignInCodeId) -> None:
    await conn.execute(
        """
        UPDATE staff_sign_in_code SET wrong_answers = wrong_answers + 1
        WHERE id = %(id)s
        """,
        {"id": code_id},
    )


async def answer_staff_code(
    conn: Connection,
    keys: SecretKeys,
    code_id: StaffSignInCodeId,
    typed_email_code: str,
    typed_totp: str,
    now: datetime,
    rng: random.Random,
) -> str | None:
    """The new staff session token, or None when refused (wrong answer is counted
    and must be committed)."""
    asked = await fetch_one(
        conn,
        """
        SELECT person_id, code, wrong_answers, expires_at, used_at
        FROM staff_sign_in_code WHERE id = %(id)s FOR UPDATE
        """,
        {"id": code_id},
        _StaffCodeRow,
    )
    if (
        asked is None
        or asked.used_at is not None
        or now >= asked.expires_at
        or asked.wrong_answers >= STAFF_MOST_WRONG_ANSWERS
    ):
        return None
    if not hmac.compare_digest(typed_email_code.encode(), asked.code.encode()):
        await _count_wrong(conn, code_id)
        return None
    totp_row = await fetch_one(
        conn,
        """
        SELECT secret_sealed, sealed_with, last_used_step
        FROM staff_totp WHERE person_id = %(person)s FOR UPDATE
        """,
        {"person": asked.person_id},
        _StaffTotpRow,
    )
    if totp_row is None or not await is_staff(conn, asked.person_id):
        await _count_wrong(conn, code_id)
        return None
    secret_b32 = unseal(
        keys,
        totp_place(asked.person_id),
        totp_row.secret_sealed,
        totp_row.sealed_with,
    )
    step = matching_step(secret_b32, typed_totp, now, totp_row.last_used_step)
    if step is None:
        await _count_wrong(conn, code_id)
        return None
    await conn.execute(
        "UPDATE staff_sign_in_code SET used_at = %(now)s WHERE id = %(id)s",
        {"id": code_id, "now": now},
    )
    await conn.execute(
        "UPDATE staff_totp SET last_used_step = %(step)s WHERE person_id = %(person)s",
        {"step": step, "person": asked.person_id},
    )
    return await _open_session(conn, asked.person_id, now, rng)


async def staff_signed_in(conn: Connection, token: str, now: datetime) -> Person | None:
    """Whose staff session it is, while it lasts and the person still has staff
    access."""
    person = await fetch_one(
        conn,
        """
        SELECT p.id, p.email
        FROM staff_session s JOIN person p ON p.id = s.person_id
        WHERE s.token_sha256 = %(digest)s AND s.expires_at > %(now)s
        """,
        {"digest": _digest(token), "now": now},
        Person,
    )
    if person is None or not await is_staff(conn, person.id):
        return None
    return person


async def staff_sign_out(conn: Connection, token: str) -> None:
    await conn.execute(
        "DELETE FROM staff_session WHERE token_sha256 = %(digest)s",
        {"digest": _digest(token)},
    )
