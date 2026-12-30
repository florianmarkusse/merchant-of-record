"""The countries we sell into."""

from collections.abc import Collection
from datetime import date

from mor.checkout.addresses import ADDRESS_RULES
from mor.checkout.records import OFFERED_CATEGORIES
from mor.ids import CountryCode, GoodsCategory
from mor.markets.records import Country, MarketSet
from mor.markets.rules import Open, country_rules


def sold_into(market: MarketSet, on: date) -> tuple[CountryCode, ...]:
    """Where a buyer may live: a country with an address rule, open for something we
    offer."""
    found: list[CountryCode] = []
    for rule in ADDRESS_RULES:
        for category in sorted(OFFERED_CATEGORIES):
            if isinstance(country_rules(market, rule.country, category, on), Open):
                found.append(rule.country)
                break
    return tuple(sorted(found))


def open_for(
    market: MarketSet, categories: Collection[GoodsCategory], on: date
) -> frozenset[CountryCode]:
    """Where goods of all these categories may go together, with an address rule."""
    found: set[CountryCode] = set()
    for rule in ADDRESS_RULES:
        open_for_all = True
        for category in sorted(categories):
            if not isinstance(country_rules(market, rule.country, category, on), Open):
                open_for_all = False
        if open_for_all:
            found.add(rule.country)
    return frozenset(found)


def countries_named(
    market: MarketSet, codes: Collection[CountryCode]
) -> tuple[Country, ...]:
    """The market's countries among `codes`, by name."""
    named: list[Country] = []
    for country in market.countries:
        if country.iso2 in codes:
            named.append(country)
    named.sort(key=lambda country: country.name)
    return tuple(named)
