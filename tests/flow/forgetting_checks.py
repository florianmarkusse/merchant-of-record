"""What is left of a shop whose data we deleted (docs/design-storefront.md §9), whatever
ran beside the deletion."""

import random
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime

from postgresql_kit.connection import transaction
from postgresql_kit.rows import fetch_all, has_row, one_value

from mor.catalog.boxes import Box, set_boxes
from mor.catalog.defaults import (
    MakerDetails,
    add_maker,
    set_shop_defaults,
    set_type_weight,
)
from mor.catalog.entering import lock_entry_by_hand
from mor.db.connect import Connection
from mor.ids import CountryCode, MerchantId, ShopConnectionId, ShopDomain
from mor.shops.records import RedactionEnd
from tests.flow.catalog_actions import STAFF


@dataclass(frozen=True, kw_only=True)
class _Left:
    id: ShopConnectionId
    shop_domain: ShopDomain
    products: int
    named: int
    news: int
    answers: int
    bodies: int
    numbers: int
    pools: int
    variants: int


@dataclass(frozen=True, kw_only=True)
class _Entered:
    id: MerchantId
    defaults: int
    weights: int
    makers: int
    boxes: int
    codes: int
    in_force: int


async def check_forgotten(conn: Connection) -> None:
    """In any snapshot. A webhook that is not read yet may still have its body. The
    maker and the code that a checkout's line names stay, and a row says of the code
    that it holds no longer."""
    left = await fetch_all(
        conn,
        """
        SELECT c.id, c.shop_domain,
          (SELECT count(*) FROM product p WHERE p.connection_id = c.id) AS products,
          (SELECT count(*) FROM shop_product s WHERE s.connection_id = c.id) AS named,
          (SELECT count(*) FROM shop_stock_unmatched u
           WHERE u.connection_id = c.id) AS news,
          (SELECT count(*) FROM shop_price_answer a
           WHERE a.connection_id = c.id) AS answers,
          (SELECT count(*) FROM storefront_quantity q
           WHERE q.connection_id = c.id) AS numbers,
          (SELECT count(*) FROM stock_pool k
           WHERE k.connection_id = c.id) AS pools,
          (SELECT count(*) FROM shop_variant s
           WHERE s.connection_id = c.id) AS variants,
          (SELECT count(*) FROM shop_inbox i
           JOIN outbox o ON o.aggregate_id = i.app_id
             AND o.message_type = 'shop_inbox_stored'
             AND o.payload ->> 'inbox_id' = i.id::text
           JOIN outbox_delivery d ON d.message_id = o.id
           WHERE i.app_id = c.app_id AND i.shop_domain = c.shop_domain
             AND i.body IS NOT NULL AND d.handled_at IS NOT NULL) AS bodies
        FROM shop_connection c WHERE c.forgotten_at IS NOT NULL ORDER BY c.id
        """,
        {},
        _Left,
    )
    for shop in left:
        found = (shop.products, shop.named, shop.news, shop.answers, shop.bodies)
        assert found == (0, 0, 0, 0, 0), shop
        assert (shop.numbers, shop.pools, shop.variants) == (0, 0, 0), shop
    unconnected = await one_value(
        conn,
        """
        SELECT count(*) FROM shop_inbox i
        JOIN outbox o ON o.aggregate_id = i.app_id
          AND o.message_type = 'shop_inbox_stored'
          AND o.payload ->> 'inbox_id' = i.id::text
        JOIN outbox_delivery d ON d.message_id = o.id
        WHERE i.body IS NOT NULL AND d.handled_at IS NOT NULL
          AND EXISTS (
            SELECT 1 FROM shop_redaction r WHERE r.app_id = i.app_id
              AND r.shop_domain = i.shop_domain AND r.ended = 'deleted'
          )
          AND NOT EXISTS (
            SELECT 1 FROM shop_connection c
            WHERE c.app_id = i.app_id AND c.shop_domain = i.shop_domain
          )
        """,
        {},
        int,
    )
    assert unconnected == 0, "bodies of a deleted shop that never connected"
    entered = await fetch_all(
        conn,
        """
        SELECT m.id,
          (SELECT count(*) FROM catalog_defaults e
           WHERE e.merchant_id = m.id) AS defaults,
          (SELECT count(*) FROM product_type_weight e
           WHERE e.merchant_id = m.id) AS weights,
          (SELECT count(*) FROM maker e WHERE e.merchant_id = m.id
             AND NOT EXISTS (SELECT 1 FROM checkout_session_line l
                             WHERE l.maker_id = e.id)) AS makers,
          (SELECT count(*) FROM merchant_box_set e
           WHERE e.merchant_id = m.id) AS boxes,
          (SELECT count(*) FROM sku_classification e
           WHERE e.merchant_id = m.id
             AND NOT EXISTS (SELECT 1 FROM checkout_session_line l
                             WHERE l.classification_id = e.id)
             AND NOT (e.hs_code IS NULL AND EXISTS (
               SELECT 1 FROM checkout_session_line l
               JOIN sku_classification s ON s.id = l.classification_id
               WHERE s.merchant_id = e.merchant_id
                 AND s.merchant_sku = e.merchant_sku
             ))) AS codes,
          (SELECT count(*) FROM sku_classification e
           WHERE e.merchant_id = m.id AND e.hs_code IS NOT NULL
             AND NOT EXISTS (SELECT 1 FROM sku_classification n
                             WHERE n.merchant_id = e.merchant_id
                               AND n.merchant_sku = e.merchant_sku
                               AND n.number > e.number)) AS in_force
        FROM merchant m
        WHERE EXISTS (SELECT 1 FROM shop_connection c WHERE c.merchant_id = m.id)
          AND NOT EXISTS (
            SELECT 1 FROM shop_connection c
            WHERE c.merchant_id = m.id AND c.forgotten_at IS NULL
          )
        ORDER BY m.id
        """,
        {},
        _Entered,
    )
    for left_over in entered:
        kept = (
            left_over.defaults,
            left_over.weights,
            left_over.makers,
            left_over.boxes,
            left_over.codes,
            left_over.in_force,
        )
        assert kept == (0, 0, 0, 0, 0, 0), left_over


