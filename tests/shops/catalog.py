"""What a merchant does with its products at the fake platform, and whether we hold them
as its shop does (docs/design-storefront.md §5, §10). Every product is made up."""

from dataclasses import dataclass, field, replace

from postgresql_kit.rows import fetch_all, one_value

from mor.catalog.descriptions import text_of_html
from mor.db.connect import Connection, connect
from mor.ids import MerchantSku, ShopDomain, ShopItemId, ShopProductId, ShopVariantId
from tests.shops.support import SHOP, Shops, at_the_platform


@dataclass(frozen=True, kw_only=True)
class Size:
    """A variant in the merchant's shop."""

    platform_variant_id: ShopVariantId
    sku: MerchantSku | None
    stock: int | None = 5  # None: not counted
    price_minor: int = 890_000
    hs_code: str | None = "6204.49"


@dataclass(frozen=True, kw_only=True)
class Goods:
    """A product in the merchant's shop."""

    platform_product_id: ShopProductId
    title: str = "Linen shirt"
    description: str = "<p>Woven, <b>soft</b>.</p>"
    shared_stock: int | None = None
    active: bool = True
    sizes: tuple[Size, ...] = field(default=())


def size(product: str, name: str, sku: str | None) -> Size:
    return Size(
        platform_variant_id=ShopVariantId(f"{product}-{name}"),
        sku=None if sku is None else MerchantSku(sku),
    )


def goods(product: str, *skus: str) -> Goods:
    """One variant per SKU."""
    sizes: list[Size] = []
    for number, sku in enumerate(skus):
        sizes.append(size(product, str(number), sku))
    return Goods(platform_product_id=ShopProductId(product), sizes=tuple(sizes))


def item_of(platform_variant_id: ShopVariantId) -> ShopItemId:
    """What the shop counts its stock of, which is no variant's id."""
    return ShopItemId(f"item-{platform_variant_id}")


def with_stock(product: Goods, stock: int | None) -> Goods:
    """Its first variant's."""
    first = replace(product.sizes[0], stock=stock)
    return replace(product, sizes=(first, *product.sizes[1:]))


async def put(
    shops: Shops, product: Goods, push: str = "once", shop: ShopDomain = SHOP
) -> None:
    variants: list[dict[str, object]] = []
    for each in product.sizes:
        variants.append(
            {
                "variant": each.platform_variant_id,
                "option_values": [each.platform_variant_id.rpartition("-")[2]],
                "sku": each.sku,
                "price_minor": each.price_minor,
                "currency": "VND",
                "weight_g": 210,
                "item": item_of(each.platform_variant_id),
                "stock": each.stock,
                "origin_country": "VN",
                "hs_code": each.hs_code,
            }
        )
    await at_the_platform(
        shops,
        f"{shops.app.base_url}/{shop}/products",
        {
            "product": product.platform_product_id,
            "title": product.title,
            "description": product.description,
            "product_type": "Shirts",
            "active": product.active,
            "shared_stock": product.shared_stock,
            "option_names": ["Size"],
            "image_urls": ["https://shop.example/1.jpg", "http://shop.example/2.jpg"],
            "variants": variants,
            "push": push,
        },
    )


async def delete(
    shops: Shops,
    platform_product_id: ShopProductId,
    push: str = "once",
    shop: ShopDomain = SHOP,
) -> None:
    url = f"{shops.app.base_url}/{shop}/products/{platform_product_id}/delete"
    await at_the_platform(shops, url, {"push": push})


async def set_stock(
    shops: Shops,
    platform_variant_id: ShopVariantId,
    stock: int | None,
    push: str = "once",
    shop: ShopDomain = SHOP,
) -> None:
    await at_the_platform(
        shops,
        f"{shops.app.base_url}/{shop}/stock",
        {"variant": platform_variant_id, "stock": stock, "push": push},
    )


# --- ours beside the shop's ----------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class OnSale:
    """A variant with its product, or a product without any: what a buyer is shown."""

    platform_product_id: ShopProductId
    shared_stock: int | None
    active: bool
    title: str
    description: str
    option_names: list[str]
    platform_variant_id: ShopVariantId | None
    platform_item_id: ShopItemId | None
    position: int | None
    option_values: list[str] | None
    sku: MerchantSku | None
    price_minor: int | None
    currency: str | None
    weight_g: int | None
    stock: int | None
    origin_country: str | None


async def in_the_shop(conn: Connection, shop: ShopDomain) -> list[OnSale]:
    found = await fetch_all(
        conn,
        """
        SELECT p.product AS platform_product_id, p.active, p.shared_stock, p.title,
               p.description,
               p.option_names, v.variant AS platform_variant_id,
               v.item AS platform_item_id, v.position,
               v.option_values, v.sku, v.price_minor, v.currency::text AS currency,
               v.weight_g, v.stock, v.origin_country
        FROM fake_vendor.shop_fake_product p
        LEFT JOIN fake_vendor.shop_fake_variant v
          ON v.flavour = p.flavour AND v.app = p.app AND v.shop = p.shop
          AND v.product = p.product
        WHERE p.shop = %(shop)s
        ORDER BY p.flavour, p.app, p.shop, p.product, v.variant, v.flavour, v.app,
                 v.shop
        """,
        {"shop": shop},
        OnSale,
    )
    return [replace(each, description=text_of_html(each.description)) for each in found]


async def as_we_hold(conn: Connection, shop: ShopDomain) -> list[OnSale]:
    return await fetch_all(
        conn,
        """
        SELECT s.platform_product_id, p.state = 'active' AS active, p.shared_stock,
               t.title,
               t.description, p.option_names, v.platform_variant_id,
               v.platform_item_id, v.position,
               v.option_values, v.merchant_sku AS sku, v.price_minor,
               v.currency::text AS currency, v.weight_g, v.stock, v.origin_country
        FROM shop_connection c
        JOIN shop_product s ON s.connection_id = c.id
        JOIN product p ON p.id = s.id
        JOIN product_text t ON t.product_id = p.id
        LEFT JOIN variant v ON v.product_id = p.id
        WHERE c.shop_domain = %(shop)s AND p.state <> 'removed'
        ORDER BY s.platform_product_id, v.platform_variant_id, c.id, s.id, t.language,
                 t.product_id, v.id
        """,
        {"shop": shop},
        OnSale,
    )


async def check_same_as_the_shop(conn: Connection, shop: ShopDomain) -> None:
    ours, theirs = await as_we_hold(conn, shop), await in_the_shop(conn, shop)
    assert ours == theirs, f"{shop}: we hold {ours}, the shop has {theirs}"


async def is_synced(shops: Shops, shop: ShopDomain = SHOP) -> bool:
    async with await connect(shops.url) as conn:
        return await as_we_hold(conn, shop) == await in_the_shop(conn, shop)


async def code_of(shops: Shops, sku: str) -> str | None:
    """Our code in force for the SKU of the only merchant; None if there is none."""
    async with await connect(shops.url) as conn:
        found = await one_value(
            conn,
            """
            SELECT coalesce(
              (SELECT coalesce(hs_code, 'withdrawn') FROM sku_classification
               WHERE merchant_sku = %(sku)s ORDER BY number DESC, id LIMIT 1), 'never')
              AS code
            """,
            {"sku": sku},
            str,
        )
    return None if found in ("withdrawn", "never") else found
