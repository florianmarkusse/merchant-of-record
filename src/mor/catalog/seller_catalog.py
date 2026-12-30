"""All we know of a merchant's products, read at once for a page: the staff's, and the
merchant's own (docs/design-storefront.md §4, §9). It only reads."""

from dataclasses import dataclass

from mor.catalog.boxes import boxes_in_force
from mor.catalog.categories import CategoryChoice, choices_in_force
from mor.catalog.classifying import ProductClassification, product_codes_in_force
from mor.catalog.defaults import Maker, catalog_defaults, makers_of
from mor.catalog.needs import (
    Carrier,
    SellerFacts,
    skus_given_twice,
    skus_without_one_code,
    variants_alike,
)
from mor.catalog.quantities import supplies_of
from mor.catalog.records import Product
from mor.catalog.shop_prices import shop_prices_of
from mor.catalog.store import products_of
from mor.catalog.suggestions import Suggestion, suggestions_in_force
from mor.db.connect import Connection
from mor.ids import (
    GoodsCategory,
    HsCode,
    MakerId,
    MerchantSku,
    ProductId,
    ShopConnectionId,
    VariantId,
)
from mor.markets.records import Category, MarketSet
from mor.merchants.classifications import SkuClassification, classifications_in_force
from mor.merchants.records import Merchant
from mor.merchants.ship_from import ship_from_in_force
from mor.shops.comparing import ComparedShop, compared_shops
from mor.shops.records import ConnectionState


@dataclass(frozen=True, kw_only=True)
class SellerCatalog:
    """A merchant's products and what we know of them."""

    seller: Merchant
    facts: SellerFacts
    products: list[Product]
    given_twice: dict[MerchantSku, tuple[Carrier, ...]]
    without_one_code: dict[MerchantSku, tuple[Carrier, ...]]
    shops: list[ComparedShop]
    makers: dict[MakerId, Maker]
    codes: dict[ProductId, ProductClassification]
    sku_codes: dict[MerchantSku, SkuClassification]
    suggestions: dict[ProductId, list[Suggestion]]
    choices: dict[ProductId, CategoryChoice]


def chosen_category(catalog: SellerCatalog, product: Product) -> GoodsCategory | None:
    choice = catalog.choices.get(product.id)
    return None if choice is None else choice.category


async def read_seller_catalog(
    conn: Connection, seller: Merchant, categories: tuple[Category, ...]
) -> SellerCatalog:
    products = await products_of(conn, seller.id)
    variant_ids: list[VariantId] = []
    for product in products:
        for variant in product.variants:
            variant_ids.append(variant.id)
    sku_codes = await classifications_in_force(conn, seller.id)
    codes: dict[MerchantSku, HsCode] = {}
    for sku, classification in sku_codes.items():
        codes[sku] = classification.hs_code
    ship_from = await ship_from_in_force(conn, seller.id)
    given_twice = skus_given_twice(products)
    shops = await compared_shops(conn, seller.id)
    left: set[ShopConnectionId] = set()
    for shop in shops:
        if shop.state == ConnectionState.UNINSTALLED:
            left.add(shop.connection_id)
    decisions = await product_codes_in_force(conn, seller.id)
    product_codes: dict[ProductId, HsCode] = {}
    for product_id, decision in decisions.items():
        product_codes[product_id] = decision.hs_code
    return SellerCatalog(
        seller=seller,
        facts=SellerFacts(
            kyb_state=seller.kyb_state,
            ship_from=None if ship_from is None else ship_from.country,
            boxes=await boxes_in_force(conn, seller.id),
            defaults=await catalog_defaults(conn, seller.id),
            codes=codes,
            categories=categories,
            # After the products and the shops, so that it has each one of theirs.
            shops=await shop_prices_of(conn, seller.id),
            left=left,
            supplies=await supplies_of(conn, variant_ids),
            shared=given_twice.keys(),
            alike=variants_alike(products),
        ),
        products=products,
        given_twice=given_twice,
        without_one_code=skus_without_one_code(products, product_codes),
        shops=shops,
        makers=await makers_of(conn, seller.id),
        codes=decisions,
        sku_codes=sku_codes,
        suggestions=await suggestions_in_force(conn, seller.id),
        choices=await choices_in_force(conn, seller.id),
    )


def categories_of(market: MarketSet | None) -> tuple[Category, ...]:
    """None before market data is loaded."""
    return () if market is None else market.categories


def product_of_id(catalog: SellerCatalog, product_id: ProductId) -> Product | None:
    """None if its shop removed it since the caller asked whose it is."""
    for product in catalog.products:
        if product.id == product_id:
            return product
    return None
