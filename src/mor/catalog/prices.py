"""What a product and a cart cost a buyer in a country, by the same functions as the
quote (docs/design-storefront.md §6). Pure: `mor.quote.estimates` reads what the quote
needs and asks for what is missing. What a cart shows is an estimate; only the quote at
checkout binds."""

from dataclasses import dataclass
from datetime import datetime

from mor.catalog.boxes import box_for, packed
from mor.catalog.needs import (
    Need,
    SellerFacts,
    category_of,
    customs_facts,
    merchant_price,
    needs_of,
)
from mor.catalog.records import Product, Variant
from mor.config import Environment
from mor.ids import CountryCode, GoodsCategory, VariantId
from mor.markets.records import MarketSet
from mor.money.amount import Money
from mor.quote.build import PricedGoods, QuoteLine, QuoteRequest, price_goods
from mor.quote.refusals import Refusal, placeholder_refusal, refusal_of


# What a price cannot be worked out without. The other needs (approval, a maker, stock)
# stop a sale only, so a merchant sees its prices before it can sell.
PRICE_NEEDS = frozenset(
    {
        Need.SHIP_FROM,
        Need.CATEGORY,
        Need.OFFERED_CATEGORY,
        Need.WEIGHT,
        Need.BOX,
        Need.ORIGIN,
        Need.SKU,
        Need.UNIQUE_SKU,
        Need.CLASSIFICATION,
        Need.PRICE_READING,
    }
)


@dataclass(frozen=True, kw_only=True)
class CartLine:
    product: Product
    variant: Variant
    chosen: GoodsCategory | None  # what a person chose for the product
    quantity: int


@dataclass(frozen=True)
class LineLacks:
    variant_id: VariantId
    needs: tuple[Need, ...]


@dataclass(frozen=True)
class LinesLack:
    """Lines without a price, each with what it needs first."""

    lines: tuple[LineLacks, ...]


@dataclass(frozen=True)
class NoBoxFits:
    """Each line fits a box by itself, and all together none: order fewer items."""

    goods_g: int


def cart_request(
    seller: SellerFacts,
    lines: tuple[CartLine, ...],
    destination: CountryCode,
    now: datetime,
) -> QuoteRequest | LinesLack | NoBoxFits:
    """The cart as the quote takes it, in the box it goes in."""
    assert lines, "a cart that is priced has lines"
    lacking: list[LineLacks] = []
    quote_lines: list[QuoteLine] = []
    goods_g = 0
    for line in lines:
        details = line.variant.details
        needs: list[Need] = []
        for need in needs_of(seller, line.product, line.variant, line.chosen):
            if need in PRICE_NEEDS:
                needs.append(need)
        if needs:
            lacking.append(LineLacks(line.variant.id, tuple(needs)))
            continue
        facts = customs_facts(seller.defaults, line.product.details, details)
        category = category_of(seller, details, line.chosen)
        price = merchant_price(seller, line.product, details)
        # `needs_of` names each of these that is missing.
        assert facts.weight_g is not None
        assert facts.origin_country is not None
        assert category is not None
        assert price is not None
        assert details.merchant_sku is not None
        goods_g += facts.weight_g * line.quantity
        quote_lines.append(
            QuoteLine(
                category=category,
                hs_code=seller.codes[details.merchant_sku],
                origin=facts.origin_country,
                quantity=line.quantity,
                unit_price=price,
            )
        )
    if lacking:
        return LinesLack(tuple(lacking))
    assert seller.ship_from is not None, "`needs_of` names it when missing"
    box = box_for(seller.boxes, goods_g)
    if box is None:
        return NoBoxFits(goods_g)
    return QuoteRequest(
        origin=seller.ship_from,
        destination=destination,
        lines=tuple(quote_lines),
        parcel=packed(box, goods_g),
        on=now.date(),
        now=now,
    )


def goods_price(
    market: MarketSet, request: QuoteRequest, environment: Environment
) -> Money | Refusal:
    """The goods with our fees inside, in the country's currency: what a product's page
    shows. No vendor is needed for it, so it never costs an ask."""
    goods = price_goods(market, request)
    if not isinstance(goods, PricedGoods):
        return refusal_of(goods, request.destination)
    refused = placeholder_refusal(goods.placeholders, environment)
    return goods.value if refused is None else refused
