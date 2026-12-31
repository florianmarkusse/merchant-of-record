"""The shops that installed our app, in the database (docs/design-storefront.md §3,
§9). Persistence functions take the connection first and never commit.

Two session advisory locks guard a shop's tokens, taken in this order:

- `opening_lock`, on our app and the shop's address: whoever opens our app there, or
  links the shop to a merchant. It exists before the connection does.
- `connection_lock`, on the connection: whoever asks the shop for a token, held across
  that call. The worker takes the same one for the connection's effects.

So the tokens change under `connection_lock` alone, and the row lock guards each write.
"""

import random
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from postgresql_kit.rows import (
    all_values,
    fetch_all,
    fetch_one,
    has_row,
    maybe_value,
    one_row,
    one_value,
)

from mor.audit import Actor
from mor.db.connect import Connection
from mor.ids import (
    MerchantId,
    ProductId,
    ShopAppId,
    ShopConnectionId,
    ShopDomain,
    ShopProductId,
    new_uuid7,
)
from mor.messaging.facts import (
    AggregateType,
    ShopAccessDueV1,
    ShopConnectedV1,
    ShopUninstalledV1,
)
from mor.messaging.store import append_fact
from mor.sealed import SecretKeys, seal, unseal
from mor.shops.port import AccessGranted
from mor.shops.records import (
    ConnectionState,
    LockedConnection,
    RedactionEnd,
    ShopAccess,
)
from mor.shops.redactions import end_redactions, redacted_since
from mor.storefront.store import shop_came, shop_left


# A token is renewed so long before its end, or halfway if it lasts too short.
RENEWED_BEFORE = timedelta(minutes=10)


def opening_lock(app_id: ShopAppId, shop_domain: ShopDomain) -> str:
    return f"shop_opening:{app_id}:{shop_domain}"


def connection_lock(connection_id: ShopConnectionId) -> str:
    """The name the worker locks the connection by (`messaging_kit`'s `lock_name`)."""
    return f"{AggregateType.SHOP_CONNECTION}:{connection_id}"


def renewed_at(now: datetime, lasts: timedelta) -> datetime:
    """When to ask for the token after one given at `now`."""
    return now + lasts - min(RENEWED_BEFORE, lasts / 2)


@dataclass(frozen=True, kw_only=True)
class ShopStanding:
    """A shop's connection without its tokens."""

    id: ShopConnectionId
    merchant_id: MerchantId
    state: ConnectionState
    forgotten_at: datetime | None  # when its data was deleted; it is uninstalled


async def connection_of_shop(
    conn: Connection, app_id: ShopAppId, shop_domain: ShopDomain
) -> ShopStanding | None:
    return await fetch_one(
        conn,
        """
        SELECT id, merchant_id, state, forgotten_at FROM shop_connection
        WHERE app_id = %(app)s AND shop_domain = %(shop)s
        """,
        {"app": app_id, "shop": shop_domain},
        ShopStanding,
    )


@dataclass(frozen=True, kw_only=True)
class NamedShop:
    """A shop as our own pages name it, by its connection."""

    app_id: ShopAppId
    merchant_id: MerchantId
    shop_domain: ShopDomain
    state: ConnectionState


async def find_connection(
    conn: Connection, connection_id: ShopConnectionId
) -> NamedShop | None:
    return await fetch_one(
        conn,
        """
        SELECT app_id, merchant_id, shop_domain, state FROM shop_connection
        WHERE id = %(connection)s
        """,
        {"connection": connection_id},
        NamedShop,
    )


@dataclass(frozen=True)
class ShopAddress:
    """A shop as its platform names it, connected or not."""

    app_id: ShopAppId
    shop_domain: ShopDomain


async def address_of(conn: Connection, connection_id: ShopConnectionId) -> ShopAddress:
    return await one_row(
        conn,
        "SELECT app_id, shop_domain FROM shop_connection WHERE id = %(connection)s",
        {"connection": connection_id},
        ShopAddress,
    )


async def has_shop(conn: Connection, merchant_id: MerchantId) -> bool:
    """Now or before."""
    return await has_row(
        conn,
        "SELECT 1 FROM shop_connection WHERE merchant_id = %(merchant)s",
        {"merchant": merchant_id},
    )


