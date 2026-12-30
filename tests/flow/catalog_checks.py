"""What holds of every shop's products as we hold them (docs/design-storefront.md §4,
§5, §10), whatever the merchant, the platform and the worker did, in whatever order.
Each check reads only, so a concurrent run's monitor makes them too."""

from dataclasses import dataclass
from typing import LiteralString

from postgresql_kit.rows import fetch_all, has_row, one_value

from mor.db.connect import Connection
from mor.ids import (
    HsCode,
    MerchantId,
    MerchantSku,
    ProductClassificationId,
    ProductId,
    ShopConnectionId,
    ShopDomain,
    ShopProductId,
)
from mor.shops.records import CatalogRunState, ConnectionState
from tests.flow.connecting_checks import unhandled_but_renewals


@dataclass(frozen=True, kw_only=True)
class _RunRow:
    connection_id: ShopConnectionId
    number: int
    state: CatalogRunState
    due: int


async def _check_runs(conn: Connection) -> None:
    """Numbered without a gap, only the newest under way, and that one has a page to
    come: a run that nothing goes on with would keep the next night's from starting."""
    runs = await fetch_all(
        conn,
        """
        SELECT r.connection_id, r.number, r.state,
               (SELECT count(*) FROM outbox o
                JOIN outbox_delivery d ON d.message_id = o.id
                WHERE o.aggregate_id = r.id AND d.handled_at IS NULL) AS due
        FROM catalog_run r ORDER BY r.connection_id, r.number
        """,
        {},
        _RunRow,
    )
    newest: dict[ShopConnectionId, int] = {}
    for run in runs:
        assert run.number == newest.get(run.connection_id, 0) + 1, runs
        newest[run.connection_id] = run.number
    for run in runs:
        if run.state != CatalogRunState.RUNNING:
            continue
        assert run.number == newest[run.connection_id], runs
        assert run.due >= 1, f"nothing goes on with {run}"


@dataclass(frozen=True, kw_only=True)
class _NewestRun:
    shop_domain: ShopDomain
    number: int
    next_due: bool


async def _check_next_night(conn: Connection) -> None:
    """After a finished comparison the next one waits, if none was made since."""
    finished = await fetch_all(
        conn,
        """
        SELECT c.shop_domain, r.number, EXISTS (
                 SELECT 1 FROM outbox o JOIN outbox_delivery d ON d.message_id = o.id
                 WHERE o.aggregate_id = c.id AND o.message_type = 'catalog_run_due'
                   AND (o.payload ->> 'run_number')::integer = r.number
               ) AS next_due
        FROM catalog_run r JOIN shop_connection c ON c.id = r.connection_id
        WHERE r.state = 'finished' ORDER BY c.id, r.number
        """,
        {},
        _NewestRun,
    )
    for run in finished:
        assert run.next_due, run


@dataclass(frozen=True, kw_only=True)
class _HeldRow:
    platform_product_id: ShopProductId
    read: bool
    state: str | None
    variants: int


async def _check_products(conn: Connection) -> None:
    """A product is there exactly when it was read last as one the shop has, and one
    that the shop removed carries nothing."""
    held = await fetch_all(
        conn,
        """
        SELECT s.platform_product_id, s.read_digest IS NOT NULL AS read,
               p.state::text AS state,
               (SELECT count(*) FROM variant v WHERE v.product_id = p.id) AS variants
        FROM shop_product s LEFT JOIN product p ON p.id = s.id
        ORDER BY s.connection_id, s.platform_product_id
        """,
        {},
        _HeldRow,
    )
    for product in held:
        assert product.read == (product.state not in (None, "removed")), product
        assert product.state != "removed" or product.variants == 0, product


@dataclass(frozen=True, kw_only=True)
class _SkuRow:
    merchant_id: MerchantId
    merchant_sku: MerchantSku
    product_ids: list[ProductId]
    pools: int


@dataclass(frozen=True)
class _DecidedRow:
    decided_by: ProductClassificationId | None
    hs_code: HsCode


