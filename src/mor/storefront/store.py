"""Storefronts and their states (docs/design-storefront.md §3, §6). Whoever changes a
state holds the merchant's row lock, so paying and starting a checkout, which take it
shared, see a storefront that stands still. Never commits.

    preview ─▶ live ⇄ paused; each ─▶ closed (the merchant's last shop uninstalled)
    closed ─▶ preview (a shop installed our app again)
"""

import base64
import random
from datetime import datetime

from postgresql_kit.rows import fetch_one, has_row, one_value

from mor.audit import Actor
from mor.checkout.records import CheckoutSession
from mor.db.connect import Connection
from mor.ids import (
    MerchantId,
    ShopDomain,
    StorefrontId,
    StorefrontSlug,
    new_uuid7,
)
from mor.merchants.store import lock_merchant, read_merchant
from mor.storefront.records import Storefront, StorefrontState
from mor.storefront.slugs import numbered, slug_from


_COLUMNS = "id, merchant_id, slug, state, preview_token, marketplace_listed, example"


async def storefront_of(conn: Connection, merchant_id: MerchantId) -> Storefront | None:
    """None for a merchant that never had a shop."""
    return await fetch_one(
        conn,
        f"SELECT {_COLUMNS} FROM storefront WHERE merchant_id = %(merchant)s",
        {"merchant": merchant_id},
        Storefront,
    )


async def storefront_by_id(conn: Connection, storefront_id: StorefrontId) -> Storefront:
    found = await fetch_one(
        conn,
        f"SELECT {_COLUMNS} FROM storefront WHERE id = %(id)s",
        {"id": storefront_id},
        Storefront,
    )
    assert found is not None, "a foreign key names it, and none is ever removed"
    return found


async def storefront_at(conn: Connection, slug: StorefrontSlug) -> Storefront | None:
    """The one with this address, now or before: the caller compares its slug."""
    return await fetch_one(
        conn,
        f"""
        SELECT {_COLUMNS} FROM storefront
        WHERE id = (SELECT k.storefront_id FROM storefront_slug k
                    WHERE k.slug = %(slug)s)
        """,
        {"slug": slug},
        Storefront,
    )


async def _claim(
    conn: Connection, slug: StorefrontSlug, storefront_id: StorefrontId
) -> bool:
    """False: another storefront has it, or was live under it. That one's row is not
    locked, as whoever tries the next number would hold it, and could wait for the
    storefront that is leaving it for that number."""
    claimed = await has_row(
        conn,
        """
        INSERT INTO storefront_slug (slug, storefront_id)
        VALUES (%(slug)s, %(storefront)s)
        ON CONFLICT (slug) DO NOTHING
        RETURNING slug
        """,
        {"slug": slug, "storefront": storefront_id},
    )
    if claimed:
        return True
    # Its own from before, which only the holder of its merchant's lock takes away.
    return await has_row(
        conn,
        """
        SELECT 1 FROM storefront_slug
        WHERE slug = %(slug)s AND storefront_id = %(storefront)s
        """,
        {"slug": slug, "storefront": storefront_id},
    )


async def change_slug(
    conn: Connection, storefront: Storefront, slug: StorefrontSlug, now: datetime
) -> bool:
    """Its address from now, under the merchant's lock, which `storefront` was read
    under. The one before leads to it if it ever was live, and else is free again.
    False: the address is another's."""
    if slug == storefront.slug:
        return True
    if not await _claim(conn, slug, storefront.id):
        return False
    await conn.execute(
        "UPDATE storefront SET slug = %(slug)s WHERE id = %(id)s",
        {"slug": slug, "id": storefront.id},
    )
    match storefront.state:
        case StorefrontState.LIVE | StorefrontState.PAUSED:  # buyers can look at both
            await _keep_slug(conn, slug, now)
        case StorefrontState.PREVIEW | StorefrontState.CLOSED:
            pass
    await conn.execute(
        "DELETE FROM storefront_slug WHERE slug = %(slug)s AND live_at IS NULL",
        {"slug": storefront.slug},
    )
    return True


async def _keep_slug(conn: Connection, slug: StorefrontSlug, now: datetime) -> None:
    """Buyers find it there: no other merchant ever gets it."""
    await conn.execute(
        "UPDATE storefront_slug SET live_at = %(now)s"
        " WHERE slug = %(slug)s AND live_at IS NULL",
        {"now": now, "slug": slug},
    )


async def _record_change(
    conn: Connection,
    storefront_id: StorefrontId,
    state: StorefrontState,
    actor: Actor,
    now: datetime,
) -> None:
    """Under the merchant's lock, which gives the number."""
    number = await one_value(
        conn,
        "SELECT coalesce(max(number), 0) + 1 AS number FROM storefront_change"
        " WHERE storefront_id = %(storefront)s",
        {"storefront": storefront_id},
        int,
    )
    await conn.execute(
        """
        INSERT INTO storefront_change
          (storefront_id, number, state, changed_at, actor_kind, actor_id)
        VALUES (%(storefront)s, %(number)s, %(state)s, %(now)s, %(actor_kind)s,
                %(actor_id)s)
        """,
        {
            "storefront": storefront_id,
            "number": number,
            "state": state,
            "now": now,
            "actor_kind": actor.kind,
            "actor_id": actor.id,
        },
    )


