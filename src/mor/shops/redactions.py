"""That a shop asked us to delete its data, and how that ended
(docs/design-storefront.md §9). Never commits.

Whoever writes or counts here holds the shop's connection by its row lock, shared or
not, or our app's while the shop has no connection. So a token is never taken for the
answer to a redaction that it was asked for before: `redacted_since` tells."""

from datetime import datetime

from postgresql_kit.rows import has_row, one_value

from mor.db.connect import Connection
from mor.ids import ShopAppId, ShopDomain, ShopInboxId
from mor.shops.records import RedactionEnd


async def record_redaction(
    conn: Connection,
    inbox_id: ShopInboxId,
    app_id: ShopAppId,
    shop_domain: ShopDomain,
    now: datetime,
) -> bool:
    """False if the webhook was read before."""
    return await has_row(
        conn,
        """
        INSERT INTO shop_redaction (inbox_id, app_id, shop_domain, asked_at)
        VALUES (%(inbox)s, %(app)s, %(shop)s, %(now)s)
        ON CONFLICT (inbox_id) DO NOTHING
        RETURNING inbox_id
        """,
        {"inbox": inbox_id, "app": app_id, "shop": shop_domain, "now": now},
    )


async def redactions_asked(
    conn: Connection, app_id: ShopAppId, shop_domain: ShopDomain
) -> int:
    """How many there ever were, to be read before a token is asked for."""
    return await one_value(
        conn,
        """
        SELECT count(*) AS asked FROM shop_redaction
        WHERE app_id = %(app)s AND shop_domain = %(shop)s
        """,
        {"app": app_id, "shop": shop_domain},
        int,
    )


async def redacted_since(
    conn: Connection, app_id: ShopAppId, shop_domain: ShopDomain, asked: int
) -> bool:
    """Whether the shop asked while we were asking for a token. What we got may then be
    from before it removed our app, and proves nothing."""
    return await redactions_asked(conn, app_id, shop_domain) != asked


async def has_open_redaction(
    conn: Connection, app_id: ShopAppId, shop_domain: ShopDomain
) -> bool:
    return await has_row(
        conn,
        """
        SELECT 1 FROM shop_redaction
        WHERE app_id = %(app)s AND shop_domain = %(shop)s AND ended IS NULL
        """,
        {"app": app_id, "shop": shop_domain},
    )


async def was_deleted(
    conn: Connection, app_id: ShopAppId, shop_domain: ShopDomain
) -> bool:
    """Of a shop that has no connection."""
    return await has_row(
        conn,
        """
        SELECT 1 FROM shop_redaction
        WHERE app_id = %(app)s AND shop_domain = %(shop)s AND ended = 'deleted'
        """,
        {"app": app_id, "shop": shop_domain},
    )


async def end_redactions(
    conn: Connection,
    app_id: ShopAppId,
    shop_domain: ShopDomain,
    ended: RedactionEnd,
    now: datetime,
) -> None:
    await conn.execute(
        """
        WITH open AS (
          SELECT inbox_id FROM shop_redaction
          WHERE app_id = %(app)s AND shop_domain = %(shop)s AND ended IS NULL
          ORDER BY inbox_id FOR UPDATE
        )
        UPDATE shop_redaction r SET ended = %(ended)s, ended_at = %(now)s
        FROM open WHERE r.inbox_id = open.inbox_id
        """,
        {"app": app_id, "shop": shop_domain, "ended": ended, "now": now},
    )