async def _check_codes(conn: Connection) -> None:
    """The code of a SKU that one product alone carries, or several that list one good
    from one pool, is the one they all have, and none where they differ or one has none:
    we would else sell goods under a code set for others. Nothing in these runs sets the
    code of a SKU by itself."""
    skus = await fetch_all(
        conn,
        """
        SELECT p.merchant_id, v.merchant_sku,
               array_agg(DISTINCT p.id ORDER BY p.id) AS product_ids,
               count(DISTINCT v.stock_pool_id) AS pools
        FROM variant v JOIN product p ON p.id = v.product_id
        WHERE v.merchant_sku IS NOT NULL
        GROUP BY p.merchant_id, v.merchant_sku
        ORDER BY p.merchant_id, v.merchant_sku
        """,
        {},
        _SkuRow,
    )
    for sku in skus:
        if len(sku.product_ids) > 1 and sku.pools > 1:
            continue
        decided: list[_DecidedRow] = []
        for product_id in sku.product_ids:
            decided.extend(
                await fetch_all(
                    conn,
                    """
                    SELECT id AS decided_by, hs_code FROM product_classification
                    WHERE product_id = %(product)s ORDER BY number DESC LIMIT 1
                    """,
                    {"product": product_id},
                    _DecidedRow,
                )
            )
        in_force = await fetch_all(
            conn,
            """
            SELECT product_classification_id AS decided_by, hs_code
            FROM sku_classification
            WHERE merchant_id = %(merchant)s AND merchant_sku = %(sku)s
              AND hs_code IS NOT NULL
              AND number = (
                SELECT max(number) FROM sku_classification
                WHERE merchant_id = %(merchant)s AND merchant_sku = %(sku)s
              )
            ORDER BY id
            """,
            {"merchant": sku.merchant_id, "sku": sku.merchant_sku},
            _DecidedRow,
        )
        all_agree = len(decided) == len(sku.product_ids)
        for decision in decided:
            all_agree = all_agree and decision.hs_code == decided[0].hs_code
        if all_agree:
            assert len(in_force) == 1, (sku, decided, in_force)
            assert in_force[0] in decided, (sku, decided, in_force)
        else:
            assert in_force == [], (sku, decided, in_force)


@dataclass(frozen=True, kw_only=True)
class _AnswersRow:
    id: ShopConnectionId
    include_tax: bool | None
    setting_number: int
    forgotten: bool
    answers: int
    newest: int
    newest_setting: int


async def _check_answers(conn: Connection) -> None:
    """Numbered without a gap, none for a setting the shop never had, and of a deleted
    shop we know no setting."""
    shops = await fetch_all(
        conn,
        """
        SELECT c.id, c.prices_include_tax AS include_tax,
               c.tax_setting_number AS setting_number,
               c.forgotten_at IS NOT NULL AS forgotten, count(a.number) AS answers,
               coalesce(max(a.number), 0) AS newest,
               coalesce(max(a.tax_setting_number), 0) AS newest_setting
        FROM shop_connection c LEFT JOIN shop_price_answer a ON a.connection_id = c.id
        GROUP BY c.id ORDER BY c.id
        """,
        {},
        _AnswersRow,
    )
    for shop in shops:
        assert shop.answers == shop.newest, shop
        assert shop.newest_setting <= shop.setting_number, shop
        assert not shop.forgotten or shop.include_tax is None, shop


async def check_tax_setting(conn: Connection, shop: ShopDomain) -> None:
    """After a comparison: whether its prices include tax is what the shop says."""
    ours = await one_value(
        conn,
        """
        SELECT coalesce(prices_include_tax::text, 'not read') AS setting
        FROM shop_connection WHERE shop_domain = %(shop)s ORDER BY id
        """,
        {"shop": shop},
        str,
    )
    theirs = await one_value(
        conn,
        """
        SELECT coalesce(max(taxes_included::text), 'no shop') AS setting
        FROM fake_vendor.shop_fake_shop WHERE shop = %(shop)s
        """,
        {"shop": shop},
        str,
    )
    assert ours == theirs, f"{shop}: we hold {ours}, the shop has {theirs}"


