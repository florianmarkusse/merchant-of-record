"""The key of our extension in a shop (docs/design-in-shop.md §2). That a shop has one
is what makes it sell in its own pages; it goes as the shop uninstalls our app
(`mor.shops.store.end_access`). Never commits."""

import random
from dataclasses import dataclass, field
from datetime import datetime

from postgresql_kit.rows import fetch_one, one_row, one_value

from mor.audit import Actor
from mor.db.connect import Connection
from mor.extension.signing import new_secret, shown_key
from mor.ids import MerchantId, ShopConnectionId
from mor.sealed import SecretKeys, seal, unseal
from mor.shops.records import ConnectionState, LockedConnection


def _key_place(connection_id: ShopConnectionId) -> str:
    return f"shop_connection.extension_key:{connection_id}"


@dataclass(frozen=True, kw_only=True)
class SellingShop:
    """A shop that sells in its own pages, read under its row lock, shared
    (`share_selling_shop`): it keeps its key and our app to the end of the
    transaction."""

    id: ShopConnectionId
    merchant_id: MerchantId
    secret: str = field(repr=False)


@dataclass(frozen=True, kw_only=True)
class _KeyRow:
    merchant_id: MerchantId
    extension_key: bytes | None
    extension_key_sealed_with: int | None


async def share_selling_shop(
    conn: Connection, secret_keys: SecretKeys, connection_id: ShopConnectionId
) -> SellingShop | None:
    """None where there is no such shop, or it has no key."""
    row = await fetch_one(
        conn,
        """
        SELECT merchant_id, extension_key, extension_key_sealed_with
        FROM shop_connection WHERE id = %(connection)s FOR SHARE
        """,
        {"connection": connection_id},
        _KeyRow,
    )
    if row is None or row.extension_key is None:
        return None
    assert row.extension_key_sealed_with is not None, "a CHECK holds them together"
    return SellingShop(
        id=connection_id,
        merchant_id=row.merchant_id,
        secret=unseal(
            secret_keys,
            _key_place(connection_id),
            row.extension_key,
            row.extension_key_sealed_with,
        ),
    )


@dataclass(frozen=True, kw_only=True)
class KeyStanding:
    has_key: bool
    number: int  # of its last change, 0 before the first


async def key_standing(
    conn: Connection, connection_id: ShopConnectionId
) -> KeyStanding:
    return await one_row(
        conn,
        """
        SELECT c.extension_key IS NOT NULL AS has_key,
               (SELECT coalesce(max(e.number), 0) FROM shop_extension_change e
                WHERE e.connection_id = c.id) AS number
        FROM shop_connection c WHERE c.id = %(connection)s
        """,
        {"connection": connection_id},
        KeyStanding,
    )


@dataclass(frozen=True)
class NewKey:
    """Shown to the merchant now and never again."""

    shown: str = field(repr=False)


@dataclass(frozen=True)
class KeyRemoved:
    pass


@dataclass(frozen=True)
class KeyChangedSince:
    """A key was made or taken away since the person opened the page."""


async def _store(
    conn: Connection,
    connection: LockedConnection,
    sealed: bytes | None,
    sealed_with: int | None,
    actor: Actor,
    now: datetime,
) -> None:
    await conn.execute(
        """
        UPDATE shop_connection
        SET extension_key = %(key)s, extension_key_sealed_with = %(sealed_with)s
        WHERE id = %(connection)s
        """,
        {"key": sealed, "sealed_with": sealed_with, "connection": connection.id},
    )
    number = await one_value(
        conn,
        "SELECT coalesce(max(number), 0) + 1 FROM shop_extension_change"
        " WHERE connection_id = %(connection)s",
        {"connection": connection.id},
        int,
    )
    await conn.execute(
        """
        INSERT INTO shop_extension_change
          (connection_id, number, selling, created_at, actor_kind, actor_id)
        VALUES (%(connection)s, %(number)s, %(selling)s, %(now)s, %(kind)s, %(actor)s)
        """,
        {
            "connection": connection.id,
            "number": number,
            "selling": sealed is not None,
            "now": now,
            "kind": actor.kind,
            "actor": actor.id,
        },
    )


async def make_key(
    conn: Connection,
    secret_keys: SecretKeys,
    connection: LockedConnection,
    seen: int,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> NewKey | KeyChangedSince:
    """In place of the one before, which signs nothing from now. `seen` is the number
    the page showed, so a form sent twice makes one key. Of a shop that has our app."""
    assert connection.state != ConnectionState.UNINSTALLED, connection.id
    if (await key_standing(conn, connection.id)).number != seen:
        return KeyChangedSince()
    secret = new_secret(rng)
    sealed = seal(secret_keys, _key_place(connection.id), secret, rng)
    await _store(conn, connection, sealed, secret_keys.current.number, actor, now)
    return NewKey(shown_key(connection.id, secret))


async def remove_key(
    conn: Connection,
    connection: LockedConnection,
    seen: int,
    actor: Actor,
    now: datetime,
) -> KeyRemoved | KeyChangedSince:
    """No checkout starts in the shop from now. One that is open can be paid."""
    standing = await key_standing(conn, connection.id)
    if standing.number != seen or not standing.has_key:
        return KeyChangedSince()
    await _store(conn, connection, None, None, actor, now)
    return KeyRemoved()
