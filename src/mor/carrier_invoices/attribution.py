"""What of a carrier's difference a merchant is charged or given back
(docs/design-carrier-invoices.md §6). Pure.

A bill above what we held is charged whole. A credit goes back only as far as the
merchant was charged for the shipment: it corrects a deduction, and is never a
gain on top of the price the merchant named. The rest of it stays ours.
"""

from dataclasses import dataclass
from fractions import Fraction
from typing import Literal

from mor.money.amount import MAX_MINOR, Money
from mor.money.currency import Currency, exponent
from mor.money.rounding import RoundingMode, round_fraction


PASSING_ROUNDING = RoundingMode.HALF_EVEN


@dataclass(frozen=True)
class PassedOn:
    """Both signed as the difference: positive, and the merchant is charged."""

    of_difference: Money  # what leaves `carrier_variance`, in the bill's currency
    merchant: Money  # the same, in the merchant's; never zero


# `no_amount`: it rounds to nothing in the merchant's currency, or to more than an
# amount can hold.
type NotPassable = Literal["nothing_charged", "no_amount"]


def _converted(amount: Money, to: Currency, rate: Fraction) -> int:
    major = Fraction(amount.amount_minor, 10 ** exponent(amount.currency))
    return round_fraction(major * rate * 10 ** exponent(to), PASSING_ROUNDING)


def passed_on(
    difference: Money, charged_minor: int, to: Currency, rate: Fraction
) -> PassedOn | NotPassable:
    """`charged_minor`: what the merchant bears of the shipment's other
    differences, in `to`. `rate`: units of `to` per unit of the bill's currency."""
    whole = _converted(difference, to, rate)
    if whole == 0 or abs(whole) > MAX_MINOR:
        return "no_amount"
    if whole > 0 or -whole <= charged_minor:
        return PassedOn(difference, Money(whole, to))
    if charged_minor <= 0:
        return "nothing_charged"
    given_back = Money(-charged_minor, to)
    of_difference = _converted(given_back, difference.currency, 1 / rate)
    return PassedOn(Money(of_difference, difference.currency), given_back)
