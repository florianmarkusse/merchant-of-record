"""Products and variants as we hold them (docs/design-storefront.md §3)."""

from dataclasses import dataclass
from enum import StrEnum

from mor.ids import (
    CountryCode,
    HsCode,
    LanguageCode,
    MakerId,
    MerchantId,
    MerchantSku,
    ProductId,
    ShopConnectionId,
    StockPoolId,
    VariantId,
)
from mor.money.amount import Money


ENGLISH = LanguageCode("en")


class ProductState(StrEnum):
    """Whether the merchant offers it. Matches the `product_state` enum type."""

    ACTIVE = "active"
    INACTIVE = "inactive"
    REMOVED = "removed"  # the shop has it no more: no variants, and shown nowhere


class SuggestionSource(StrEnum):
    """Who suggests a product's code. Matches the `suggestion_source` enum type."""

    MERCHANT_CODE = "merchant_code"


class PriceReading(StrEnum):
    """How a merchant says to read prices that include tax. Matches the `price_reading`
    enum type."""

    AS_LISTED = "as_listed"
    TAX_TAKEN_OUT = "tax_taken_out"


@dataclass(frozen=True)
class ProductText:
    language: LanguageCode
    title: str
    description: str


@dataclass(frozen=True, kw_only=True)
class ProductDetails:
    """`origin_country`, `weight_g` and `maker_id` are the product's own, for what
    its variants do not say."""

    state: ProductState
    texts: tuple[ProductText, ...]  # one per language, at least one
    product_type: str | None  # in the merchant's own words
    material: str | None
    origin_country: CountryCode | None
    weight_g: int | None
    maker_id: MakerId | None
    option_names: tuple[str, ...]  # `Size`, `Colour`
    image_urls: tuple[str, ...]  # https only: our pages link to them

    def __post_init__(self) -> None:
        if not self.texts:
            raise ValueError("a product without a text has no title to show")
        if not all(url.startswith("https://") for url in self.image_urls):
            raise ValueError(f"not all https addresses: {self.image_urls!r}")


@dataclass(frozen=True, kw_only=True)
class VariantDetails:
    option_values: tuple[str, ...]  # `M`, `Red`: one per name of the product's
    merchant_sku: MerchantSku | None
    price: Money  # as listed: `mor.catalog.needs.merchant_price` is the merchant's
    weight_g: int | None  # one unit's
    origin_country: CountryCode | None
    merchant_hs_code: HsCode | None  # only a hint


@dataclass(frozen=True)
class StockPool:
    """One count of goods, which one variant draws on or several."""

    id: StockPoolId
    quantity: int | None  # below zero once oversold; None where it is not counted


@dataclass(frozen=True)
class Variant:
    id: VariantId
    stock_pool_id: StockPoolId  # one of its product's
    details: VariantDetails


@dataclass(frozen=True)
class HandmadeVariant:
    """One to be made by hand, with a pool of its own."""

    details: VariantDetails
    stock: int | None  # None: not counted


@dataclass(frozen=True, kw_only=True)
class Product:
    id: ProductId
    merchant_id: MerchantId
    connection_id: ShopConnectionId | None  # None: made by hand
    details: ProductDetails
    pools: tuple[StockPool, ...]  # that its variants draw on, each once
    variants: tuple[Variant, ...]  # in the shop's order


@dataclass(frozen=True, kw_only=True)
class CatalogDefaults:
    """What holds for each of a merchant's products that does not say otherwise."""

    origin_country: CountryCode | None
    maker_id: MakerId | None
    type_weights: dict[str, int]  # a product type to one unit's grams


def main_text(details: ProductDetails) -> ProductText:
    """The English text, or without one the first by language."""
    first = details.texts[0]
    for text in details.texts:
        if text.language == ENGLISH:
            return text
        if text.language < first.language:
            first = text
    return first
