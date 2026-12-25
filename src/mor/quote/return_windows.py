"""How long a buyer in a country may return an order (docs/design-shipments.md
§7). Pure."""

from datetime import date

from mor.ids import CountryCode
from mor.markets.records import MarketSet, ReturnWindow
from mor.quote.levels import LEVELS, at_level, groups_of


def return_window_for(
    market: MarketSet, destination: CountryCode, on: date
) -> ReturnWindow | None:
    """The most specific window started on or before `on`: the country's, else
    a group's it is in, else the default. Within one place the latest start
    wins; of two groups' windows, the longer."""
    groups = groups_of(market, destination)
    for level in LEVELS:
        in_force: dict[str, ReturnWindow] = {}
        for window in market.return_windows:
            if window.effective_from > on:
                continue
            if not at_level(window.scope, level, destination, groups):
                continue
            place = ""
            if window.scope is not None:
                place = window.scope.country or window.scope.group or ""
            held = in_force.get(place)
            if held is None or window.effective_from > held.effective_from:
                in_force[place] = window
        longest: ReturnWindow | None = None
        for window in in_force.values():
            if longest is None or window.days > longest.days:
                longest = window
        if longest is not None:
            return longest
    return None