async def check_brand(conn: Connection, shop: ShopDomain) -> None:
    """After a comparison: its storefront looks as the shop does."""
    ours = await one_value(
        conn,
        """
        SELECT concat_ws(' ', coalesce(brand_logo_url, 'no logo'),
                         coalesce(brand_color, 'no color')) AS brand
        FROM shop_connection WHERE shop_domain = %(shop)s ORDER BY id
        """,
        {"shop": shop},
        str,
    )
    theirs = await one_value(
        conn,
        """
        SELECT concat_ws(' ', coalesce(max(logo_url), 'no logo'),
                         coalesce(max(color), 'no color')) AS brand
        FROM fake_vendor.shop_fake_shop WHERE shop = %(shop)s
        """,
        {"shop": shop},
        str,
    )
    assert ours == theirs, f"{shop}: we hold {ours}, the shop has {theirs}"


async def check_catalog(conn: Connection) -> None:
    await _check_answers(conn)
    await _check_runs(conn)
    await _check_next_night(conn)
    await _check_products(conn)
    await _check_codes(conn)


async def is_told_and_read(conn: Connection, shop: ShopDomain) -> bool:
    """Whether the shop is connected, every webhook of it reached us, and nothing is
    left to do that is due before the next night: what we hold is then the shop's."""
    connected = await has_row(
        conn,
        """
        SELECT 1 FROM shop_connection
        WHERE shop_domain = %(shop)s AND state = %(connected)s
        """,
        {"shop": shop, "connected": ConnectionState.CONNECTED},
    )
    waiting = await one_value(
        conn,
        """
        SELECT count(*) FROM fake_vendor.shop_fake_webhook
        WHERE shop = %(shop)s AND push <> 'delivered'
        """,
        {"shop": shop},
        int,
    )
    undone = await unhandled_but_renewals(conn)
    return connected and waiting == 0 and undone == 0


async def _some(conn: Connection, counted: LiteralString) -> bool:
    return await one_value(conn, counted, {}, int) > 0


