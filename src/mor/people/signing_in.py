"""A code by email, and the session it opens (docs/design-sign-in.md §2, §3). What a
person's codes allow is decided under a row lock: the person's as one is asked for, the
code's own as it is answered. Never commits."""

import hashlib
import hmac
import random
from dataclasses import dataclass
from datetime import datetime, timedelta

from email_kit.address import EmailAddress
from postgresql_kit.rows import fetch_one, one_value

from mor.db.connect import Connection
from mor.ids import PersonId, SignInCodeId, new_uuid7
from mor.people.access import merchants_of
from mor.people.records import Person


CODE_LIFETIME = timedelta(minutes=10)
MOST_WRONG_ANSWERS = 3  # the table's CHECK holds it too
CODES_COUNTED_FOR = timedelta(days=1)
MOST_CODES = 20  # for one person in that time
SESSION_LIFETIME = timedelta(days=14)


def new_code_id(now: datetime, rng: random.Random) -> SignInCodeId:
    """Made for an address we do not know too, so its page looks like any other."""
    return SignInCodeId(new_uuid7(now, rng))


async def ask_code(
    conn: Connection,
    code_id: SignInCodeId,
    email: EmailAddress,
    now: datetime,
    rng: random.Random,
) -> str | None:
    """The code to send. None: nobody with a merchant's pages has that address, or too
    many were asked for, which the caller tells nobody."""
    person = await fetch_one(
        conn,
        "SELECT id, email FROM person WHERE email = %(email)s FOR NO KEY UPDATE",
        {"email": email},
        Person,
    )
    if person is None or not await merchants_of(conn, person.id):
        return None
    counted_from = now - CODES_COUNTED_FOR
    await conn.execute(
        """
        WITH old AS (
            SELECT id FROM sign_in_code
            WHERE person_id = %(person)s AND created_at <= %(counted_from)s
            ORDER BY id
            FOR UPDATE
        )
        DELETE FROM sign_in_code USING old WHERE sign_in_code.id = old.id
        """,
        {"person": person.id, "counted_from": counted_from},
    )
    asked = await one_value(
        conn,
        "SELECT count(*) FROM sign_in_code WHERE person_id = %(person)s",
        {"person": person.id},
        int,
    )
    if asked >= MOST_CODES:
        return None
    code = f"{rng.randrange(1_000_000):06d}"
    await conn.execute(
        """
        INSERT INTO sign_in_code
            (id, person_id, code, wrong_answers, created_at, expires_at)
        VALUES (%(id)s, %(person)s, %(code)s, 0, %(now)s, %(expires_at)s)
        """,
        {
            "id": code_id,
            "person": person.id,
            "code": code,
            "now": now,
            "expires_at": now + CODE_LIFETIME,
        },
    )
    return code


@dataclass(frozen=True, kw_only=True)
class _CodeRow:
    person_id: PersonId
    code: str
    wrong_answers: int
    expires_at: datetime
    used_at: datetime | None


def _digest(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


async def _open_session(
    conn: Connection, person_id: PersonId, now: datetime, rng: random.Random
) -> str:
    await conn.execute(
        """
        WITH over AS (
            SELECT token_sha256 FROM sign_in_session
            WHERE person_id = %(person)s AND expires_at <= %(now)s
            ORDER BY token_sha256
            FOR UPDATE
        )
        DELETE FROM sign_in_session USING over
        WHERE sign_in_session.token_sha256 = over.token_sha256
        """,
        {"person": person_id, "now": now},
    )
    token = rng.randbytes(32).hex()
    await conn.execute(
        """
        INSERT INTO sign_in_session (token_sha256, person_id, created_at, expires_at)
        VALUES (%(digest)s, %(person)s, %(now)s, %(expires_at)s)
        """,
        {
            "digest": _digest(token),
            "person": person_id,
            "now": now,
            "expires_at": now + SESSION_LIFETIME,
        },
    )
    return token


async def answer_code(
    conn: Connection,
    code_id: SignInCodeId,
    typed: str,
    now: datetime,
    rng: random.Random,
) -> str | None:
    """The new session's token, for the cookie. None: a wrong answer, which is counted
    and so has to be committed, or a code that takes none any more."""
    asked = await fetch_one(
        conn,
        """
        SELECT person_id, code, wrong_answers, expires_at, used_at
        FROM sign_in_code WHERE id = %(id)s FOR UPDATE
        """,
        {"id": code_id},
        _CodeRow,
    )
    if (
        asked is None
        or asked.used_at is not None
        or now >= asked.expires_at
        or asked.wrong_answers >= MOST_WRONG_ANSWERS
    ):
        return None
    if not hmac.compare_digest(typed.encode(), asked.code.encode()):
        await conn.execute(
            """
            UPDATE sign_in_code SET wrong_answers = wrong_answers + 1
            WHERE id = %(id)s
            """,
            {"id": code_id},
        )
        return None
    await conn.execute(
        "UPDATE sign_in_code SET used_at = %(now)s WHERE id = %(id)s",
        {"id": code_id, "now": now},
    )
    return await _open_session(conn, asked.person_id, now, rng)


async def person_signed_in(
    conn: Connection, token: str, now: datetime
) -> Person | None:
    """Whose session it is, while it lasts. What the person may see is
    `mor.people.access`'s to say."""
    return await fetch_one(
        conn,
        """
        SELECT p.id, p.email
        FROM sign_in_session s JOIN person p ON p.id = s.person_id
        WHERE s.token_sha256 = %(digest)s AND s.expires_at > %(now)s
        """,
        {"digest": _digest(token), "now": now},
        Person,
    )


async def sign_out(conn: Connection, token: str) -> None:
    await conn.execute(
        "DELETE FROM sign_in_session WHERE token_sha256 = %(digest)s",
        {"digest": _digest(token)},
    )
