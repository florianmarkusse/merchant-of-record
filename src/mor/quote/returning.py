"""What the carriers do with a parcel that comes back (docs/design-refunds.md §8):
one that cannot be delivered, and one its buyer returns. Pure."""

from mor.config import Environment
from mor.ids import CountryCode, ServiceCode
from mor.markets.records import (
    MarketSet,
    ReturnService,
    Scope,
    Standing,
    UndeliverableOutcome,
)
from mor.quote.levels import LEVELS, at_level, groups_of


def undeliverable_outcome(
    market: MarketSet, service: ServiceCode, destination: CountryCode
) -> UndeliverableOutcome:
    """The most specific row for the service decides. No row, or two of one level that
    disagree, is `unknown`: nobody is promised a parcel back on a guess."""
    groups = groups_of(market, destination)
    for level in LEVELS:
        said: set[UndeliverableOutcome] = set()
        for rule in market.undeliverable:
            if rule.service == service and at_level(
                rule.scope, level, destination, groups
            ):
                said.add(rule.outcome)
        if len(said) == 1:
            return said.pop()
        if said:
            return UndeliverableOutcome.UNKNOWN
    return UndeliverableOutcome.UNKNOWN


def _covers(market: MarketSet, scope: Scope, country: CountryCode) -> bool:
    return scope.country == country or scope.group in groups_of(market, country)


def counts_placeholders(environment: Environment) -> bool:
    """Whether a return service no carrier has agreed to yet may be offered."""
    return environment != Environment.PROD


def return_services(
    market: MarketSet,
    leaves_from: CountryCode,
    goes_to: CountryCode,
    placeholders_count: bool,
) -> list[ReturnService]:
    """Those that carry a return between the two countries, in the file's order. A
    placeholder is a service no carrier has agreed to yet: prod does not count it."""
    found: list[ReturnService] = []
    for service in market.return_services:
        if service.standing == Standing.PLACEHOLDER and not placeholders_count:
            continue
        if _covers(market, service.leaves_from, leaves_from) and _covers(
            market, service.goes_to, goes_to
        ):
            found.append(service)
    return found