async def still_entered(
    conn: Connection, merchant_ids: set[MerchantId]
) -> set[MerchantId]:
    """What these merchants entered stays while one of their shops is not deleted. Who
    has it still, as one that comes back enters it again."""
    left: set[MerchantId] = set()
    for merchant_id in sorted(merchant_ids):
        shops = await one_value(
            conn,
            """
            SELECT count(*) FROM shop_connection
            WHERE merchant_id = %(merchant)s AND forgotten_at IS NULL
            """,
            {"merchant": merchant_id},
            int,
        )
        defaults = await one_value(
            conn,
            "SELECT count(*) FROM catalog_defaults WHERE merchant_id = %(merchant)s",
            {"merchant": merchant_id},
            int,
        )
        if defaults > 0:
            left.add(merchant_id)
        else:
            assert shops == 0, f"{merchant_id} lost it with a shop left"
    return left


async def has_entered(conn: Connection) -> bool:
    """Whether any merchant still has what it entered."""
    return await one_value(conn, "SELECT count(*) FROM catalog_defaults", {}, int) > 0


async def install_now(conn: Connection, shop: ShopDomain) -> int:
    """How often the shop has installed our app."""
    return await one_value(
        conn,
        """
        SELECT coalesce(max(install), 0) FROM fake_vendor.shop_fake_shop
        WHERE shop = %(shop)s
        """,
        {"shop": shop},
        int,
    )


