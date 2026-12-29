"""What a shop sends us, one path for every platform (docs/design-storefront.md §5,
§9; docs/design-messaging.md §7):

    raw bytes ─▶ store_inbox (once per delivery id) + shop_inbox_stored
    shop_inbox_decode (per app): "uninstalled" doubts the shop's connection, or is
        kept as a shop_notice_unmatched row with its fact while there is none;
        a product, or the product of an item whose stock changed, is doubted
        (`mor.shops.syncing`), or the item kept as a shop_stock_unmatched row
    shop_notice_match (on shop_notice_unmatched, and on shop_connected): a kept notice
        doubts the connection of the shop it names

A shop that asks for its data to be deleted becomes a shop_redaction row, which
`mor.shops.forgetting` acts on. Decoding holds the shop's connection by a shared lock,
or our app's while it has none, so that nothing it writes comes after the deletion. A
webhook of a shop already deleted loses its body here.

An uninstalled notice is not believed: it may come late, after the shop installed our
app again. It makes us ask for a token (`mor.shops.renewing`), and the answer decides.

A notice and its connection may come in either order. The kept notice and the
connection are each committed with the fact that runs the match, so whichever commits
second sees both. A doubt too many costs one more ask.

News of a product of a shop that is not connected is dropped: connecting it reads its
whole catalog, after the news."""

import random
from dataclasses import dataclass
from datetime import datetime

from messaging_kit.outcome import Applied, ConsumerOutcome, Stale
from postgresql_kit.rows import has_row, one_row

from mor.audit import Actor, ActorKind
from mor.db.connect import Connection
from mor.ids import (
    ActorId,
    ShopAppId,
    ShopConnectionId,
    ShopDeliveryId,
    ShopDomain,
    ShopInboxId,
    ShopItemId,
    ShopTopic,
    new_uuid7,
)
from mor.messaging.facts import (
    ShopAccessDoubtedV1,
    ShopConnectedV1,
    ShopInboxStoredV1,
    ShopNoticeUnmatchedV1,
    ShopRedactionAskedV1,
    ShopStockUnmatchedV2,
)
from mor.messaging.store import append_fact
from mor.shops import registry
from mor.shops.apps import share_app
from mor.shops.port import (
    OtherNotice,
    ProductChanged,
    RedactionAsked,
    StockChanged,
    UndecodableNotice,
    Uninstalled,
)
from mor.shops.records import ConnectionState, ShopPlatform
from mor.shops.redactions import record_redaction, was_deleted
from mor.shops.store import (
    ShopStanding,
    connection_of_shop,
    has_unmatched_notice,
    share_connection_of_shop,
)
from mor.shops.syncing import doubt_product, name_product, products_with_item
from mor.vendor_inbox import (
    AlreadyStored,
    Stored,
    UndecodableInbox,
    UndecodableKind,
)


RECEIVER = Actor(ActorKind.SYSTEM, ActorId("shop_inbox"))
DECODER = Actor(ActorKind.SYSTEM, ActorId("shop_inbox_decode"))
MATCHER = Actor(ActorKind.SYSTEM, ActorId("shop_notice_match"))


async def store_inbox(
    conn: Connection,
    app_id: ShopAppId,
    delivery_id: ShopDeliveryId | None,
    shop_domain: ShopDomain,
    topic: ShopTopic,
    body: bytes | None,
    now: datetime,
    rng: random.Random,
) -> Stored[ShopInboxId] | AlreadyStored:
    """Keep the raw bytes with the fact that starts their decoding. Unique on the
    platform's delivery id; one without any is always new. No body: it is not kept.
    Never commits."""
    inbox_id = ShopInboxId(new_uuid7(now, rng))
    inserted = await has_row(
        conn,
        """
        INSERT INTO shop_inbox
          (id, app_id, delivery_id, shop_domain, topic, body, received_at)
        VALUES (%(id)s, %(app)s, %(delivery)s, %(shop)s, %(topic)s, %(body)s, %(now)s)
        ON CONFLICT (app_id, delivery_id) DO NOTHING
        RETURNING id
        """,
        {
            "id": inbox_id,
            "app": app_id,
            "delivery": delivery_id,
            "shop": shop_domain,
            "topic": topic,
            "body": body,
            "now": now,
        },
    )
    if not inserted:
        return AlreadyStored()
    await append_fact(
        conn,
        ShopInboxStoredV1(shop_app_id=app_id, inbox_id=inbox_id),
        RECEIVER,
        now,
        rng,
    )
    return Stored(inbox_id)


