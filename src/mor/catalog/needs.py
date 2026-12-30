"""What a variant still needs before we can sell and ship it
(docs/design-storefront.md §4). Pure: the caller read everything it takes."""

from collections.abc import Mapping, Set
from dataclasses import dataclass
from enum import StrEnum

from mor.catalog.boxes import Box, box_for
from mor.catalog.quantities import Supply, left_of
from mor.catalog.records import (
    CatalogDefaults,
    Product,
    ProductDetails,
    ProductState,
    Variant,
    VariantDetails,
)
from mor.catalog.shop_prices import ShopPrices, price_without_tax
from mor.checkout.records import OFFERED_CATEGORIES
from mor.ids import (
    CountryCode,
    GoodsCategory,
    HsCode,
    MakerId,
    MerchantSku,
    ProductId,
    ShopConnectionId,
    VariantId,
)
from mor.markets.records import Category
from mor.merchants.records import KybState
from mor.money.amount import Money


class Need(StrEnum):
    MERCHANT_APPROVAL = "merchant_approval"
    SHIP_FROM = "ship_from"
    CATEGORY = "category"
    OFFERED_CATEGORY = "offered_category"
    WEIGHT = "weight"
    BOX = "box"  # that takes at least one of it
    ORIGIN = "origin"
    SKU = "sku"
    UNIQUE_SKU = "unique_sku"
    UNIQUE_CHOICE = "unique_choice"  # another variant of its product is the same one
    CLASSIFICATION = "classification"
    MAKER = "maker"
    PRICE_READING = "price_reading"  # the shop's prices include tax, or may
    INSTALLED = "installed"  # our app, in its shop
    ACTIVE = "active"
    STOCK = "stock"


@dataclass(frozen=True, kw_only=True)
class SellerFacts:
    """What of the merchant bears on each of its variants."""

    kyb_state: KybState
    ship_from: CountryCode | None  # where its parcels leave from
    boxes: tuple[Box, ...]
    defaults: CatalogDefaults
    codes: Mapping[MerchantSku, HsCode]  # ours, in force
    categories: tuple[Category, ...]  # of the market data in force
    shops: Mapping[ShopConnectionId, ShopPrices]  # how each one's prices are read
    left: Set[ShopConnectionId]  # the shops that removed our app
    supplies: Mapping[VariantId, Supply]  # what there is of each for our buyers
    shared: Set[MerchantSku]  # by different goods (`skus_given_twice`)
    alike: Set[VariantId]  # as another of their product (`variants_alike`)


@dataclass(frozen=True)
class CustomsFacts:
    """A variant's own value, else its product's, else the shop's default."""

    weight_g: int | None
    origin_country: CountryCode | None
    maker_id: MakerId | None


def customs_facts(
    defaults: CatalogDefaults, product: ProductDetails, variant: VariantDetails
) -> CustomsFacts:
    weight_g = variant.weight_g
    if weight_g is None:
        weight_g = product.weight_g
    if weight_g is None and product.product_type is not None:
        weight_g = defaults.type_weights.get(product.product_type)
    origin_country = variant.origin_country
    if origin_country is None:
        origin_country = product.origin_country
    if origin_country is None:
        origin_country = defaults.origin_country
    maker_id = product.maker_id
    if maker_id is None:
        maker_id = defaults.maker_id
    return CustomsFacts(weight_g, origin_country, maker_id)


def merchant_price(
    seller: SellerFacts, product: Product, variant: VariantDetails
) -> Money | None:
    """What the merchant is paid for one, without tax: what every price of ours starts
    from. None while it has not said how to read its shop's prices."""
    if product.connection_id is None:
        return variant.price
    return price_without_tax(variant.price, seller.shops[product.connection_id])


def category_of_code(
    categories: tuple[Category, ...], hs_code: HsCode
) -> GoodsCategory | None:
    """The category with the longest prefix of the code, if any has one."""
    longest = 0
    found: GoodsCategory | None = None
    for listed in categories:
        for prefix in listed.hs_prefixes:
            if hs_code.startswith(prefix) and len(prefix) > longest:
                longest = len(prefix)
                found = listed.category
    return found


def category_of(
    seller: SellerFacts, variant: VariantDetails, chosen: GoodsCategory | None
) -> GoodsCategory | None:
    """What a person chose for its product, else what our code for its SKU gives."""
    if chosen is not None:
        return chosen
    if variant.merchant_sku is None or variant.merchant_sku not in seller.codes:
        return None
    return category_of_code(seller.categories, seller.codes[variant.merchant_sku])


@dataclass(frozen=True)
class Carrier:
    product: Product
    variant: Variant


