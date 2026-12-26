"""An amount in another currency at an exact rate, rounded by a named mode."""

from fractions import Fraction

from mor.money.amount import Money
from mor.money.currency import Currency, exponent
from mor.money.rounding import RoundingMode, round_fraction


def converted_minor(
    amount: Money, to: Currency, rate: Fraction, mode: RoundingMode
) -> int:
    """In `to`'s minor units. `rate`: units of `to` per unit of the amount's
    currency."""
    major = Fraction(amount.amount_minor, 10 ** exponent(amount.currency))
    return round_fraction(major * rate * 10 ** exponent(to), mode)
