"""What one product costs abroad (`mor.catalog.abroad`), on its staff page and on
its merchant's own (docs/design-storefront.md §6, §9). The page only reads; a button
asks the vendors and carriers for what is missing, against the storefront's daily
limit."""

from collections.abc import Mapping
from dataclasses import dataclass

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

from mor.catalog.abroad import Abroad, CountryPrice
from mor.catalog.records import Variant
from mor.ids import CountryCode
from mor.markets.records import MarketSet
from mor.money.amount import Money
from mor.quote.build import InputsMissing, Quote
from mor.quote.inputs import new_asks
from mor.quote.refusals import Refusal
from mor.web.staff_layout import money_text


def country_names(market: MarketSet | None) -> dict[CountryCode, str]:
    """Empty before market data is loaded."""
    names: dict[CountryCode, str] = {}
    if market is not None:
        for country in market.countries:
            names[country.iso2] = country.name
    return names


def _ask_form(address: str, variant: Variant, country: CountryCode, name: str) -> Html:
    return form(
        {"method": "post", "action": f"{address}/ask"},
        input_({"type": "hidden", "name": "variant", "value": str(variant.id)}),
        input_({"type": "hidden", "name": "country", "value": str(country)}),
        button({"type": "submit"}, f"Ask for {name}"),
    )


@dataclass(frozen=True)
class _Shown:
    estimate: str
    by: Child  # how it is sent, or why there is no estimate


def _whole(address: str, variant: Variant, price: CountryPrice, name: str) -> _Shown:
    match price.whole:
        case Quote(options=options):
            cheapest = options[0]
            return _Shown(money_text(cheapest.total), cheapest.service_name)
        case Refusal(message=message):
            return _Shown("", message)
        case InputsMissing():
            if new_asks(price.whole) == 0:
                return _Shown("", "prices are being fetched")
            return _Shown("", _ask_form(address, variant, price.country, name))


def render_abroad(
    address: str, found: Abroad | None, names: Mapping[CountryCode, str]
) -> Html:
    """`address`: the product's page, where `/ask` takes the button's form."""
    if found is None:
        return section(
            {},
            h2({}, "What it costs abroad"),
            p(
                {"class": "muted"},
                "No price yet: it needs our HS code, a weight, an origin, a box and how"
                " to read its price first, or we sell into no country.",
            ),
        )
    rows: list[Child] = []
    for price in found.prices:
        goods = ""
        if isinstance(price.goods, Money):
            goods = money_text(price.goods)
        name = names.get(price.country, str(price.country))
        whole = _whole(address, found.variant, price, name)
        rows.append(
            tr(
                {},
                td({}, name),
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
