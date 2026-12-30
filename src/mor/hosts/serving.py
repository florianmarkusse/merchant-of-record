"""Where a merchant's buyers are sent (docs/design-in-shop.md §3): its own address while
we serve that, and else ours."""

from mor.config import Settings
from mor.db.connect import Connection
from mor.hosts.names import origin_at
from mor.hosts.records import HostUse
from mor.hosts.store import served_host
from mor.ids import MerchantId
from mor.storefront.addresses import storefront_origin
from mor.storefront.records import Storefront


async def storefront_address(
    conn: Connection, settings: Settings, storefront: Storefront
) -> str:
    own = await served_host(conn, storefront.merchant_id, HostUse.STOREFRONT)
    if own is None:
        return storefront_origin(settings, storefront.slug)
    return origin_at(settings, own)


async def checkout_address(
    conn: Connection, settings: Settings, merchant_id: MerchantId
) -> str:
    """Of new links to a checkout or an order. Those we gave before go on at ours."""
    own = await served_host(conn, merchant_id, HostUse.CHECKOUT)
    return settings.self_url if own is None else origin_at(settings, own)
