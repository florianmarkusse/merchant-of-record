"""What a payout run decides (docs/design-payouts.md §3): whatever the balance, no money
appears or is lost, and no more is paid than there is. Pure."""

import random
import uuid
from datetime import UTC, date, datetime, timedelta
from fractions import Fraction

from hypothesis import given, strategies

from mor.audit import Actor, ActorKind
from mor.ids import ActorId, MerchantId, MerchantPayoutRunId, ReserveHoldId
from mor.ledger.account import (
    Account,
    MerchantPayable,
    MerchantPayoutInTransit,
    Reserve,
)
from mor.ledger.entry import JournalEntry
from mor.markets.records import FxRate, ResearchStatus
from mor.money.amount import Money
from mor.money.currency import Currency, exponent
from mor.payouts.deciding import (
    PAID_ANYWAY_AFTER,
    CarriedOver,
    CurrencyPayable,
    NothingDue,
    Pays,
    RateMissing,
    ReserveUse,
    decide,
    rates_into,
)
from mor.payouts.entries import payout_entry, reserve_entry
from mor.payouts.records import (
    Hold,
    PayoutCurrency,
    PayoutMethod,
    ReserveUseReason,
)


NOW = datetime(2027, 2, 1, 0, 0, tzinfo=UTC)
MERCHANT = MerchantId(uuid.UUID(int=1))
RUN = MerchantPayoutRunId(uuid.UUID(int=2))
SYSTEM = Actor(ActorKind.SYSTEM, ActorId("test"))
IN_VND = PayoutCurrency(
    PayoutMethod.LOCAL_TRANSFER,
    minimum=Money(1_300_000, Currency.VND),
    transfer_fee=Money(10_000, Currency.VND),
)
RATES = {
    Currency.VND: Fraction(1),
    Currency.SGD: Fraction(199751, 10),
    Currency.USD: Fraction(25600),
}

amounts = strategies.integers(-2_000_000, 2_000_000)
balances = strategies.lists(
    strategies.builds(
        CurrencyPayable, strategies.sampled_from(list(RATES)), amounts, amounts
    ),
    unique_by=lambda each: each.currency,
)


@strategies.composite
def held(draw: strategies.DrawFn) -> list[Hold]:
    holds: list[Hold] = []
    for number in range(draw(strategies.integers(0, 4))):
        left = Money(
            draw(strategies.integers(1, 1_000_000)),
            draw(strategies.sampled_from(list(RATES))),
        )
        days = draw(strategies.integers(-3, 120))
        holds.append(
            Hold(
                ReserveHoldId(uuid.UUID(int=100 + number)),
                left,
                NOW + timedelta(days=days),
            )
        )
    return holds


def _worth(amount_minor: int, currency: Currency) -> Fraction:
    """In VND."""
    return Fraction(amount_minor, 10 ** exponent(currency)) * RATES[currency]


def _payable_after(
    balance: list[CurrencyPayable], uses: tuple[ReserveUse, ...]
) -> dict[Currency, int]:
    payable: dict[Currency, int] = {}
    for each in balance:
        payable[each.currency] = each.payable_minor
    for use in uses:
        currency = use.amount.currency
        payable[currency] = payable.get(currency, 0) + use.amount.amount_minor
    return payable


def _on(entry: JournalEntry, account: Account, currency: Currency) -> int:
    total = 0
    for line in entry.lines:
        if line.account == account and line.amount.currency == currency:
            total += line.amount.amount_minor
    return total


