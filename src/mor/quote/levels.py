"""Where a rule of the market data is set, the most specific place first.
Pure. Fees and return windows are chosen this way."""

from typing import Literal

from mor.ids import CountryCode, GroupCode
from mor.markets.records import MarketSet, Scope


type Level = Literal["country", "group", "default"]
LEVELS: tuple[Level, ...] = ("country", "group", "default")


def groups_of(market: MarketSet, country: CountryCode) -> set[GroupCode]:
    groups: set[GroupCode] = set()
    for group in market.groups:
        if country in group.members:
            groups.add(group.code)
    return groups


def at_level(
    scope: Scope | None, level: Level, destination: CountryCode, groups: set[GroupCode]
) -> bool:
    """Whether a rule set for `scope` (None: the default) covers the
    destination at this level."""
    match level:
        case "country":
            return scope is not None and scope.country == destination
        case "group":
            return scope is not None and scope.group in groups
        case "default":
            return scope is None