def skus_given_twice(
    products: list[Product],
) -> dict[MerchantSku, tuple[Carrier, ...]]:
    """Each SKU that more than one of the merchant's products carries, not all of them
    from one stock pool, in order, with all their variants that do, its inactive
    products' included: which product a code means is not known. Only the merchant can
    mend it, in its shop. From one pool they are listings of one good. Within one
    product it does no harm: the code is the product's, and an order names the options
    chosen."""
    twice: dict[MerchantSku, tuple[Carrier, ...]] = {}
    for sku, carriers in _on_several_products(products).items():
        if not _is_one_good(carriers):
            twice[sku] = carriers
    return twice


def _on_several_products(
    products: list[Product],
) -> dict[MerchantSku, tuple[Carrier, ...]]:
    carriers: dict[MerchantSku, list[Carrier]] = {}
    for product in products:
        for variant in product.variants:
            sku = variant.details.merchant_sku
            if sku is not None:
                carriers.setdefault(sku, []).append(Carrier(product, variant))
    several: dict[MerchantSku, tuple[Carrier, ...]] = {}
    for sku in sorted(carriers):
        if len({carrier.product.id for carrier in carriers[sku]}) > 1:
            several[sku] = tuple(carriers[sku])
    return several


def _is_one_good(carriers: tuple[Carrier, ...]) -> bool:
    return len({carrier.variant.stock_pool_id for carrier in carriers}) == 1


def skus_without_one_code(
    products: list[Product], codes: Mapping[ProductId, HsCode]
) -> dict[MerchantSku, tuple[Carrier, ...]]:
    """Each SKU of one good in several listings of which some have a code of ours in
    `codes`, by their product, and not all of them the same: it has none until they do
    (`mor.catalog.classifying.follow_the_products`). Staff mend it."""
    waiting: dict[MerchantSku, tuple[Carrier, ...]] = {}
    for sku, carriers in _on_several_products(products).items():
        given = {codes.get(carrier.product.id) for carrier in carriers}
        if _is_one_good(carriers) and len(given) > 1:
            waiting[sku] = carriers
    return waiting


def variants_alike(products: list[Product]) -> frozenset[VariantId]:
    """Those with the same option values as another variant of their product. A buyer
    could not tell them apart, nor we which of them it means, as they may differ in
    price and stock. Only the merchant can mend it, in its shop."""
    alike: set[VariantId] = set()
    for product in products:
        first: dict[tuple[str, ...], VariantId] = {}
        for variant in product.variants:
            values = variant.details.option_values
            if values in first:
                alike.add(first[values])
                alike.add(variant.id)
            else:
                first[values] = variant.id
    return frozenset(alike)


def needs_of(
    seller: SellerFacts,
    product: Product,
    sold: Variant,
    chosen: GoodsCategory | None,
) -> tuple[Need, ...]:
    """Everything it lacks, in the order of `Need`; nothing when it is sellable.
    `chosen`: the category a person chose for the product. Without our code the
    category is not asked for, as the code most often gives it."""
    variant = sold.details
    needs: list[Need] = []
    match seller.kyb_state:
        case KybState.APPROVED:
            pass
        case KybState.PENDING | KybState.SUSPENDED:
            needs.append(Need.MERCHANT_APPROVAL)
    if seller.ship_from is None:
        needs.append(Need.SHIP_FROM)
    has_code = variant.merchant_sku is not None and variant.merchant_sku in seller.codes
    category = category_of(seller, variant, chosen)
    if category is None:
        if has_code:
            needs.append(Need.CATEGORY)
    elif category not in OFFERED_CATEGORIES:
        needs.append(Need.OFFERED_CATEGORY)
    facts = customs_facts(seller.defaults, product.details, variant)
    if facts.weight_g is None:
        needs.append(Need.WEIGHT)
        if not seller.boxes:
            needs.append(Need.BOX)
    elif box_for(seller.boxes, facts.weight_g) is None:
        needs.append(Need.BOX)
    if facts.origin_country is None:
        needs.append(Need.ORIGIN)
    if variant.merchant_sku is None:
        needs.append(Need.SKU)
    elif variant.merchant_sku in seller.shared:
        needs.append(Need.UNIQUE_SKU)
    if sold.id in seller.alike:
        needs.append(Need.UNIQUE_CHOICE)
    if not has_code:
        needs.append(Need.CLASSIFICATION)
    if facts.maker_id is None:
        needs.append(Need.MAKER)
    if merchant_price(seller, product, variant) is None:
        needs.append(Need.PRICE_READING)
    if product.connection_id in seller.left:
        needs.append(Need.INSTALLED)
    match product.details.state:
        case ProductState.ACTIVE:
            pass
        case ProductState.INACTIVE | ProductState.REMOVED:
            needs.append(Need.ACTIVE)
    # Without a supply its shop took it away since the products were read.
    supply = seller.supplies.get(sold.id)
    left = 0 if supply is None else left_of(supply)
    if left is not None and left <= 0:
        needs.append(Need.STOCK)
    return tuple(needs)
