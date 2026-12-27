"""What an approved payout does about its rail account's money (docs/design-payouts.md
§7): it has enough, buys what is missing, or waits. Pure: `mor.payouts.funding` reads,
asks this, and writes the answer.
"""

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from fractions import Fraction

from mor.money.amount import Money
from mor.money.convert import converted_minor
from mor.money.currency import Currency, exponent
from mor.money.rounding import RoundingMode
from mor.payouts.records import FundingWait


REFERENCE_ROUNDING = RoundingMode.HALF_EVEN


@dataclass(frozen=True)
class Enough:
    """The account holds the whole payout."""


@dataclass(frozen=True)
class Waits:
    wait: FundingWait


@dataclass(frozen=True, kw_only=True)
class Buys:
    """One conversion. `asked` is the side that is exact: what is missing, or all we
    hold of the currency sold."""

    sell: Currency
    buy: Currency
    asked: Money
    reference: Fraction  # units bought per unit sold


type Funding = Enough | Waits | Buys


@dataclass(frozen=True)
class RefusedAsk:
    """What the rail would not do for this payout, in this round."""

    sell: Currency
    asked: Currency


@dataclass(frozen=True)
class _Holding:
    money: Money
    rate: Fraction
    worth: Fraction  # in minor units of the currency paid in


def fund(
    amount: Money,
    free: Mapping[Currency, int],
    unsure: Collection[Currency],
    rates: Mapping[Currency, Fraction],
    refused: Collection[RefusedAsk],
) -> Funding:
    """`free`: what the account holds and no other payout counts on. `unsure`: the
    currencies of another payout's conversion that nobody knows was made; while there
    are any, none can be made. `rates`: units of the payout's currency per unit of
    each."""
    to = amount.currency
    if to in unsure:
        return Waits(FundingWait.TURN)
    missing = amount.amount_minor - free.get(to, 0)
    if missing <= 0:
        return Enough()
    if unsure:
        return Waits(FundingWait.TURN)

    holdings: list[_Holding] = []
    total = Fraction(0)
    unpriced = False
    for currency in Currency:
        held = free.get(currency, 0)
        if currency == to or held <= 0:
            continue
        if RefusedAsk(currency, currency) in refused:
            continue  # not even all of it could be sold
        rate = rates.get(currency)
        if rate is None:
            unpriced = True
            continue
        one = rate * Fraction(10 ** exponent(to), 10 ** exponent(currency))
        worth = held * one
        if worth < 1:
            continue  # it buys nothing
        holdings.append(_Holding(Money(held, currency), rate, worth))
        total += worth
    if total < missing:
        # Nothing is sold for a payout that cannot be sent.
        return Waits(FundingWait.RATE if unpriced else FundingWait.MONEY)

    largest = holdings[0]
    for holding in holdings:
        if holding.worth > largest.worth:
            largest = holding
    sell = largest.money.currency
    exact = RefusedAsk(sell, to)
    if largest.worth >= missing and exact not in refused:
        asked = Money(missing, to)
    else:
        asked = largest.money
    return Buys(sell=sell, buy=to, asked=asked, reference=largest.rate)


def worth_at_reference(bought: Money, sell: Currency, reference: Fraction) -> Money:
    """What was bought, in the currency sold. What was sold beyond it is the
    conversion's cost."""
    return Money(converted_minor(bought, sell, 1 / reference, REFERENCE_ROUNDING), sell)
