"""Our app at each shop platform (docs/design-storefront.md §2, §9): one row per
platform and environment, its secrets sealed. Never commits."""

import random
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from postgresql_kit.rows import fetch_one, has_row, maybe_value

from mor.db.connect import Connection
from mor.ids import ShopAppId, ShopClientId, ShopSigningKeyId
from mor.messaging.guard import DuplicateGuard
from mor.provider_accounts import ProviderAccountKind
from mor.sealed import SecretKeys, seal, unseal
from mor.shops.records import (
    CopyStock,
    OrderCopies,
    ShopApp,
    ShopPlatform,
    SigningKey,
    SyncMode,
    TokenMode,
)


def _secret_place(app_id: ShopAppId) -> str:
    return f"shop_app.client_secret:{app_id}"


def _key_place(app_id: ShopAppId) -> str:
    return f"shop_app.signing_key:{app_id}"


async def create_app(
    conn: Connection,
    secret_keys: SecretKeys,
    app: ShopApp,
    now: datetime,
    rng: random.Random,
) -> None:
    signing_key_id: ShopSigningKeyId | None = None
    signing_key: bytes | None = None
    if app.signing_key is not None:
        signing_key_id = app.signing_key.key_id
        signing_key = seal(
            secret_keys, _key_place(app.id), app.signing_key.private_pem, rng
        )
    client_secret: bytes | None = None
    sealed_with: int | None = None
    if app.client_secret is not None:
        client_secret = seal(secret_keys, _secret_place(app.id), app.client_secret, rng)
        sealed_with = secret_keys.current.number
    await conn.execute(
        """
        INSERT INTO shop_app
          (id, platform, kind, name, base_url, timeout_ms, token_mode, sync_mode,
           client_id, client_secret, signing_key_id, signing_key, sealed_with,
           copy_stock, copy_guard, created_at)
        VALUES
          (%(id)s, %(platform)s, %(kind)s, %(name)s, %(base_url)s, %(timeout_ms)s,
           %(token_mode)s, %(sync_mode)s, %(client_id)s, %(client_secret)s,
           %(signing_key_id)s, %(signing_key)s, %(sealed_with)s,
           %(copy_stock)s, %(copy_guard)s, %(now)s)
        """,
        {
            "id": app.id,
            "platform": app.platform,
            "kind": app.kind,
            "name": app.name,
            "base_url": app.base_url,
            "timeout_ms": int(app.timeout.total_seconds() * 1000),
            "token_mode": app.token_mode,
            "sync_mode": app.sync_mode,
            "client_id": app.client_id,
            "client_secret": client_secret,
            "signing_key_id": signing_key_id,
            "signing_key": signing_key,
            "sealed_with": sealed_with,
            "copy_stock": None if app.copies is None else app.copies.stock,
            "copy_guard": None if app.copies is None else app.copies.guard,
            "now": now,
        },
    )


@dataclass(frozen=True, kw_only=True)
class _AppRow:
    platform: ShopPlatform
    kind: ProviderAccountKind
    name: str
    base_url: str
    timeout_ms: int
    token_mode: TokenMode
    sync_mode: SyncMode
    client_id: ShopClientId | None
    client_secret: bytes | None
    signing_key_id: ShopSigningKeyId | None
    signing_key: bytes | None
    sealed_with: int | None
    copy_stock: CopyStock | None
    copy_guard: DuplicateGuard | None


async def find_app(
    conn: Connection, secret_keys: SecretKeys, app_id: ShopAppId
) -> ShopApp | None:
    """The app with its secrets opened."""
    row = await fetch_one(
        conn,
        """
        SELECT platform, kind, name, base_url, timeout_ms, token_mode, sync_mode,
               client_id, client_secret, signing_key_id, signing_key, sealed_with,
               copy_stock, copy_guard
        FROM shop_app WHERE id = %(app)s
        """,
        {"app": app_id},
        _AppRow,
    )
    if row is None:
        return None
    signing_key: SigningKey | None = None
    if (
        row.signing_key_id is not None
        and row.signing_key is not None
        and row.sealed_with is not None
    ):
        signing_key = SigningKey(
            row.signing_key_id,
            unseal(secret_keys, _key_place(app_id), row.signing_key, row.sealed_with),
        )
    client_secret: str | None = None
    if row.client_secret is not None and row.sealed_with is not None:
        client_secret = unseal(
            secret_keys, _secret_place(app_id), row.client_secret, row.sealed_with
        )
    copies: OrderCopies | None = None
    if row.copy_stock is not None and row.copy_guard is not None:
        copies = OrderCopies(row.copy_stock, row.copy_guard)
    return ShopApp(
        id=app_id,
        platform=row.platform,
        kind=row.kind,
        name=row.name,
        base_url=row.base_url,
        timeout=timedelta(milliseconds=row.timeout_ms),
        token_mode=row.token_mode,
        sync_mode=row.sync_mode,
        client_id=row.client_id,
        client_secret=client_secret,
        signing_key=signing_key,
        copies=copies,
    )


async def read_app(
    conn: Connection, secret_keys: SecretKeys, app_id: ShopAppId
) -> ShopApp:
    """For an id of ours, so it is there. One from outside: `find_app`."""
    found = await find_app(conn, secret_keys, app_id)
    assert found is not None, app_id
    return found


async def lock_app(conn: Connection, app_id: ShopAppId) -> None:
    """Our app's row lock, which stands for its shops that have no connection to lock:
    whoever makes one, or deletes what such a shop sent us, takes it. Before a
    connection's, where a step takes both.

    `FOR NO KEY UPDATE`: a webhook coming in need not wait. No app is ever deleted."""
    known = await has_row(
        conn,
        "SELECT 1 FROM shop_app WHERE id = %(app)s FOR NO KEY UPDATE",
        {"app": app_id},
    )
    assert known, "the caller read the app"


async def share_app(conn: Connection, app_id: ShopAppId) -> None:
    """Keeps `lock_app` waiting to the end of the transaction."""
    known = await has_row(
        conn, "SELECT 1 FROM shop_app WHERE id = %(app)s FOR SHARE", {"app": app_id}
    )
    assert known, "the caller read the app"


async def app_named(conn: Connection, name: str) -> ShopAppId | None:
    found = await maybe_value(
        conn, "SELECT id FROM shop_app WHERE name = %(name)s", {"name": name}, uuid.UUID
    )
    return None if found is None else ShopAppId(found)
