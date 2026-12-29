from fractions import Fraction

import pytest
from hypothesis import example, given, strategies

from mor.money.amount import Money
from mor.money.currency import Currency
from mor.money.rounding import RoundingMode, allocate, round_fraction


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        # value:                      2.5  -2.5  2.4  -2.4  2.6  -2.6  3.5
        (RoundingMode.HALF_EVEN, [2, -2, 2, -2, 3, -3, 4]),
        (RoundingMode.HALF_AWAY_FROM_ZERO, [3, -3, 2, -2, 3, -3, 4]),
        (RoundingMode.TOWARD_ZERO, [2, -2, 2, -2, 2, -2, 3]),
        (RoundingMode.AWAY_FROM_ZERO, [3, -3, 3, -3, 3, -3, 4]),
        (RoundingMode.FLOOR, [2, -3, 2, -3, 2, -3, 3]),
        (RoundingMode.CEILING, [3, -2, 3, -2, 3, -2, 4]),
    ],
)
def test_round_fraction_per_mode_including_negatives(
    mode: RoundingMode, expected: list[int]
) -> None:
    values = ["5/2", "-5/2", "12/5", "-12/5", "13/5", "-13/5", "7/2"]
    rounded: list[int] = []
    for value in values:
        rounded.append(round_fraction(Fraction(value), mode))
    assert rounded == expected


def test_allocate_vnd_one_million_three_ways() -> None:
    parts = allocate(Money(1_000_000, Currency.VND), [1, 1, 1])
    assert parts == [
        Money(333_334, Currency.VND),
        Money(333_333, Currency.VND),
        Money(333_333, Currency.VND),
    ]


def test_allocate_a_refund_three_ways_keeps_the_sign() -> None:
    parts = allocate(Money(-100, Currency.SGD), [1, 1, 1])
    assert parts == [
        Money(-34, Currency.SGD),
        Money(-33, Currency.SGD),
        Money(-33, Currency.SGD),
    ]


def test_allocate_gives_leftover_to_the_largest_remainder() -> None:
    # 11 by 1:3 is 2.75 and 8.25: the one leftover unit goes to the 0.75.
    assert allocate(Money(11, Currency.THB), [1, 3]) == [
        Money(3, Currency.THB),
        Money(8, Currency.THB),
    ]


def test_allocate_with_a_zero_weight_gives_it_nothing() -> None:
    assert allocate(Money(7, Currency.PHP), [0, 1, 1]) == [
        Money(0, Currency.PHP),
        Money(4, Currency.PHP),
        Money(3, Currency.PHP),
    ]


def test_allocate_refuses_weights_that_cannot_split() -> None:
    for weights in [[], [0, 0], [1, -1]]:
        with pytest.raises(ValueError):
            allocate(Money(100, Currency.SGD), weights)


amounts = strategies.integers(min_value=-(10**15), max_value=10**15)


@given(
    amount_minor=amounts,
    weights=strategies.lists(
        strategies.integers(min_value=0, max_value=10**6), min_size=1
    ).filter(lambda ws: sum(ws) > 0),
)
@example(amount_minor=1, weights=[1, 1])
def test_allocate_parts_sum_to_the_total_and_stay_near_their_share(
    amount_minor: int, weights: list[int]
) -> None:
    parts = allocate(Money(amount_minor, Currency.VND), weights)
    total = 0
    for part, weight in zip(parts, weights, strict=True):
        total += part.amount_minor
        exact_share = Fraction(amount_minor * weight, sum(weights))
        assert abs(part.amount_minor - exact_share) < 1
    assert total == amount_minor
