"""Deleting what we hold of a shop that asked for it (docs/design-storefront.md §9):

    a webhook asks ─▶ a shop_redaction row ─┬─ uninstalled, or never connected:
                                            │    shop_redaction_asked ─▶ shop_redact
                                            └─ else its connection is doubted
        refused: shop_uninstalled ─▶ shop_redact
        granted: it has our app, and the redaction ends as still_installed

All goes in one transaction under the connection's row lock, then the merchant's, then
the products'. Whoever writes something of a shop looks at its connection under a lock
first, so nothing comes back after. A webhook that comes later loses its body as it is
read (`mor.shops.inbound`)."""

import random
from dataclasses import dataclass
from datetime import datetime

from messaging_kit.outcome import Applied, ConsumerOutcome, Stale
from postgresql_kit.rows import has_row, one_row

from mor.audit import Actor, ActorKind
from mor.catalog.forgetting import (
    forget_entered,
    forget_prices,
    forget_products,
    has_products,
)
from mor.db.connect import Connection
from mor.ids import ActorId, MerchantId, ShopAppId, ShopConnectionId, ShopDomain
from mor.merchants.store import lock_merchant
from mor.messaging.facts import ShopRedactionAskedV1, ShopUninstalledV1
from mor.shops.apps import lock_app
from mor.shops.records import ConnectionState, RedactionEnd
from mor.shops.redactions import end_redactions, has_open_redaction
from mor.shops.store import connection_of_shop, lock_state


FORGETTER = Actor(ActorKind.SYSTEM, ActorId("shop_redact"))


@dataclass(frozen=True)
class _ShopRow:
    app_id: ShopAppId
    shop_domain: ShopDomain


async def _shop_of(
    conn: Connection, fact: ShopRedactionAskedV1 | ShopUninstalledV1
) -> _ShopRow:
    match fact:
        case ShopRedactionAskedV1(inbox_id=inbox_id):
            return await one_row(
                conn,
                "SELECT app_id, shop_domain FROM shop_redaction"
                " WHERE inbox_id = %(inbox)s",
                {"inbox": inbox_id},
                _ShopRow,
            )
        case ShopUninstalledV1(shop_connection_id=connection_id):
            return await one_row(
                conn,
                "SELECT app_id, shop_domain FROM shop_connection WHERE id = %(id)s",
                {"id": connection_id},
                _ShopRow,
            )


async def forget_shop(
    conn: Connection,
    fact: ShopRedactionAskedV1 | ShopUninstalledV1,
    now: datetime,
    rng: random.Random,
) -> ConsumerOutcome:
    """Consumer `shop_redact`. That the shop asked, and that it is uninstalled, are
    each committed with a fact that runs this, so whichever commits second sees both."""
    shop = await _shop_of(conn, fact)
    standing = await connection_of_shop(conn, shop.app_id, shop.shop_domain)
    if standing is None:
        await lock_app(conn, shop.app_id)
        if await connection_of_shop(conn, shop.app_id, shop.shop_domain) is not None:
            return Stale()  # it connected since, which ended the redaction
    elif await lock_state(conn, standing.id) != ConnectionState.UNINSTALLED:
        return Stale()  # connected since, or doubted: the answer decides
    if not await has_open_redaction(conn, shop.app_id, shop.shop_domain):
        return Stale()
    if standing is not None:
        merchant_known = await lock_merchant(conn, standing.merchant_id)
        assert merchant_known, "the connection's foreign key"
        await forget_products(
            conn, standing.merchant_id, standing.id, FORGETTER, now, rng
        )
        await forget_prices(conn, standing.id)
        if await _was_its_last(conn, standing.merchant_id, standing.id):
            await forget_entered(conn, standing.merchant_id)
        await conn.execute(
            """
            UPDATE shop_connection
            SET forgotten_at = %(now)s, brand_logo_url = NULL, brand_color = NULL
            WHERE id = %(id)s
            """,
            {"now": now, "id": standing.id},
        )
    await _forget_bodies(conn, shop.app_id, shop.shop_domain)
    await end_redactions(conn, shop.app_id, shop.shop_domain, RedactionEnd.DELETED, now)
    return Applied()


async def _was_its_last(
    conn: Connection, merchant_id: MerchantId, connection_id: ShopConnectionId
) -> bool:
    """Whether nothing of the merchant uses what it entered in our app any more. Under
    its lock, so that of two shops deleted at once the second sees the first."""
    if await has_products(conn, merchant_id):
        return False
    return not await has_row(
        conn,
        """
        SELECT 1 FROM shop_connection
        WHERE merchant_id = %(merchant)s AND id <> %(connection)s
          AND forgotten_at IS NULL
        """,
        {"merchant": merchant_id, "connection": connection_id},
    )


async def _forget_bodies(
    conn: Connection, app_id: ShopAppId, shop_domain: ShopDomain
) -> None:
    await conn.execute(
        """
        WITH told AS (
          SELECT id FROM shop_inbox
          WHERE app_id = %(app)s AND shop_domain = %(shop)s AND body IS NOT NULL
          ORDER BY id FOR UPDATE
        )
        UPDATE shop_inbox i SET body = NULL FROM told WHERE i.id = told.id
        """,
        {"app": app_id, "shop": shop_domain},
    )
