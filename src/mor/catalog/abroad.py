"""What one product costs abroad, per country we sell into: the goods with our fees
inside, and the estimate of the whole for one of it (docs/design-storefront.md §6). For
the staff page and the merchant's own. It only reads; `mor.quote.estimates` asks for
what is missing."""

from dataclasses import dataclass
from datetime import datetime

from mor.catalog.needs import SellerFacts
from mor.catalog.prices import (
    CartLine,
    LinesLack,
    NoBoxFits,
    cart_request,
    goods_price,
)
from mor.catalog.records import Product, Variant
from mor.checkout.countries import sold_into
from mor.config import Environment
from mor.db.connect import Connection
from mor.ids import CountryCode, GoodsCategory
from mor.markets.records import MarketSet
from mor.money.amount import Money
from mor.quote.build import InputsMissing, Quote, QuoteRequest
from mor.quote.estimates import estimate
from mor.quote.refusals import Refusal


def request_for_one(
    seller: SellerFacts,
    product: Product,
    variant: Variant,
    chosen: GoodsCategory | None,
    country: CountryCode,
    now: datetime,
) -> QuoteRequest | None:
    """One of the variant in a cart by itself; None when it lacks what a price needs."""
    line = CartLine(product=product, variant=variant, chosen=chosen, quantity=1)
    request = cart_request(seller, (line,), country, now)
    match request:
        case QuoteRequest():
            return request
        case LinesLack() | NoBoxFits():
            return None


@dataclass(frozen=True)
class CountryPrice:
    country: CountryCode
    goods: Money | Refusal
    whole: Quote | Refusal | InputsMissing


@dataclass(frozen=True)
class Abroad:
    """The first of the product's variants that can be priced."""

    variant: Variant
    prices: tuple[CountryPrice, ...]


async def abroad(
    conn: Connection,
    market: MarketSet,
    seller: SellerFacts,
    product: Product,
    chosen: GoodsCategory | None,
    environment: Environment,
    now: datetime,
) -> Abroad | None:
    """None: no variant can be priced yet."""
    for variant in product.variants:
        prices: list[CountryPrice] = []
        for country in sold_into(market, now.date()):
            request = request_for_one(seller, product, variant, chosen, country, now)
            if request is None:
                break
            prices.append(
                CountryPrice(
                    country,
                    goods_price(market, request, environment),
                    await estimate(conn, market, request, environment),
                )
            )
        if prices:
            return Abroad(variant, tuple(prices))
    return None
