"""What of a difference a merchant is charged or given back
(docs/design-carrier-invoices.md §6). Pure: never more than was charged comes
back, the entry balances for any amounts and rate, and its reverse undoes it."""

import random
import uuid
from datetime import UTC, datetime
from fractions import Fraction

from hypothesis import given, strategies

from mor.audit import Actor, ActorKind
from mor.carrier_invoices.attribution import PassedOn, passed_on
from mor.carrier_invoices.entries import decision_entry, reversal_entry
from mor.ids import ActorId, CarrierCode, MerchantId, OrderId, VarianceCaseId
from mor.ledger.account import CarrierVariance, MerchantPayable
from mor.money.amount import Money
from mor.money.currency import Currency


NOW = datetime(2027, 1, 5, 9, 0, tzinfo=UTC)
ACTOR = Actor(ActorKind.STAFF, ActorId("test"))
CARRIER = CarrierCode("carrier")
MERCHANT = MerchantId(uuid.UUID(int=1))
CASE = VarianceCaseId(uuid.UUID(int=2))
ORDER = OrderId(uuid.UUID(int=5))

_currencies = strategies.sampled_from([Currency.SGD, Currency.VND, Currency.THB])
_rates = strategies.fractions(Fraction(1, 10**5), 10**5, max_denominator=10**5)


@given(
    difference=strategies.integers(-(10**12), 10**12).filter(bool),
    charged=strategies.integers(0, 10**12),
    billed_in=_currencies,
    to=_currencies,
    drawn_rate=_rates,
)
def test_a_merchant_never_gets_back_more_than_it_was_charged(
    difference: int,
    charged: int,
    billed_in: Currency,
    to: Currency,
    drawn_rate: Fraction,
) -> None:
    rate = Fraction(1) if billed_in == to else drawn_rate
    billed = Money(difference, billed_in)
    passed = passed_on(billed, charged, to, rate)
    if not isinstance(passed, PassedOn):
        assert passed == "no_amount" or (difference < 0 and charged == 0)
        return
    out = passed.of_difference.amount_minor
    borne = passed.merchant.amount_minor
    assert charged + borne >= 0
    assert (borne > 0) == (difference > 0)
    # No more leaves the variance than was in it, and all of a bill does.
    assert 0 <= Fraction(out, difference) <= 1
    if difference > 0 or -borne < charged:
        assert out == difference
    if billed_in == to:
        assert out == borne

    entry = decision_entry(
        CASE, 1, passed, CARRIER, ORDER, MERCHANT, ACTOR, NOW, random.Random(0)
    )
    undone = reversal_entry(
        CASE, 1, passed, CARRIER, ORDER, MERCHANT, ACTOR, NOW, random.Random(0)
    )
    assert len(entry.lines) == len(undone.lines)
    for made, reversed_line in zip(entry.lines, undone.lines, strict=True):
        assert made.account == reversed_line.account
        assert made.amount.currency == reversed_line.amount.currency
        assert made.amount.amount_minor == -reversed_line.amount.amount_minor
        if made.account == MerchantPayable(MERCHANT):
            assert made.amount == passed.merchant
        if made.account == CarrierVariance(CARRIER):
            assert made.amount.amount_minor == -out