@given(
    balances,
    held(),
    strategies.integers(0, 1000),
    strategies.integers(0, 5),
    strategies.randoms(use_true_random=True),
)
def test_a_payout_takes_all_that_is_payable_and_sends_no_more_than_it_is_worth(
    balance: list[CurrencyPayable],
    holds: list[Hold],
    bps: int,
    carried: int,
    rng: random.Random,
) -> None:
    decision = decide(balance, holds, bps, IN_VND, RATES, carried, NOW)
    assert not isinstance(decision, RateMissing)

    # The reserve gives back what ended, whole, and nothing more than a hold has.
    left = {hold.id: hold for hold in holds}
    used: set[ReserveHoldId] = set()
    for use in decision.uses:
        hold = left[use.hold_id]
        assert use.hold_id not in used
        used.add(use.hold_id)
        assert 0 < use.amount.amount_minor <= hold.left.amount_minor
        assert (hold.ends_at <= NOW) == (use.reason == ReserveUseReason.ENDED)
        if use.reason == ReserveUseReason.ENDED:
            assert use.amount == hold.left
    for hold in holds:
        assert hold.ends_at > NOW or hold.id in used

    payable = _payable_after(balance, decision.uses)
    value = Fraction(0)
    for currency, amount_minor in payable.items():
        value += _worth(amount_minor, currency)
    match decision:
        case NothingDue(uses=uses):
            if any(use.reason == ReserveUseReason.DEBT for use in uses):
                # Over by less than one unit of the hold it came from.
                assert value < 256
            else:
                assert value <= 0
            standing = [hold for hold in holds if hold.ends_at > NOW]
            taken = {use.hold_id: use.amount for use in uses}
            if value < 0:
                assert all(taken.get(hold.id) == hold.left for hold in standing)
        case CarriedOver(left=too_little):
            minimum = IN_VND.minimum.amount_minor
            assert too_little.amount_minor < minimum
            if carried >= PAID_ANYWAY_AFTER:
                assert too_little.amount_minor <= IN_VND.transfer_fee.amount_minor
        case Pays():
            _check_paid(decision, payable, bps, carried, value, rng)


def _check_paid(
    pays: Pays,
    payable: dict[Currency, int],
    bps: int,
    carried: int,
    value: Fraction,
    rng: random.Random,
) -> None:
    before_fee = pays.amount.amount_minor + pays.transfer_fee.amount_minor
    small = before_fee < IN_VND.minimum.amount_minor
    assert small == (pays.transfer_fee.amount_minor > 0)
    assert not small or carried >= PAID_ANYWAY_AFTER
    reserved = Fraction(0)
    for part in pays.parts:
        reserved += _worth(part.reserve_minor, part.currency)
    # Each currency is rounded by at most half a dong.
    assert abs(value - reserved - before_fee) <= Fraction(len(pays.parts), 2)

    entry = payout_entry(RUN, MERCHANT, pays, SYSTEM, NOW, rng)
    for currency in RATES:
        assert _on(entry, MerchantPayable(MERCHANT), currency) == payable.get(
            currency, 0
        )
    in_transit = _on(entry, MerchantPayoutInTransit(MERCHANT), Currency.VND)
    assert in_transit == -pays.amount.amount_minor
    if pays.uses:
        given_back = reserve_entry(RUN, MERCHANT, pays.uses, SYSTEM, NOW, rng)
        for currency in RATES:
            assert _on(given_back, Reserve(MERCHANT), currency) == -_on(
                given_back, MerchantPayable(MERCHANT), currency
            )


def _fx(base: Currency, quote: Currency, rate: int, as_of: date) -> FxRate:
    return FxRate(
        base=base,
        quote=quote,
        rate=Fraction(rate),
        as_of=as_of,
        status=ResearchStatus.VERIFIED,
        source="test",
    )


def test_a_rate_is_used_for_five_days() -> None:
    today = NOW.date()
    young = _fx(Currency.USD, Currency.VND, 25600, today - timedelta(days=5))
    old = _fx(Currency.EUR, Currency.USD, 2, today - timedelta(days=6))
    rates = rates_into((young, old), Currency.VND, today)
    assert rates == {Currency.VND: Fraction(1), Currency.USD: Fraction(25600)}


def test_a_debt_without_a_rate_waits() -> None:
    balance = [
        CurrencyPayable(Currency.VND, 5_000_000, 5_000_000),
        CurrencyPayable(Currency.EUR, -1, 0),
    ]
    assert decide(balance, [], 0, IN_VND, RATES, 0, NOW) == RateMissing()