async def move(
    conn: Connection,
    storefront: Storefront,
    state: StorefrontState,
    actor: Actor,
    now: datetime,
) -> None:
    """Under the merchant's lock, which `storefront` was read under."""
    await conn.execute(
        "UPDATE storefront SET state = %(state)s WHERE id = %(id)s",
        {"state": state, "id": storefront.id},
    )
    if state == StorefrontState.LIVE:
        await _keep_slug(conn, storefront.slug, now)
    await _record_change(conn, storefront.id, state, actor, now)


async def _insert(
    conn: Connection,
    merchant_id: MerchantId,
    slug: StorefrontSlug,
    actor: Actor,
    now: datetime,
    rng: random.Random,
    *,
    example: bool,
) -> None:
    """In preview, under the first of the slug's numbers that nobody has."""
    storefront_id = StorefrontId(new_uuid7(now, rng))
    token = base64.urlsafe_b64encode(rng.randbytes(32)).decode().rstrip("=")
    number = 1
    while not await _claim(conn, numbered(slug, number), storefront_id):
        number += 1
    await conn.execute(
        """
        INSERT INTO storefront
          (id, merchant_id, slug, state, preview_token, marketplace_listed, example,
           created_at)
        VALUES (%(id)s, %(merchant)s, %(slug)s, %(state)s, %(token)s, false,
                %(example)s, %(now)s)
        """,
        {
            "id": storefront_id,
            "merchant": merchant_id,
            "slug": numbered(slug, number),
            "state": StorefrontState.PREVIEW,
            "token": token,
            "example": example,
            "now": now,
        },
    )
    await _record_change(conn, storefront_id, StorefrontState.PREVIEW, actor, now)


async def make_example(
    conn: Connection,
    merchant_id: MerchantId,
    slug: StorefrontSlug,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> None:
    """The storefront of a merchant of our own with made-up products, if it has none."""
    await lock_merchant(conn, merchant_id)
    if await storefront_of(conn, merchant_id) is None:
        await _insert(conn, merchant_id, slug, actor, now, rng, example=True)


async def shop_came(
    conn: Connection,
    merchant_id: MerchantId,
    shop_domain: ShopDomain,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> None:
    """A shop of the merchant connected, for the first time or after it had left: its
    storefront is there, and open to be made live again if it was closed. After the
    connection's row lock."""
    await lock_merchant(conn, merchant_id)
    storefront = await storefront_of(conn, merchant_id)
    if storefront is None:
        seller = await read_merchant(conn, merchant_id)
        slug = slug_from(seller.display_name, shop_domain)
        await _insert(conn, merchant_id, slug, actor, now, rng, example=False)
    elif storefront.state == StorefrontState.CLOSED:
        await move(conn, storefront, StorefrontState.PREVIEW, actor, now)


async def shop_left(
    conn: Connection, merchant_id: MerchantId, actor: Actor, now: datetime
) -> None:
    """A shop of the merchant uninstalled our app, which the caller wrote: with its last
    one the storefront closes. After the connection's row lock. The merchant's is taken
    whichever shop it is: of two that leave at once the second sees the first, and who
    starts a checkout holds it shared and so sees none of them leave."""
    await lock_merchant(conn, merchant_id)
    has_shop = await has_row(
        conn,
        """
        SELECT 1 FROM shop_connection
        WHERE merchant_id = %(merchant)s AND state <> 'uninstalled'
        """,
        {"merchant": merchant_id},
    )
    if has_shop:
        return
    storefront = await storefront_of(conn, merchant_id)
    assert storefront is not None, "made with the merchant's first shop"
    if storefront.state != StorefrontState.CLOSED:
        await move(conn, storefront, StorefrontState.CLOSED, actor, now)


async def may_be_paid(conn: Connection, session: CheckoutSession) -> bool:
    """Whether what a checkout started in lets it still be paid. The pay step asks it
    under the merchant's lock, shared, which a shop that leaves takes too (`shop_left`);
    a page asks it only to show it."""
    if session.connection_id is not None:
        return await has_row(
            conn,
            """
            SELECT 1 FROM shop_connection
            WHERE id = %(connection)s AND state <> 'uninstalled'
            """,
            {"connection": session.connection_id},
        )
    if session.storefront_id is None:
        return True  # of the API
    storefront = await storefront_by_id(conn, session.storefront_id)
    match storefront.state:
        case StorefrontState.LIVE | StorefrontState.PAUSED:
            return True
        # In preview again: it closed since the checkout started.
        case StorefrontState.CLOSED | StorefrontState.PREVIEW:
            return False