async def share_connection_of_shop(
    conn: Connection, app_id: ShopAppId, shop_domain: ShopDomain
) -> ShopStanding | None:
    """Its row lock, shared: the shop stays as it is to the end of the transaction, so
    what is written of it comes before its deletion or not at all."""
    return await fetch_one(
        conn,
        """
        SELECT id, merchant_id, state, forgotten_at FROM shop_connection
        WHERE app_id = %(app)s AND shop_domain = %(shop)s
        FOR SHARE
        """,
        {"app": app_id, "shop": shop_domain},
        ShopStanding,
    )


async def lock_state(
    conn: Connection, connection_id: ShopConnectionId
) -> ConnectionState:
    """The connection's row lock, without its tokens."""
    return await one_value(
        conn,
        "SELECT state FROM shop_connection WHERE id = %(connection)s FOR UPDATE",
        {"connection": connection_id},
        ConnectionState,
    )


async def share_connection(
    conn: Connection, connection_id: ShopConnectionId
) -> ShopStanding:
    """As `share_connection_of_shop`, for one there is."""
    return await one_row(
        conn,
        """
        SELECT id, merchant_id, state, forgotten_at FROM shop_connection
        WHERE id = %(connection)s
        FOR SHARE
        """,
        {"connection": connection_id},
        ShopStanding,
    )


@dataclass(frozen=True)
class _ProductRow:
    id: ProductId
    platform_product_id: ShopProductId


async def platform_products_of(
    conn: Connection, connection_id: ShopConnectionId
) -> dict[ProductId, ShopProductId]:
    """What the shop calls each product of ours that is from it."""
    rows = await fetch_all(
        conn,
        """
        SELECT id, platform_product_id FROM shop_product
        WHERE connection_id = %(connection)s ORDER BY id
        """,
        {"connection": connection_id},
        _ProductRow,
    )
    found: dict[ProductId, ShopProductId] = {}
    for row in rows:
        found[row.id] = row.platform_product_id
    return found


def _access_place(connection_id: ShopConnectionId) -> str:
    return f"shop_connection.access_token:{connection_id}"


def _refresh_place(connection_id: ShopConnectionId) -> str:
    return f"shop_connection.refresh_token:{connection_id}"


def _write_key_place(connection_id: ShopConnectionId) -> str:
    return f"shop_connection.write_key:{connection_id}"


@dataclass(frozen=True, kw_only=True)
class _ConnectionRow:
    app_id: ShopAppId
    merchant_id: MerchantId
    shop_domain: ShopDomain
    state: ConnectionState
    access_number: int
    access_token: bytes | None
    access_ends_at: datetime | None
    refresh_token: bytes | None
    sealed_with: int | None
    write_key: bytes | None
    write_key_sealed_with: int | None
    copy_number: int


async def lock_connection(
    conn: Connection, secret_keys: SecretKeys, connection_id: ShopConnectionId
) -> LockedConnection:
    """The connection's row lock, to the end of the transaction, with its tokens
    opened. Every change of its state or tokens takes it."""
    row = await one_row(
        conn,
        """
        SELECT app_id, merchant_id, shop_domain, state, access_number, access_token,
               access_ends_at, refresh_token, sealed_with, write_key,
               write_key_sealed_with, copy_number
        FROM shop_connection WHERE id = %(connection)s FOR UPDATE
        """,
        {"connection": connection_id},
        _ConnectionRow,
    )
    access: ShopAccess | None = None
    if row.access_token is not None and row.sealed_with is not None:
        refresh_token: str | None = None
        if row.refresh_token is not None:
            refresh_token = unseal(
                secret_keys,
                _refresh_place(connection_id),
                row.refresh_token,
                row.sealed_with,
            )
        access = ShopAccess(
            token=unseal(
                secret_keys,
                _access_place(connection_id),
                row.access_token,
                row.sealed_with,
            ),
            ends_at=row.access_ends_at,
            refresh_token=refresh_token,
        )
    write_key: str | None = None
    if row.write_key is not None and row.write_key_sealed_with is not None:
        write_key = unseal(
            secret_keys,
            _write_key_place(connection_id),
            row.write_key,
            row.write_key_sealed_with,
        )
    return LockedConnection(
        id=connection_id,
        app_id=row.app_id,
        merchant_id=row.merchant_id,
        shop_domain=row.shop_domain,
        state=row.state,
        access_number=row.access_number,
        access=access,
        write_key=write_key,
        copy_number=row.copy_number,
    )


