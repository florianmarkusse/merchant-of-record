"""Which fee rule applies to a buyer's country on a day (docs/design-quote.md
§4, design-architecture §8). Pure. Per merchant overrides come with
merchants (4d); until then the rows are per country, group or default."""

from datetime import date

from mor.ids import CountryCode
from mor.markets.records import FeeComponent, FeeRule, MarketSet
from mor.quote.levels import LEVELS, at_level, groups_of


def fee_rule_for(
    market: MarketSet, component: FeeComponent, destination: CountryCode, on: date
) -> FeeRule | None:
    """The most specific rule started on or before `on`: the country's,
    else a group's it is in, else the default; within one place the latest
    start wins."""
    groups = groups_of(market, destination)
    for level in LEVELS:
        best: FeeRule | None = None
        for rule in market.fees:
            if rule.component != component or rule.effective_from > on:
                continue
            if not at_level(rule.scope, level, destination, groups):
                continue
            if best is None or rule.effective_from > best.effective_from:
                best = rule
        if best is not None:
            return best
    return None
