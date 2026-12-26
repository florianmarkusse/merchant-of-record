"""What one product costs abroad, on its staff page: the goods with our fees inside, and
the estimate of the whole for one of it, per country we sell into
(docs/design-storefront.md §6). The page only reads; a button asks the vendors and
carriers for what is missing, against the storefront's daily limit."""

from dataclasses import dataclass
from datetime import datetime

from html_builder import (
    Child,
    Html,
    button,
    div,
    form,
    h2,
    input_,
    p,
    section,
    table,
    tbody,
    td,
    th,
    thead,
    tr,
)

from mor.catalog.needs import SellerFacts
from mor.catalog.prices import (
    CartLine,
    LinesLack,
    NoBoxFits,
    cart_request,
    goods_price,
)
from mor.catalog.records import Product, Variant
from mor.config import Environment
from mor.db.connect import Connection
from mor.ids import CountryCode, GoodsCategory
from mor.markets.records import MarketSet
from mor.money.amount import Money
from mor.quote.build import InputsMissing, Quote, QuoteRequest
from mor.quote.estimates import estimate
from mor.quote.inputs import new_asks
from mor.quote.refusals import Refusal
from mor.web.api_returns import sold_into
from mor.web.staff_layout import money_text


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


def _ask_form(address: str, variant: Variant, country: CountryCode) -> Html:
    return form(
        {"method": "post", "action": f"{address}/ask"},
        input_({"type": "hidden", "name": "variant", "value": str(variant.id)}),
        input_({"type": "hidden", "name": "country", "value": str(country)}),
        button({"type": "submit"}, f"Ask for {country}"),
    )


@dataclass(frozen=True)
class _Shown:
    estimate: str
    by: Child  # how it is sent, or why there is no estimate


def _whole(address: str, variant: Variant, price: CountryPrice) -> _Shown:
    match price.whole:
        case Quote(options=options):
            cheapest = options[0]
            return _Shown(money_text(cheapest.total), cheapest.service_name)
        case Refusal(message=message):
            return _Shown("", message)
        case InputsMissing():
            if new_asks(price.whole) == 0:
                return _Shown("", "prices are being fetched")
            return _Shown("", _ask_form(address, variant, price.country))


def render_abroad(address: str, found: Abroad | None) -> Html:
    if found is None:
        return section(
            {},
            h2({}, "What it costs abroad"),
            p(
                {"class": "muted"},
                "No price yet: it needs our HS code, a weight, an origin and a box"
                " first, or we sell into no country.",
            ),
        )
    rows: list[Child] = []
    for price in found.prices:
        goods = ""
        if isinstance(price.goods, Money):
            goods = money_text(price.goods)
        whole = _whole(address, found.variant, price)
        rows.append(
            tr(
                {},
                td({}, price.country),
                td({"class": "num"}, goods),
                td({"class": "num"}, whole.estimate),
                td({}, whole.by),
            )
        )
    which = " / ".join(found.variant.details.option_values)
    return section(
        {},
        h2({}, "What it costs abroad"),
        p(
            {"class": "muted"},
            f"One {which}: " if which else "One: ",
            "the goods with our fees inside, and the estimate with the cheapest"
            " shipping, duties and taxes.",
        ),
        div(
            {"class": "scroll"},
            table(
                {"class": "grid"},
                thead(
                    {},
                    tr(
                        {},
                        th({}, "Country"),
                        th({}, "Goods"),
                        th({}, "Estimate"),
                        th({}, "By"),
                    ),
                ),
                tbody({}, rows),
            ),
        ),
    )
