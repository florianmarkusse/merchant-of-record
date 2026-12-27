"""How a merchant's storefront looks: its shop's logo and color
(docs/design-storefront.md §6). They are the shop's, kept on its connection, and go with
its data. Never commits."""

from postgresql_kit.rows import fetch_one

from mor.db.connect import Connection
from mor.ids import MerchantId, ShopConnectionId
from mor.shops.port import ShopBrand


NO_BRAND = ShopBrand(None, None)


async def record_brand(
    conn: Connection, connection_id: ShopConnectionId, brand: ShopBrand
) -> None:
    """What the shop has now, under the connection's row lock."""
    await conn.execute(
        """
        UPDATE shop_connection
        SET brand_logo_url = %(logo_url)s, brand_color = %(brand_color)s
        WHERE id = %(connection)s
        """,
        {
            "logo_url": brand.logo_url,
            "brand_color": brand.brand_color,
            "connection": connection_id,
        },
    )


async def brand_of(conn: Connection, merchant_id: MerchantId) -> ShopBrand:
    """Of several shops the one that came first, of those that have any: whole, never
    one's logo with another's color."""
    found = await fetch_one(
        conn,
        """
        SELECT c.brand_logo_url AS logo_url, c.brand_color
        FROM shop_connection c
        JOIN shop_connection_change f ON f.connection_id = c.id AND f.number = 1
        WHERE c.merchant_id = %(merchant)s AND c.state <> 'uninstalled'
          AND num_nonnulls(c.brand_logo_url, c.brand_color) > 0
        ORDER BY f.changed_at, c.id LIMIT 1
        """,
        {"merchant": merchant_id},
        ShopBrand,
    )
    return NO_BRAND if found is None else found
