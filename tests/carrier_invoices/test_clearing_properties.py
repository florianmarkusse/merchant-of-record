"""What a carrier's lines clear of what the buyer paid us
(docs/design-carrier-invoices.md §5, §9). Pure: what we say we held is what the
capture booked, a line's entry balances for any amounts and rate, and a
shipment's lines give the same balances in whatever order they come."""

import random
import uuid
from dataclasses import dataclass
from datetime import date
from fractions import Fraction

from hypothesis import given, strategies

from mor.audit import Actor, ActorKind
from mor.carrier_invoices.clearing import (
    HELD_GROUPS,
    GroupBill,
    HeldGroup,
    held_groups,
    line_outcomes,
)
from mor.carrier_invoices.entries import held_account, line_entry
from mor.carriers.port import ChargeGroup
from mor.ids import (
    ActorId,
    CarrierCode,
    CarrierInvoiceLineId,
    CarrierInvoiceNo,
    CountryCode,
    MerchantId,
    OrderId,
    PaymentAttemptId,
    PspAccountId,
)
from mor.ledger.account import Account, CarrierSuspense, DutiesPayable, ShippingPayable
from mor.ledger.entry import JournalEntry
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.orders.posting import capture_entry
from tests.payments.paid_quotes import NOW, PaidQuote, paid_quotes


ACTOR = Actor(ActorKind.SYSTEM, ActorId("test"))
CARRIER = CarrierCode("carrier")


@dataclass(frozen=True)
class _At:
    account: Account
    currency: Currency


type Balances = dict[_At, int]


def _add(balances: Balances, entry: JournalEntry) -> None:
    for line in entry.lines:
        key = _At(line.account, line.amount.currency)
        balances[key] = balances.get(key, 0) + line.amount.amount_minor


@given(paid_quotes())
def test_what_we_held_is_what_the_capture_booked(paid: PaidQuote) -> None:
    captured: Balances = {}
    _add(
        captured,
        capture_entry(
            OrderId(uuid.UUID(int=5)),
            PaymentAttemptId(uuid.UUID(int=7)),
            paid.quote,
            0,
            paid.lines,
            MerchantId(uuid.UUID(int=6)),
            PspAccountId(uuid.UUID(int=8)),
            CountryCode("SG"),
            CARRIER,
            NOW,
            ACTOR,
            NOW,
            random.Random(0),
        ),
    )
    held: Balances = {}
    for group in held_groups(paid.quote.options[0].parts, paid.quote.currency):
        key = _At(held_account(group.group, CARRIER), group.amount.currency)
        held[key] = held.get(key, 0) - group.amount.amount_minor
    for account in (ShippingPayable(CARRIER), DutiesPayable(CARRIER)):
        key = _At(account, Currency.SGD)
        assert held.get(key, 0) == captured.get(key, 0)


@strategies.composite
def _held(draw: strategies.DrawFn) -> tuple[HeldGroup, ...]:
    """Exact amounts as a quote's: whole ones and parts of a cent, each booked
    rounded up."""
    held: list[HeldGroup] = []
    for group in HELD_GROUPS:
        if draw(strategies.booleans()):
            exact = Fraction(
                draw(strategies.integers(1, 10**9)), draw(strategies.integers(1, 1000))
            )
            booked = Money(-(-exact.numerator // exact.denominator), Currency.SGD)
            held.append(HeldGroup(group, booked, exact))
    return tuple(held)


_lines = strategies.lists(
    strategies.dictionaries(
        strategies.sampled_from(ChargeGroup), strategies.integers(-(10**9), 10**9)
    ),
    max_size=5,
)
_rates = strategies.fractions(Fraction(1, 10**5), 10**5, max_denominator=10**5)


def _booked(
    lines: list[dict[ChargeGroup, int]],
    held: tuple[HeldGroup, ...],
    currency: Currency,
    rate: Fraction,
    rng: random.Random,
) -> Balances:
    """Every line in turn, as the match books them."""
    balances: Balances = {}
    left = list(held)
    for number, line in enumerate(lines, start=1):
        bills: list[GroupBill] = []
        for group, amount in line.items():
            bills.append(GroupBill(group, Money(amount, currency)))
        outcomes = line_outcomes(bills, left, rate)
        for outcome in outcomes:
            if outcome.cleared is not None:
                left.remove(outcome.cleared.held)
        entry = line_entry(
            CarrierInvoiceLineId(uuid.UUID(int=number)),
            CarrierInvoiceNo("IN1"),
            number,
            date(2027, 1, 5),
            CARRIER,
            outcomes,
            ACTOR,
            NOW,
            rng,
        )
        billed = sum(line.values())
        if entry is None:
            assert set(line.values()) <= {0}
            continue
        _add(balances, entry)  # `build_entry` refused one that does not balance
        out_of_suspense = 0
        for booked in entry.lines:
            if booked.account == CarrierSuspense(CARRIER):
                out_of_suspense -= booked.amount.amount_minor
        assert out_of_suspense == billed
    for key, amount in list(balances.items()):
        if amount == 0:
            del balances[key]
    return balances


@given(
    lines=_lines,
    held=_held(),
    currency=strategies.sampled_from([Currency.SGD, Currency.VND, Currency.USD]),
    rate=_rates,
    data=strategies.data(),
    rng=strategies.randoms(use_true_random=True),
)
def test_a_shipments_lines_give_the_same_balances_in_any_order(
    lines: list[dict[ChargeGroup, int]],
    held: tuple[HeldGroup, ...],
    currency: Currency,
    rate: Fraction,
    data: strategies.DataObject,
    rng: random.Random,
) -> None:
    """In one currency: what we held is converted once, for the line that clears
    it."""
    other = data.draw(strategies.permutations(lines))
    booked = _booked(lines, held, currency, rate, rng)
    assert booked == _booked(other, held, currency, rate, rng)
    # Each group billed at all is cleared once, whole.
    cleared: Balances = {}
    for group in held:
        for line in lines:
            if line.get(group.group, 0) > 0:
                key = _At(held_account(group.group, CARRIER), Currency.SGD)
                cleared[key] = cleared.get(key, 0) + group.amount.amount_minor
                break
    for account in (ShippingPayable(CARRIER), DutiesPayable(CARRIER)):
        key = _At(account, Currency.SGD)
        assert booked.get(key, 0) == cleared.get(key, 0)
