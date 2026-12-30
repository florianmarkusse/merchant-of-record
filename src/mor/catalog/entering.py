"""Who may enter something of a merchant's catalog, and under which locks
(docs/design-storefront.md §9): the shop's row lock, then the merchant's, which
`mor.shops.forgetting` takes in the same order. So what a merchant enters is there
before its data is deleted, and goes with it, or is refused. Never commits."""

from dataclasses import dataclass

from mor.db.connect import Connection
from mor.ids import MerchantId, ShopConnectionId
from mor.merchants.store import lock_merchant
from mor.shops.records import ConnectionState
from mor.shops.store import has_shop, share_connection


@dataclass(frozen=True)
class LockedEntry:
    """Whose catalog it is, under its lock to the end of the transaction. Made only by
    `lock_entry`, `lock_entry_without_shop` and `lock_entry_by_hand`."""

    merchant_id: MerchantId


@dataclass(frozen=True)
class ShopLeft:
    """It removed our app: nothing is entered from it."""


async def lock_entry(
    conn: Connection, connection_id: ShopConnectionId
) -> LockedEntry | ShopLeft:
    """From our app in a shop. The caller knows that there is such a connection. The
    shop's lock is shared, so its products are read meanwhile."""
    shop = await share_connection(conn, connection_id)
    match shop.state:
        case ConnectionState.UNINSTALLED:
            return ShopLeft()
        case ConnectionState.CONNECTED | ConnectionState.NEEDS_RECONNECT:
            pass
    return await lock_entry_by_hand(conn, shop.merchant_id)


@dataclass(frozen=True)
class HasShop:
    """It has a shop, or had one: what it enters goes in from there."""


async def lock_entry_without_shop(
    conn: Connection, merchant_id: MerchantId
) -> LockedEntry | HasShop:
    """From our own pages, for a merchant that never had a shop. One whose shops all
    left is refused as `lock_entry` refuses it: what it entered would outlive the
    deletion of its data."""
    entry = await lock_entry_by_hand(conn, merchant_id)
    return HasShop() if await has_shop(conn, merchant_id) else entry


async def lock_entry_by_hand(conn: Connection, merchant_id: MerchantId) -> LockedEntry:
    """By one of us, for a merchant with or without a shop."""
    await lock_merchant(conn, merchant_id)
    return LockedEntry(merchant_id)