async def note_redaction(
    conn: Connection, install_asked: dict[str, int], shop: ShopDomain
) -> None:
    """For `check_redactions`, once the shop asked."""
    seq = await one_value(
        conn,
        """
        SELECT max(seq) FROM fake_vendor.shop_fake_webhook
        WHERE shop = %(shop)s AND about = 'shop/redact'
        """,
        {"shop": shop},
        int,
    )
    install_asked[f"dlv_{seq:012d}"] = await install_now(conn, shop)


@dataclass(frozen=True, kw_only=True)
class _Redaction:
    delivery: str
    shop_domain: ShopDomain
    ended: RedactionEnd | None


async def check_redactions(
    conn: Connection, install_asked: Mapping[str, int], *, all_ended: bool
) -> set[RedactionEnd]:
    """`install_asked`: which install of our app the shop had removed when it asked, by
    delivery id. A token says that the shop has our app only if it installed it since;
    one that did not is deleted. How they ended."""
    redactions = await fetch_all(
        conn,
        """
        SELECT i.delivery_id AS delivery, r.shop_domain, r.ended
        FROM shop_redaction r JOIN shop_inbox i ON i.id = r.inbox_id
        ORDER BY r.inbox_id
        """,
        {},
        _Redaction,
    )
    ends: set[RedactionEnd] = set()
    for redaction in redactions:
        installed_since = (
            await install_now(conn, redaction.shop_domain)
            > install_asked[redaction.delivery]
        )
        if redaction.ended is None:
            assert not all_ended, redaction
            continue
        ends.add(redaction.ended)
        if redaction.ended == RedactionEnd.STILL_INSTALLED:
            assert installed_since, redaction
    return ends


async def ends_of_this_install(
    conn: Connection, install_asked: Mapping[str, int], shop: ShopDomain
) -> list[RedactionEnd]:
    """How those that the shop asked since it last installed our app ended, of the ones
    that reached us."""
    now = await install_now(conn, shop)
    ended = await fetch_all(
        conn,
        """
        SELECT i.delivery_id AS delivery, r.shop_domain, r.ended
        FROM shop_redaction r JOIN shop_inbox i ON i.id = r.inbox_id
        WHERE r.shop_domain = %(shop)s AND r.ended IS NOT NULL
        ORDER BY r.inbox_id
        """,
        {"shop": shop},
        _Redaction,
    )
    found: list[RedactionEnd] = []
    for redaction in ended:
        assert redaction.ended is not None
        if install_asked[redaction.delivery] == now:
            found.append(redaction.ended)
    return found


async def is_forgotten(conn: Connection, connection_id: ShopConnectionId) -> bool:
    return await has_row(
        conn,
        """
        SELECT 1 FROM shop_connection
        WHERE id = %(connection)s AND forgotten_at IS NOT NULL
        """,
        {"connection": connection_id},
    )


async def enter(
    conn: Connection, merchant_id: MerchantId, now: datetime, rng: random.Random
) -> None:
    """What a merchant enters in our app."""
    async with transaction(conn):
        maker = MakerDetails(
            name="Weaver Co.",
            line1="1 Loom Street",
            line2=None,
            city="Hue",
            region=None,
            postcode=None,
            country=CountryCode("VN"),
        )
        entry = await lock_entry_by_hand(conn, merchant_id)
        maker_id = await add_maker(conn, entry, maker, STAFF, now, rng)
        await set_shop_defaults(conn, entry, CountryCode("VN"), maker_id, STAFF, now)
        await set_type_weight(conn, entry, "Shirts", 200, STAFF, now)
        box = Box(
            name="Small",
            length_mm=200,
            width_mm=150,
            height_mm=50,
            weight_g=40,
            max_goods_g=900,
        )
        await set_boxes(conn, entry, (box,), STAFF, now, rng)


async def redactions_read(conn: Connection, shop: ShopDomain) -> int:
    """How many of the shop's webhooks that ask for its deletion we have read."""
    return await one_value(
        conn,
        "SELECT count(*) FROM shop_redaction WHERE shop_domain = %(shop)s",
        {"shop": shop},
        int,
    )
