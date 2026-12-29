"""Merchants and API keys in the database. Persistence functions take the
connection first and never commit."""

import base64
import hashlib
import hmac
import random
from dataclasses import dataclass
from datetime import datetime

from postgresql_kit.rows import has_row, one_value
from psycopg.rows import class_row

from mor.audit import Actor
from mor.config import Environment
from mor.db.connect import Connection
from mor.ids import ApiKeyId, CountryCode, MerchantId, new_uuid7
from mor.merchants.records import (
    Authenticated,
    KeyEnv,
    KeyState,
    KybState,
    Merchant,
    NewKey,
)


KEY_PREFIX = "sk"
KEY_ID_BYTES = 8
KEY_SECRET_BYTES = 32


def key_env(environment: Environment) -> KeyEnv:
    """The keys an environment issues and accepts."""
    match environment:
        case Environment.DEV:
            return KeyEnv.DEV
        case Environment.TEST:
            return KeyEnv.TEST
        case Environment.PROD:
            return KeyEnv.LIVE


def _base32(raw: bytes) -> str:
    return base64.b32encode(raw).decode().rstrip("=").lower()


def _sha256(text: str) -> bytes:
    return hashlib.sha256(text.encode()).digest()


async def create_merchant(
    conn: Connection,
    legal_name: str,
    display_name: str,
    country: CountryCode,
    daily_vendor_asks: int,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> Merchant:
    merchant_id = MerchantId(new_uuid7(now, rng))
    await conn.execute(
        """
        INSERT INTO merchant
          (id, legal_name, display_name, country, daily_vendor_asks, created_at,
           actor_kind, actor_id)
        VALUES (%(id)s, %(legal_name)s, %(display_name)s, %(country)s,
            %(daily_vendor_asks)s, %(created_at)s, %(actor_kind)s, %(actor_id)s)
        """,
        {
            "id": merchant_id,
            "legal_name": legal_name,
            "display_name": display_name,
            "country": country,
            "daily_vendor_asks": daily_vendor_asks,
            "created_at": now,
            "actor_kind": actor.kind.value,
            "actor_id": actor.id,
        },
    )
    return Merchant(
        id=merchant_id,
        legal_name=legal_name,
        display_name=display_name,
        country=country,
        daily_vendor_asks=daily_vendor_asks,
        created_at=now,
        kyb_state=KybState.PENDING,
        support_email=None,
    )


_MERCHANT_COLUMNS = """
id, legal_name, display_name, country, daily_vendor_asks, created_at,
kyb_state, support_email
"""


async def find_merchant(conn: Connection, merchant_id: MerchantId) -> Merchant | None:
    async with conn.cursor(row_factory=class_row(Merchant)) as cur:
        await cur.execute(
            f"""
            SELECT {_MERCHANT_COLUMNS}
            FROM merchant WHERE id = %(merchant_id)s
            """,
            {"merchant_id": merchant_id},
        )
        return await cur.fetchone()


async def read_merchant(conn: Connection, merchant_id: MerchantId) -> Merchant:
    """For an id of ours, so it is there. One from outside: `find_merchant`."""
    found = await find_merchant(conn, merchant_id)
    assert found is not None, merchant_id
    return found


async def merchants(conn: Connection) -> list[Merchant]:
    async with conn.cursor(row_factory=class_row(Merchant)) as cur:
        await cur.execute(
            f"""
            SELECT {_MERCHANT_COLUMNS}
            FROM merchant ORDER BY created_at, id
            """
        )
        return await cur.fetchall()


async def lock_merchant(conn: Connection, merchant_id: MerchantId) -> None:
    """The merchant's row lock, held to the end of the transaction: one
    writer at a time of what the merchant has one of in force. An id from outside is
    looked up first (`find_merchant`), as no merchant is ever removed.

    `FOR NO KEY UPDATE`: a second writer and a pay step's `FOR SHARE` wait
    for it, but an insert that references the merchant (a session, an
    order) does not, as it would for `FOR UPDATE`."""
    known = await has_row(
        conn,
        "SELECT 1 FROM merchant WHERE id = %(merchant)s FOR NO KEY UPDATE",
        {"merchant": merchant_id},
    )
    assert known, merchant_id


async def share_merchant(conn: Connection, merchant_id: MerchantId) -> None:
    """Keeps `lock_merchant` waiting to the end of the transaction, so that a code of
    the merchant's that a line is to name is not deleted meanwhile."""
    known = await has_row(
        conn,
        "SELECT 1 FROM merchant WHERE id = %(merchant)s FOR SHARE",
        {"merchant": merchant_id},
    )
    assert known, "the caller read the merchant, and one is never removed"


async def set_kyb_state(
    conn: Connection,
    merchant_id: MerchantId,
    state: KybState,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> bool:
    """Under the merchant's row lock, so a change and a pay step (which
    reads the state `FOR SHARE`) cannot cross. Records who changed it.
    False if there is no such merchant. Never commits."""
    if await find_merchant(conn, merchant_id) is None:
        return False
    await lock_merchant(conn, merchant_id)
    await conn.execute(
        "UPDATE merchant SET kyb_state = %(state)s WHERE id = %(merchant_id)s",
        {"state": state.value, "merchant_id": merchant_id},
    )
    await conn.execute(
        """
        INSERT INTO merchant_kyb_change
          (id, merchant_id, state, changed_at, actor_kind, actor_id)
        VALUES (%(id)s, %(merchant_id)s, %(state)s, %(changed_at)s, %(actor_kind)s,
            %(actor_id)s)
        """,
        {
            "id": new_uuid7(now, rng),
            "merchant_id": merchant_id,
            "state": state.value,
            "changed_at": now,
            "actor_kind": actor.kind.value,
            "actor_id": actor.id,
        },
    )
    return True


async def was_approved(conn: Connection, merchant_id: MerchantId) -> bool:
    """Whether we ever approved it, also if it is suspended since. A decision on it
    holds the merchant's lock."""
    return await has_row(
        conn,
        """
        SELECT 1 FROM merchant_kyb_change
        WHERE merchant_id = %(merchant)s AND state = 'approved'
        LIMIT 1
        """,
        {"merchant": merchant_id},
    )


async def kyb_state_for_pay(conn: Connection, merchant_id: MerchantId) -> KybState:
    """The state a pay step decides on, held `FOR SHARE` until it commits:
    a KYB change waits for it, and it waits for a KYB change."""
    return await one_value(
        conn,
        "SELECT kyb_state FROM merchant WHERE id = %(merchant)s FOR SHARE",
        {"merchant": merchant_id},
        KybState,
    )


async def set_support_email(
    conn: Connection,
    merchant_id: MerchantId,
    support_email: str | None,
    actor: Actor,
    now: datetime,
) -> None:
    """The merchant's own setting. Never commits."""
    await conn.execute(
        """
        UPDATE merchant
        SET support_email = %(support_email)s, settings_changed_at = %(now)s,
            settings_actor_kind = %(kind)s, settings_actor_id = %(id)s
        WHERE id = %(merchant_id)s
        """,
        {
            "support_email": support_email,
            "now": now,
            "kind": actor.kind.value,
            "id": actor.id,
            "merchant_id": merchant_id,
        },
    )


async def set_names(
    conn: Connection,
    merchant_id: MerchantId,
    legal_name: str,
    display_name: str,
    actor: Actor,
    now: datetime,
) -> None:
    """Under the merchant's lock: who may change them is the caller's to decide
    (`mor.storefront.settings`, `mor.storefront.approving`). Never commits."""
    await conn.execute(
        """
        UPDATE merchant
        SET legal_name = %(legal_name)s, display_name = %(display_name)s,
            settings_changed_at = %(now)s, settings_actor_kind = %(kind)s,
            settings_actor_id = %(id)s
        WHERE id = %(merchant_id)s
        """,
        {
            "legal_name": legal_name,
            "display_name": display_name,
            "now": now,
            "kind": actor.kind.value,
            "id": actor.id,
            "merchant_id": merchant_id,
        },
    )


async def create_api_key(
    conn: Connection,
    merchant_id: MerchantId,
    env: KeyEnv,
    now: datetime,
    rng: random.Random,
) -> NewKey:
    """A new key for the merchant. Its text is returned once; only the
    SHA-256 of its secret is stored."""
    key_id = ApiKeyId(_base32(rng.randbytes(KEY_ID_BYTES)))
    secret = _base32(rng.randbytes(KEY_SECRET_BYTES))
    await conn.execute(
        """
        INSERT INTO api_key (id, merchant_id, env, secret_sha256, state, created_at)
        VALUES (%(key_id)s, %(merchant_id)s, %(env)s, %(secret_hash)s, 'active',
            %(now)s)
        """,
        {
            "key_id": key_id,
            "merchant_id": merchant_id,
            "env": env.value,
            "secret_hash": _sha256(secret),
            "now": now,
        },
    )
    return NewKey(key_id, f"{KEY_PREFIX}_{env.value}_{key_id}_{secret}")


async def revoke_api_key(conn: Connection, key_id: ApiKeyId, now: datetime) -> bool:
    """False if there is no such active key."""
    return await has_row(
        conn,
        """
        UPDATE api_key SET state = 'revoked', revoked_at = %(now)s
        WHERE id = %(key)s AND state = 'active'
        RETURNING id
        """,
        {"now": now, "key": key_id},
    )


async def merchant_has_key(conn: Connection, merchant_id: MerchantId) -> bool:
    return await has_row(
        conn,
        "SELECT 1 FROM api_key WHERE merchant_id = %(merchant)s AND state = 'active'",
        {"merchant": merchant_id},
    )


@dataclass(frozen=True, kw_only=True)
class _KeyRow:
    merchant_id: MerchantId
    env: KeyEnv
    secret_sha256: bytes
    state: KeyState


async def authenticate(
    conn: Connection, authorization: str | None, env: KeyEnv
) -> Authenticated | None:
    """The merchant behind `Authorization: Bearer sk_…`, if the key is ours,
    active and for this environment. None otherwise, with no reason: the
    caller is told only that it failed."""
    if authorization is None or not authorization.startswith("Bearer "):
        return None
    parts = authorization.removeprefix("Bearer ").strip().split("_")
    if len(parts) != 4 or parts[0] != KEY_PREFIX or parts[1] != env.value:
        return None
    key_id = ApiKeyId(parts[2])
    secret = parts[3]
    async with conn.cursor(row_factory=class_row(_KeyRow)) as cur:
        await cur.execute(
            """
            SELECT merchant_id, env, secret_sha256, state
            FROM api_key WHERE id = %(key_id)s
            """,
            {"key_id": key_id},
        )
        row = await cur.fetchone()
    if row is None:
        return None
    matches = hmac.compare_digest(_sha256(secret), row.secret_sha256)
    if not matches or row.env != env or row.state != KeyState.ACTIVE:
        return None
    seller = await read_merchant(conn, row.merchant_id)
    return Authenticated(key_id, seller)
