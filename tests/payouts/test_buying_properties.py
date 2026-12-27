"""What an approved payout does about its account's money (`mor.payouts.buying`), and
that every conversion's entry balances whatever the rail made of it. Pure."""

import random
import uuid
from datetime import UTC, datetime
from fractions import Fraction

from hypothesis import given, strategies

from mor.audit import Actor, ActorKind
from mor.ids import ActorId, MerchantPayoutRunId, PayoutConversionId, RailAccountId
from mor.ledger.account import FundsInTransit, FxPosition, FxVariance
from mor.money.amount import Money
from mor.money.currency import Currency, exponent
from mor.payouts.buying import (
    Buys,
    Enough,
    RefusedAsk,
    Waits,
    fund,
    worth_at_reference,
)
from mor.payouts.entries import conversion_entry, fee_cleared_entry
from mor.payouts.records import FundingWait


CURRENCIES = strategies.sampled_from(Currency)
RATES = strategies.fractions(
    min_value=Fraction(1, 30000), max_value=30000, max_denominator=30000
)
MINOR = strategies.integers(min_value=1, max_value=10**10)
FREE = strategies.dictionaries(
    CURRENCIES, strategies.integers(min_value=-(10**6), max_value=10**10), max_size=5
)
RATE_TABLE = strategies.dictionaries(CURRENCIES, RATES, max_size=8)
REFUSED = strategies.frozensets(
    strategies.builds(RefusedAsk, CURRENCIES, CURRENCIES), max_size=4
)
NOW = datetime(2026, 12, 1, tzinfo=UTC)
ACTOR = Actor(ActorKind.SYSTEM, ActorId("test"))
ID = uuid.UUID(int=1)
RUN = MerchantPayoutRunId(ID)


def _worth(
    amount_minor: int, currency: Currency, to: Currency, rate: Fraction
) -> Fraction:
    return amount_minor * rate * Fraction(10 ** exponent(to), 10 ** exponent(currency))


@given(
    amount=strategies.builds(Money, MINOR, CURRENCIES),
    free=FREE,
    rates=RATE_TABLE,
    refused=REFUSED,
)
def test_it_sells_only_what_is_free_and_only_when_all_of_it_is_enough(
    amount: Money,
    free: dict[Currency, int],
    rates: dict[Currency, Fraction],
    refused: frozenset[RefusedAsk],
) -> None:
    to = amount.currency
    missing = amount.amount_minor - free.get(to, 0)
    decided = fund(amount, free, (), rates, refused)
    worth = Fraction(0)
    for currency, held in free.items():
        if currency != to and held > 0 and currency in rates:
            worth += _worth(held, currency, to, rates[currency])
    match decided:
        case Enough():
            assert missing <= 0
        case Waits(wait=wait):
            assert missing > 0
            assert wait != FundingWait.TURN
            if not refused and wait == FundingWait.MONEY:
                # Holdings worth less than one unit of it are passed over.
                assert worth < missing + len(free)
        case Buys(sell=sell, buy=buy, asked=asked, reference=reference):
            assert missing > 0
            assert buy == to
            assert sell != to
            assert reference == rates[sell]
            assert worth >= missing
            assert RefusedAsk(sell, asked.currency) not in refused
            if asked.currency == to:
                assert asked.amount_minor == missing
                assert _worth(free[sell], sell, to, reference) >= missing
            else:
                assert asked == Money(free[sell], sell)


@given(
    amount=strategies.builds(Money, MINOR, CURRENCIES),
    free=FREE,
    rates=RATE_TABLE,
    unsure=strategies.frozensets(CURRENCIES, min_size=2, max_size=2),
)
def test_beside_an_unsure_conversion_nothing_is_bought_nor_its_money_spent(
    amount: Money,
    free: dict[Currency, int],
    rates: dict[Currency, Fraction],
    unsure: frozenset[Currency],
) -> None:
    decided = fund(amount, free, unsure, rates, ())
    if isinstance(decided, Enough):
        assert amount.currency not in unsure
        assert free[amount.currency] >= amount.amount_minor
    else:
        assert decided == Waits(FundingWait.TURN)


@given(
    pair=strategies.lists(CURRENCIES, min_size=2, max_size=2, unique=True),
    sold=MINOR,
    bought=MINOR,
    reference=RATES,
)
def test_the_cost_is_what_was_sold_beyond_the_reference(
    pair: list[Currency], sold: int, bought: int, reference: Fraction
) -> None:
    sell, buy = pair
    got = Money(bought, buy)
    worth = worth_at_reference(got, sell, reference)
    entry = conversion_entry(
        RUN,
        PayoutConversionId(ID),
        RailAccountId(ID),
        Money(sold, sell),
        got,
        worth,
        NOW,
        ACTOR,
        NOW,
        random.Random(0),
    )
    variance = 0
    for line in entry.lines:
        match line.account:
            case FxVariance():
                assert line.amount.currency == sell
                variance += line.amount.amount_minor
            case FundsInTransit() | FxPosition():
                pass
            case _:
                raise AssertionError(line)
    assert variance == sold - worth.amount_minor


@given(
    fees=strategies.dictionaries(
        CURRENCIES,
        strategies.integers(min_value=-(10**9), max_value=10**9).filter(bool),
        min_size=1,
    )
)
def test_cleared_fees_are_ours_in_full(fees: dict[Currency, int]) -> None:
    amounts = [Money(minor, currency) for currency, minor in fees.items()]
    entry = fee_cleared_entry(RUN, amounts, ACTOR, NOW, random.Random(0))
    for line in entry.lines:
        if line.account == FxVariance():
            assert line.amount.amount_minor == -fees[line.amount.currency]