async def catalog_reached(conn: Connection) -> set[str]:
    """The milestones that the run's own rows tell of."""
    reached: set[str] = set()
    if await _some(
        conn,
        """
        SELECT count(*) FROM shop_connection c
        WHERE EXISTS (
          SELECT 1 FROM shop_redaction r WHERE r.app_id = c.app_id
            AND r.shop_domain = c.shop_domain AND r.ended = 'deleted'
        ) AND EXISTS (
          SELECT 1 FROM catalog_run a WHERE a.connection_id = c.id AND a.listed > 0
        )
        """,
    ):
        reached.add("a shop with products deleted")
    if await _some(
        conn,
        """
        SELECT count(*) FROM shop_connection c
        JOIN shop_connection o ON o.merchant_id = c.merchant_id AND o.id <> c.id
        WHERE o.forgotten_at IS NULL AND EXISTS (
          SELECT 1 FROM shop_redaction r WHERE r.app_id = c.app_id
            AND r.shop_domain = c.shop_domain AND r.ended = 'deleted'
        )
        """,
    ):
        reached.add("a shop deleted beside one that stays")
    if await _some(
        conn,
        """
        SELECT count(*) FROM outbox
        WHERE message_type = 'product_doubted' AND actor_id = 'shop_stock_match'
        """,
    ):
        reached.add("kept news matched")
    if await _some(
        conn,
        """
        SELECT count(*) FROM outbox o JOIN outbox_delivery d ON d.message_id = o.id
        WHERE o.message_type = 'product_doubted' AND o.actor_id = 'shop_product_read'
          AND d.not_before = o.created_at  -- or it was asked too often
        """,
    ):
        reached.add("a new listing counted its good otherwise")
    if await _some(
        conn,
        "SELECT count(*) FROM catalog_run WHERE state = 'finished'",
    ):
        reached.add("a run finished")
    if await _some(
        conn,
        "SELECT count(*) FROM catalog_run WHERE state = 'stopped'",
    ):
        reached.add("a run stopped")
    if await _some(
        conn,
        "SELECT count(*) FROM catalog_run WHERE state = 'replaced'",
    ):
        reached.add("a run replaced")
    if await _some(
        conn,
        "SELECT count(*) FROM catalog_run WHERE pages > 1",
    ):
        reached.add("a run of several pages")
    if await _some(
        conn,
        "SELECT count(*) FROM catalog_run WHERE missing > 0",
    ):
        reached.add("a run found what was missing")
    if await _some(
        conn,
        """
        SELECT count(*) FROM outbox_delivery d JOIN outbox o ON o.id = d.message_id
        WHERE o.message_type = 'catalog_run_due' AND d.handled_at IS NOT NULL
        """,
    ):
        reached.add("a night's run")
    if await _some(
        conn,
        "SELECT count(*) FROM product WHERE state = 'removed'",
    ):
        reached.add("a product removed")
    if await _some(
        conn,
        "SELECT count(*) FROM sku_classification WHERE hs_code IS NULL",
    ):
        reached.add("a code withdrawn")
    if await _some(
        conn,
        """
        SELECT count(*) FROM sku_classification
        WHERE actor_id = 'shop_product_read' AND hs_code IS NOT NULL
        """,
    ):
        reached.add("a code followed a SKU")
    if await _some(
        conn,
        """
        SELECT count(*) FROM (
          SELECT p.merchant_id, v.merchant_sku FROM variant v
          JOIN product p ON p.id = v.product_id WHERE v.merchant_sku IS NOT NULL
          GROUP BY p.merchant_id, v.merchant_sku
          HAVING count(DISTINCT p.id) > 1 AND count(DISTINCT v.stock_pool_id) > 1
        ) AS twice
        """,
    ):
        reached.add("a SKU given twice")
    if await _some(
        conn,
        """
        SELECT count(*) FROM (
          SELECT p.merchant_id, v.merchant_sku FROM variant v
          JOIN product p ON p.id = v.product_id
          JOIN sku_classification k ON k.merchant_id = p.merchant_id
            AND k.merchant_sku = v.merchant_sku
          WHERE k.hs_code IS NOT NULL AND NOT EXISTS (
            SELECT 1 FROM sku_classification n
            WHERE n.merchant_id = k.merchant_id AND n.merchant_sku = k.merchant_sku
              AND n.number > k.number
          )
          GROUP BY p.merchant_id, v.merchant_sku
          HAVING count(DISTINCT p.id) > 1 AND count(DISTINCT v.stock_pool_id) = 1
        ) AS listed
        """,
    ):
        reached.add("one good's listings have one code")
    if await _some(
        conn,
        """
        SELECT count(*) FROM (
          SELECT v.product_id FROM variant v
          GROUP BY v.product_id, v.option_values HAVING count(*) > 1
        ) AS twice
        """,
    ):
        reached.add("a choice given twice")
    if await _some(
        conn,
        """
        SELECT count(*) FROM shop_price_answer a
        JOIN shop_connection c ON c.id = a.connection_id
        WHERE a.tax_setting_number < c.tax_setting_number
        """,
    ):
        reached.add("an answer lapsed")
    if await _some(
        conn,
        "SELECT count(*) FROM shop_connection WHERE shop_domain = 'wool.example'",
    ):
        reached.add("a shop connected during the run")
    if await _some(
        conn,
        """
        SELECT count(*) FROM outbox_delivery d JOIN outbox o ON o.id = d.message_id
        WHERE o.message_type = 'shop_access_due' AND d.handled_at IS NOT NULL
        """,
    ):
        reached.add("a token renewed")
    return reached
