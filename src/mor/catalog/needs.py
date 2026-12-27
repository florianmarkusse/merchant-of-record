"""What a variant still needs before we can sell and ship it
(docs/design-storefront.md §4). Pure: the caller read everything it takes."""

from collections.abc import Mapping, Set
from dataclasses import dataclass
from enum import StrEnum

from mor.catalog.boxes import Box, box_for
from mor.catalog.records import (
    CatalogDefaults,
    Product,
    ProductDetails,
    ProductState,
    Variant,
    VariantDetails,
)
from mor.checkout.records import OFFERED_CATEGORIES
from mor.ids import CountryCode, GoodsCategory, HsCode, MakerId, MerchantSku
from mor.markets.records import Category
from mor.merchants.records import KybState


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
    CLASSIFICATION = "classification"
    MAKER = "maker"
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
    shared: Set[MerchantSku]  # on more than one variant (`skus_given_twice`)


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
    """Each SKU that more than one of the merchant's variants carries, in order, with
    all of them, its inactive products' included: which one a code or an order means is
    not known. Only the merchant can mend it, in its shop."""
    carriers: dict[MerchantSku, list[Carrier]] = {}
    for product in products:
        for variant in product.variants:
            sku = variant.details.merchant_sku
            if sku is not None:
                carriers.setdefault(sku, []).append(Carrier(product, variant))
    twice: dict[MerchantSku, tuple[Carrier, ...]] = {}
    for sku in sorted(carriers):
        if len(carriers[sku]) > 1:
            twice[sku] = tuple(carriers[sku])
    return twice


def needs_of(
    seller: SellerFacts,
    product: ProductDetails,
    variant: VariantDetails,
    chosen: GoodsCategory | None,
) -> tuple[Need, ...]:
    """Everything it lacks, in the order of `Need`; nothing when it is sellable.
    `chosen`: the category a person chose for the product. Without our code the
    category is not asked for, as the code most often gives it."""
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
    facts = customs_facts(seller.defaults, product, variant)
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
    if not has_code:
        needs.append(Need.CLASSIFICATION)
    if facts.maker_id is None:
        needs.append(Need.MAKER)
    match product.state:
        case ProductState.ACTIVE:
            pass
        case ProductState.INACTIVE | ProductState.REMOVED:
            needs.append(Need.ACTIVE)
    if variant.stock is not None and variant.stock <= 0:
        needs.append(Need.STOCK)
    return tuple(needs)