async def _record_change(
    conn: Connection,
    connection_id: ShopConnectionId,
    state: ConnectionState,
    actor: Actor,
    now: datetime,
) -> None:
    """Under the connection's row lock, or beside its insert."""
    number = await one_value(
        conn,
        """
        SELECT coalesce(max(number), 0) + 1 AS number FROM shop_connection_change
        WHERE connection_id = %(connection)s
        """,
        {"connection": connection_id},
        int,
    )
    await conn.execute(
        """
        INSERT INTO shop_connection_change
          (connection_id, number, state, changed_at, actor_kind, actor_id)
        VALUES (%(connection)s, %(number)s, %(state)s, %(now)s, %(actor_kind)s,
            %(actor_id)s)
        """,
        {
            "connection": connection_id,
            "number": number,
            "state": state,
            "now": now,
            "actor_kind": actor.kind.value,
            "actor_id": actor.id,
        },
    )


@dataclass(frozen=True)
class _SealedAccess:
    access_token: bytes
    refresh_token: bytes | None


def _sealed(
    secret_keys: SecretKeys,
    connection_id: ShopConnectionId,
    granted: AccessGranted,
    rng: random.Random,
) -> _SealedAccess:
    refresh_token: bytes | None = None
    if granted.refresh_token is not None:
        refresh_token = seal(
            secret_keys, _refresh_place(connection_id), granted.refresh_token, rng
        )
    return _SealedAccess(
        seal(secret_keys, _access_place(connection_id), granted.token, rng),
        refresh_token,
    )