@dataclass(frozen=True, kw_only=True)
class _InboxRow:
    platform: ShopPlatform
    shop_domain: ShopDomain
    topic: ShopTopic
    body: bytes | None


async def _doubt(
    conn: Connection,
    connection_id: ShopConnectionId,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> None:
    await append_fact(
        conn, ShopAccessDoubtedV1(shop_connection_id=connection_id), actor, now, rng
    )


async def decode_inbox(
    conn: Connection, stored: ShopInboxStoredV1, now: datetime, rng: random.Random
) -> ConsumerOutcome:
    """Consumer `shop_inbox_decode`. Its locks are shared ones (see the module's
    docstring): who hears of the notice decides under its own."""
    app_id = stored.shop_app_id
    notice = await one_row(
        conn,
        """
        SELECT a.platform, i.shop_domain, i.topic, i.body
        FROM shop_inbox i JOIN shop_app a ON a.id = i.app_id
        WHERE i.id = %(inbox)s
        """,
        {"inbox": stored.inbox_id},
        _InboxRow,
    )
    standing = await share_connection_of_shop(conn, app_id, notice.shop_domain)
    if standing is None:
        await share_app(conn, app_id)
        standing = await share_connection_of_shop(conn, app_id, notice.shop_domain)
    if await _is_forgotten(conn, app_id, notice.shop_domain, standing):
        await _forget_body(conn, stored.inbox_id)
    connected = standing is not None and standing.state == ConnectionState.CONNECTED
    match registry.read_notice(notice.platform, notice.topic, notice.body):
        case OtherNotice():
            return Stale()  # nothing listens to it yet; the bytes stay
        case UndecodableNotice(detail=detail):
            raise UndecodableInbox(UndecodableKind.SHOP_NOTICE, stored.inbox_id, detail)
        case ProductChanged(platform_product_id=platform_product_id):
            if standing is None or not connected:
                return Stale()
            product_id = await name_product(
                conn, standing.id, platform_product_id, now, rng
            )
            await doubt_product(conn, product_id, DECODER, now, rng)
            return Applied()
        case StockChanged(platform_item_id=platform_item_id):
            if standing is None or not connected:
                return Stale()
            return await _doubt_stock(
                conn, stored.inbox_id, standing.id, platform_item_id, now, rng
            )
        case RedactionAsked():
            return await _ask_redaction(
                conn, stored, notice.shop_domain, standing, now, rng
            )
        case Uninstalled():
            pass
    if standing is not None:
        await _doubt(conn, standing.id, DECODER, now, rng)
        return Applied()
    kept = await has_row(
        conn,
        """
        INSERT INTO shop_notice_unmatched (inbox_id, app_id, shop_domain, recorded_at)
        VALUES (%(inbox)s, %(app)s, %(shop)s, %(now)s)
        ON CONFLICT (inbox_id) DO NOTHING
        RETURNING inbox_id
        """,
        {
            "inbox": stored.inbox_id,
            "app": app_id,
            "shop": notice.shop_domain,
            "now": now,
        },
    )
    if not kept:
        return Stale()  # decoded before: its fact went out then
    await append_fact(
        conn,
        ShopNoticeUnmatchedV1(shop_app_id=app_id, shop_domain=notice.shop_domain),
        DECODER,
        now,
        rng,
    )
    return Applied()


async def _is_forgotten(
    conn: Connection,
    app_id: ShopAppId,
    shop_domain: ShopDomain,
    standing: ShopStanding | None,
) -> bool:
    """Whether we deleted the shop's data, and it has not connected since."""
    if standing is None:
        return await was_deleted(conn, app_id, shop_domain)
    return standing.forgotten_at is not None


async def _forget_body(conn: Connection, inbox_id: ShopInboxId) -> None:
    await conn.execute(
        "UPDATE shop_inbox SET body = NULL WHERE id = %(inbox)s AND body IS NOT NULL",
        {"inbox": inbox_id},
    )


async def _ask_redaction(
    conn: Connection,
    stored: ShopInboxStoredV1,
    shop_domain: ShopDomain,
    standing: ShopStanding | None,
    now: datetime,
    rng: random.Random,
) -> ConsumerOutcome:
    """A shop that we hold for uninstalled is deleted. Another is doubted first, as it
    may have installed our app again since it asked."""
    app_id = stored.shop_app_id
    if not await record_redaction(conn, stored.inbox_id, app_id, shop_domain, now):
        return Stale()  # decoded before: its fact went out then
    if standing is not None and standing.state != ConnectionState.UNINSTALLED:
        await _doubt(conn, standing.id, DECODER, now, rng)
        return Applied()
    await append_fact(
        conn,
        ShopRedactionAskedV1(shop_app_id=app_id, inbox_id=stored.inbox_id),
        DECODER,
        now,
        rng,
    )
    return Applied()


async def _doubt_stock(
    conn: Connection,
    inbox_id: ShopInboxId,
    connection_id: ShopConnectionId,
    platform_item_id: ShopItemId,
    now: datetime,
    rng: random.Random,
) -> ConsumerOutcome:
    """A platform names the item alone. One we do not know may be in a product that is
    being read at this moment, from before its stock changed: the news is kept."""
    product_ids = await products_with_item(conn, connection_id, platform_item_id)
    for product_id in product_ids:
        await doubt_product(conn, product_id, DECODER, now, rng)
    if product_ids:
        return Applied()
    kept = await has_row(
        conn,
        """
        INSERT INTO shop_stock_unmatched
          (inbox_id, connection_id, platform_item_id, recorded_at)
        VALUES (%(inbox)s, %(connection)s, %(item)s, %(now)s)
        ON CONFLICT (inbox_id) DO NOTHING
        RETURNING inbox_id
        """,
        {
            "inbox": inbox_id,
            "connection": connection_id,
            "item": platform_item_id,
            "now": now,
        },
    )
    if not kept:
        return Stale()  # decoded before: its fact went out then
    await append_fact(
        conn,
        ShopStockUnmatchedV2(
            shop_connection_id=connection_id, platform_item_id=platform_item_id
        ),
        DECODER,
        now,
        rng,
    )
    return Applied()


@dataclass(frozen=True)
class _ShopRow:
    app_id: ShopAppId
    shop_domain: ShopDomain


async def match_notice(
    conn: Connection,
    fact: ShopNoticeUnmatchedV1 | ShopConnectedV1,
    now: datetime,
    rng: random.Random,
) -> ConsumerOutcome:
    """Consumer `shop_notice_match`. Locks nothing (see the module's docstring)."""
    match fact:
        case ShopNoticeUnmatchedV1(shop_app_id=app_id, shop_domain=shop_domain):
            standing = await connection_of_shop(conn, app_id, shop_domain)
            if standing is None:
                return Stale()  # its connection, once there is one, runs the match
            connection_id = standing.id
        case ShopConnectedV1(shop_connection_id=connection_id):
            shop = await one_row(
                conn,
                "SELECT app_id, shop_domain FROM shop_connection WHERE id = %(id)s",
                {"id": connection_id},
                _ShopRow,
            )
            if not await has_unmatched_notice(conn, shop.app_id, shop.shop_domain):
                return Stale()
    await _doubt(conn, connection_id, MATCHER, now, rng)
    return Applied()
