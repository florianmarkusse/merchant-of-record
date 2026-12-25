"""Exact conversion between currencies with a load's FX rates
(docs/design-quote.md §2-3). Pure. Nothing is rounded here: the result is a
Fraction of the target's minor unit, for comparing with a limit or for a
caller that names its rounding mode.

A rate is used only if its research status is usable (Q1). A pair is found
through the shortest chain of rates (the ECB publishes per EUR, the State
Bank of Vietnam per USD)."""

from dataclasses import dataclass
from fractions import Fraction

from mor.markets.records import USABLE_STATUSES, FxRate, MarketSet
from mor.money.amount import Money
from mor.money.currency import Currency, exponent


@dataclass(frozen=True)
class FxMissing:
    """No confirmed rate links the two currencies."""

    base: Currency
    quote: Currency


def rate(market: MarketSet, base: Currency, quote: Currency) -> Fraction | FxMissing:
    """`chained_rate` over a whole load."""
    return chained_rate(market.fx_rates, base, quote)


def chained_rate(
    fx_rates: tuple[FxRate, ...], base: Currency, quote: Currency
) -> Fraction | FxMissing:
    """Units of `quote` per unit of `base`, in major units: the shortest
    chain of confirmed rates, each used directly or inverted (VND to SGD
    runs VND-USD-EUR-SGD). Exact, so every chain gives the same value only
    if the published rates agree; the shortest is taken, ties by currency
    order, so the answer is the same every time."""
    if base == quote:
        return Fraction(1)
    edges = _edges(fx_rates)
    reached: dict[Currency, Fraction] = {base: Fraction(1)}
    frontier: list[Currency] = [base]
    while frontier:
        following: list[Currency] = []
        for currency in frontier:
            for edge in edges.get(currency, []):
                neighbour = edge.to
                if neighbour in reached:
                    continue
                reached[neighbour] = reached[currency] * edge.factor
                if neighbour == quote:
                    return reached[neighbour]
                following.append(neighbour)
        frontier = following
    return FxMissing(base, quote)


@dataclass(frozen=True)
class _Edge:
    to: Currency
    factor: Fraction  # units of `to` per unit of the edge's start


def _edges(fx_rates: tuple[FxRate, ...]) -> dict[Currency, list[_Edge]]:
    """Each confirmed rate as two edges, sorted by currency for a stable
    search order."""
    edges: dict[Currency, list[_Edge]] = {}
    for fx in fx_rates:
        if fx.status not in USABLE_STATUSES:
            continue
        edges.setdefault(fx.base, []).append(_Edge(fx.quote, fx.rate))
        edges.setdefault(fx.quote, []).append(_Edge(fx.base, 1 / fx.rate))
    for neighbours in edges.values():
        neighbours.sort(key=lambda edge: edge.to.value)
    return edges


def convert_minor(
    market: MarketSet, money: Money, to: Currency
) -> Fraction | FxMissing:
    """`money` in `to`'s minor units, exact."""
    per_unit = rate(market, money.currency, to)
    if isinstance(per_unit, FxMissing):
        return per_unit
    major = Fraction(money.amount_minor, 10 ** exponent(money.currency))
    return major * per_unit * 10 ** exponent(to)
