"""The merchant's price from one that includes tax (docs/design-storefront.md §4)."""

from fractions import Fraction

from hypothesis import given, settings, strategies

from mor.catalog.shop_prices import ShopPrices, TaxTakenOut, price_without_tax
from mor.money.amount import Money
from mor.money.currency import Currency
from tests.budget import Profile, examples


def test_the_price_is_the_exact_one_rounded_half_up(
    hypothesis_profile: Profile,
) -> None:
    @settings(max_examples=examples(hypothesis_profile, 200))
    @given(
        listed=strategies.integers(0, 2**53),
        points=strategies.integers(1, 9_999),
    )
    def check(listed: int, points: int) -> None:
        rate = Fraction(points, 10_000)
        prices = ShopPrices(
            include_tax=True, setting_number=1, answer=TaxTakenOut(rate)
        )
        price = price_without_tax(Money(listed, Currency.VND), prices)
        assert price is not None
        off = Fraction(listed) / (1 + rate) - price.amount_minor
        assert -Fraction(1, 2) <= off < Fraction(1, 2)

    check()
