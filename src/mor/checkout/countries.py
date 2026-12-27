"""The countries we sell into."""

from datetime import date

from mor.checkout.addresses import ADDRESS_RULES
from mor.checkout.records import OFFERED_CATEGORIES
from mor.ids import CountryCode
from mor.markets.records import MarketSet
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
