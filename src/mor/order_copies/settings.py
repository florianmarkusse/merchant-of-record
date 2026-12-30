"""Where a shop's orders are kept, and when their label is booked: its merchant's choice
(docs/design-in-shop.md §1, §4). One place refuses what a shop cannot have, for the
merchant's page and the command line. Never commits."""

import random
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from postgresql_kit.rows import fetch_one

from mor.audit import Actor
from mor.db.connect import Connection
from mor.ids import ShopConnectionId
from mor.order_copies.records import Keeping, LabelBooking
from mor.order_copies.store import store_keeping
from mor.sealed import SecretKeys
from mor.shops import registry
from mor.shops.records import (
    ConnectionState,
    CopyStock,
    LockedConnection,
    ShopApp,
)
from mor.shops.store import keep_write_key


class KeepingBlocker(StrEnum):
    """Why a shop cannot have what was chosen."""

    NOT_INSTALLED = "not_installed"
    TAKES_NO_ORDERS = "takes_no_orders"  # its platform, from us
    TAKES_NO_STOCK = "takes_no_stock"  # its platform, for an order of ours
    NO_KEY = "no_key"  # none was given, and we hold none


@dataclass(frozen=True)
class KeepingSet:
    pass


def keepings_of(app: ShopApp) -> tuple[Keeping, ...]:
    """What the shops of its platform may choose from."""
    promised = registry.order_copies(app.platform, app.copies)
    if promised is None:
        return (Keeping.OURS_ALONE,)
    match promised.stock:
        case CopyStock.TAKES_STOCK:
            return (Keeping.OURS_ALONE, Keeping.ONCE_CONFIRMED, Keeping.ONCE_TAKEN)
        case CopyStock.RECORDS_ONLY:
            return (Keeping.OURS_ALONE, Keeping.ONCE_CONFIRMED)


@dataclass(frozen=True)
class KeptNow:
    keeping: Keeping
    has_key: bool  # one that may write orders; it goes when the shop uninstalls


@dataclass(frozen=True, kw_only=True)
class _SettingRow:
    has_key: bool
    copies: bool | None  # None: nobody chose yet
    label_booking: LabelBooking | None


async def kept_now(conn: Connection, connection_id: ShopConnectionId) -> KeptNow:
    row = await fetch_one(
        conn,
        """
        SELECT c.write_key IS NOT NULL AS has_key, s.copies, s.label_booking
        FROM shop_connection c
        LEFT JOIN shop_order_setting s ON s.connection_id = c.id
        WHERE c.id = %(shop)s
        ORDER BY c.id, s.number DESC NULLS LAST LIMIT 1
        """,
        {"shop": connection_id},
        _SettingRow,
    )
    assert row is not None, connection_id
    if row.copies is not True:
        return KeptNow(Keeping.OURS_ALONE, row.has_key)
    match row.label_booking:
        case LabelBooking.ONCE_TAKEN:
            return KeptNow(Keeping.ONCE_TAKEN, row.has_key)
        case LabelBooking.ONCE_CONFIRMED | None:
            return KeptNow(Keeping.ONCE_CONFIRMED, row.has_key)


async def choose_keeping(
    conn: Connection,
    secret_keys: SecretKeys,
    app: ShopApp,
    connection: LockedConnection,
    keeping: Keeping,
    write_key: str | None,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> KeepingSet | KeepingBlocker:
    """Of each order of the shop from now; those there are keep to what held as they
    were made. `write_key` None leaves the one we hold. `app` is the connection's."""
    if connection.state == ConnectionState.UNINSTALLED:
        return KeepingBlocker.NOT_INSTALLED
    if keeping not in keepings_of(app):
        if registry.order_copies(app.platform, app.copies) is None:
            return KeepingBlocker.TAKES_NO_ORDERS
        return KeepingBlocker.TAKES_NO_STOCK
    has_key = connection.write_key is not None or write_key is not None
    if keeping != Keeping.OURS_ALONE and not has_key:
        return KeepingBlocker.NO_KEY
    if write_key is not None:
        await keep_write_key(conn, secret_keys, connection, write_key, rng)
    await store_keeping(conn, connection.id, keeping, actor, now)
    return KeepingSet()