async def _schedule_renewal(
    conn: Connection,
    connection_id: ShopConnectionId,
    access_number: int,
    lasts: timedelta,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> None:
    await append_fact(
        conn,
        ShopAccessDueV1(shop_connection_id=connection_id, access_number=access_number),
        actor,
        now,
        rng,
        deliver_at=renewed_at(now, lasts),
    )


async def connect_shop(
    conn: Connection,
    secret_keys: SecretKeys,
    app_id: ShopAppId,
    merchant_id: MerchantId,
    shop_domain: ShopDomain,
    granted: AccessGranted,
    prices_include_tax: bool | None,
    actor: Actor,
    now: datetime,
    rng: random.Random,
    *,
    media_origin: str | None = None,
) -> ShopConnectionId:
    """A shop's first connection, under its `opening_lock` and our app's row lock. The
    token answers every redaction: the caller saw that none came since it was asked
    for (`redacted_since`). `prices_include_tax`: None where the shop was not asked; its
    comparison, which starts at once, then says."""
    connection_id = ShopConnectionId(new_uuid7(now, rng))
    sealed = _sealed(secret_keys, connection_id, granted, rng)
    ends_at = None if granted.lasts is None else now + granted.lasts
    await conn.execute(
        """
        INSERT INTO shop_connection
          (id, app_id, merchant_id, shop_domain, state, access_number, access_token,
           access_ends_at, refresh_token, sealed_with, connected_at,
           prices_include_tax, tax_setting_number, media_origin)
        VALUES
          (%(id)s, %(app)s, %(merchant)s, %(shop)s, %(state)s, 1, %(access_token)s,
           %(ends_at)s, %(refresh_token)s, %(sealed_with)s, %(now)s, %(include_tax)s,
           %(setting_number)s, %(media_origin)s)
        """,
        {
            "id": connection_id,
            "app": app_id,
            "merchant": merchant_id,
            "shop": shop_domain,
            "state": ConnectionState.CONNECTED,
            "access_token": sealed.access_token,
            "ends_at": ends_at,
            "refresh_token": sealed.refresh_token,
            "sealed_with": secret_keys.current.number,
            "now": now,
            "include_tax": prices_include_tax,
            "setting_number": 0 if prices_include_tax is None else 1,
            "media_origin": media_origin,
        },
    )
    await _record_change(conn, connection_id, ConnectionState.CONNECTED, actor, now)
    await append_fact(
        conn, ShopConnectedV1(shop_connection_id=connection_id), actor, now, rng
    )
    await end_redactions(conn, app_id, shop_domain, RedactionEnd.STILL_INSTALLED, now)
    if granted.lasts is not None:
        await _schedule_renewal(conn, connection_id, 1, granted.lasts, actor, now, rng)
    await shop_came(conn, merchant_id, shop_domain, actor, now, rng)
    return connection_id


async def store_access(
    conn: Connection,
    secret_keys: SecretKeys,
    connection: LockedConnection,
    granted: AccessGranted,
    redactions: int,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> None:
    """The next token is in force, and the shop connected if it was not. Under the
    `connection_lock` that was held when it was asked for.

    `redactions`: how many the shop had asked for by then. If one came since, all stay
    open: the token may be from before it removed our app, and the doubt that came with
    the redaction asks again. The token is kept all the same, as the one before it may
    have been used up."""
    number = connection.access_number + 1
    sealed = _sealed(secret_keys, connection.id, granted, rng)
    ends_at = None if granted.lasts is None else now + granted.lasts
    await conn.execute(
        """
        UPDATE shop_connection
        SET state = %(state)s, access_number = %(number)s,
            access_token = %(access_token)s, access_ends_at = %(ends_at)s,
            refresh_token = %(refresh_token)s, sealed_with = %(sealed_with)s,
            forgotten_at = NULL,
            connected_at =
                CASE state WHEN 'connected' THEN connected_at ELSE %(now)s END
        WHERE id = %(connection)s
        """,
        {
            "state": ConnectionState.CONNECTED,
            "number": number,
            "access_token": sealed.access_token,
            "ends_at": ends_at,
            "refresh_token": sealed.refresh_token,
            "sealed_with": secret_keys.current.number,
            "now": now,
            "connection": connection.id,
        },
    )
    match connection.state:
        case ConnectionState.CONNECTED:
            pass
        case ConnectionState.NEEDS_RECONNECT | ConnectionState.UNINSTALLED:
            await shop_came(
                conn, connection.merchant_id, connection.shop_domain, actor, now, rng
            )
            await _record_change(
                conn, connection.id, ConnectionState.CONNECTED, actor, now
            )
            await append_fact(
                conn,
                ShopConnectedV1(shop_connection_id=connection.id),
                actor,
                now,
                rng,
            )
    app_id, shop_domain = connection.app_id, connection.shop_domain
    if not await redacted_since(conn, app_id, shop_domain, redactions):
        ended = RedactionEnd.STILL_INSTALLED
        await end_redactions(conn, app_id, shop_domain, ended, now)
    if granted.lasts is not None:
        await _schedule_renewal(
            conn, connection.id, number, granted.lasts, actor, now, rng
        )


async def keep_write_key(
    conn: Connection,
    secret_keys: SecretKeys,
    connection: LockedConnection,
    write_key: str,
    rng: random.Random,
) -> None:
    """In place of the one before. Of a shop that has our app."""
    assert connection.state != ConnectionState.UNINSTALLED, connection.id
    await conn.execute(
        """
        UPDATE shop_connection
        SET write_key = %(key)s, write_key_sealed_with = %(sealed_with)s
        WHERE id = %(connection)s
        """,
        {
            "key": seal(secret_keys, _write_key_place(connection.id), write_key, rng),
            "sealed_with": secret_keys.current.number,
            "connection": connection.id,
        },
    )


async def next_copy_number(conn: Connection, connection: LockedConnection) -> int:
    """Of a copy just made or cancelled in the shop: a read that begins from now sees
    what that did to its stock."""
    return await one_value(
        conn,
        """
        UPDATE shop_connection SET copy_number = copy_number + 1
        WHERE id = %(connection)s RETURNING copy_number
        """,
        {"connection": connection.id},
        int,
    )


async def record_media_origin(
    conn: Connection, connection_id: ShopConnectionId, media_origin: str | None
) -> None:
    """Under the connection's row lock: keep the self-hosted shop's image origin."""
    await conn.execute(
        """
        UPDATE shop_connection SET media_origin = %(origin)s
        WHERE id = %(connection)s AND media_origin IS DISTINCT FROM %(origin)s
        """,
        {"origin": media_origin, "connection": connection_id},
    )


async def media_origins_of(
    conn: Connection, merchant_id: MerchantId
) -> tuple[str, ...]:
    """The image origins of a merchant's connected self-hosted shops, for storefront
    CSP `img-src`."""
    origins = await all_values(
        conn,
        """
        SELECT DISTINCT media_origin FROM shop_connection
        WHERE merchant_id = %(merchant)s AND state = 'connected'
          AND media_origin IS NOT NULL
        ORDER BY media_origin
        """,
        {"merchant": merchant_id},
        str,
    )
    return tuple(origins)


async def end_access(
    conn: Connection,
    connection: LockedConnection,
    ended: ConnectionState,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> None:
    """The shop refused us: its tokens go, and only an opening brings it back."""
    assert ended != ConnectionState.CONNECTED
    await conn.execute(
        """
        UPDATE shop_connection
        SET state = %(state)s, access_token = NULL, access_ends_at = NULL,
            refresh_token = NULL, sealed_with = NULL,
            write_key = CASE WHEN %(gone)s THEN NULL ELSE write_key END,
            write_key_sealed_with =
                CASE WHEN %(gone)s THEN NULL ELSE write_key_sealed_with END,
            extension_key = CASE WHEN %(gone)s THEN NULL ELSE extension_key END,
            extension_key_sealed_with =
                CASE WHEN %(gone)s THEN NULL ELSE extension_key_sealed_with END
        WHERE id = %(connection)s
        """,
        {
            "state": ended,
            "gone": ended == ConnectionState.UNINSTALLED,
            "connection": connection.id,
        },
    )
    await _record_change(conn, connection.id, ended, actor, now)
    if ended == ConnectionState.UNINSTALLED:
        await shop_left(conn, connection.merchant_id, actor, now)
        await append_fact(
            conn, ShopUninstalledV1(shop_connection_id=connection.id), actor, now, rng
        )


@dataclass(frozen=True)
class Linked:
    """The shop is the merchant's once it installs our app."""


@dataclass(frozen=True)
class ShopHasMerchant:
    """The shop is connected, or was: whose it is stands."""

    merchant_id: MerchantId


async def link_shop(
    conn: Connection,
    app_id: ShopAppId,
    shop_domain: ShopDomain,
    merchant_id: MerchantId,
    actor: Actor,
    now: datetime,
) -> Linked | ShopHasMerchant:
    """Whose shop it is, before it installs. Under its `opening_lock`, so no opening
    makes it a new merchant meanwhile, and the newest link is the highest number."""
    standing = await connection_of_shop(conn, app_id, shop_domain)
    if standing is not None:
        return ShopHasMerchant(standing.merchant_id)
    number = await one_value(
        conn,
        """
        SELECT coalesce(max(number), 0) + 1 AS number FROM shop_link
        WHERE app_id = %(app)s AND shop_domain = %(shop)s
        """,
        {"app": app_id, "shop": shop_domain},
        int,
    )
    await conn.execute(
        """
        INSERT INTO shop_link
          (app_id, shop_domain, number, merchant_id, created_at, actor_kind, actor_id)
        VALUES (%(app)s, %(shop)s, %(number)s, %(merchant)s, %(now)s, %(actor_kind)s,
            %(actor_id)s)
        """,
        {
            "app": app_id,
            "shop": shop_domain,
            "number": number,
            "merchant": merchant_id,
            "now": now,
            "actor_kind": actor.kind.value,
            "actor_id": actor.id,
        },
    )
    return Linked()


async def linked_merchant(
    conn: Connection, app_id: ShopAppId, shop_domain: ShopDomain
) -> MerchantId | None:
    found = await maybe_value(
        conn,
        """
        SELECT merchant_id FROM shop_link
        WHERE app_id = %(app)s AND shop_domain = %(shop)s
        ORDER BY number DESC LIMIT 1
        """,
        {"app": app_id, "shop": shop_domain},
        uuid.UUID,
    )
    return None if found is None else MerchantId(found)


async def has_unmatched_notice(
    conn: Connection, app_id: ShopAppId, shop_domain: ShopDomain
) -> bool:
    return await has_row(
        conn,
        """
        SELECT 1 FROM shop_notice_unmatched
        WHERE app_id = %(app)s AND shop_domain = %(shop)s
        """,
        {"app": app_id, "shop": shop_domain},
    )
