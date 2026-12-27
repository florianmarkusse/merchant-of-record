"""What a payout run does with a merchant's month (docs/design-payouts.md §3). Pure: the
run reads, asks this, and writes the answer.

Amounts in several currencies are weighed in the one the merchant is paid in, at our
reference rates, exactly. Only what is sent is rounded, once per currency.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from fractions import Fraction

from mor.ids import ReserveHoldId
from mor.markets.fx import FxMissing, chained_rate
from mor.markets.records import FxRate
from mor.money.amount import Money
from mor.money.convert import converted_minor
from mor.money.currency import Currency, exponent
from mor.money.rounding import RoundingMode, round_fraction
from mor.payouts.records import Hold, PayoutCurrency, ReserveUseReason


RATE_DAYS = 5  # an older rate is not used
PAID_ANYWAY_AFTER = 3  # months carried over in a row
PAID_ROUNDING = RoundingMode.HALF_EVEN  # the rest stays in `fx_position`, ours
RESERVE_ROUNDING = RoundingMode.FLOOR  # in the merchant's favour
BPS = 10_000


@dataclass(frozen=True)
class CurrencyPayable:
    """Of the balance in one currency."""

    currency: Currency
    payable_minor: int  # what no held order keeps back; below zero is a debt
    added_minor: int  # by the orders this run would release


@dataclass(frozen=True)
class ReserveUse:
    hold_id: ReserveHoldId
    amount: Money
    reason: ReserveUseReason


@dataclass(frozen=True, kw_only=True)
class Part:
    """What a payout takes of one currency: `paid_minor` is `payable_minor` less
    `reserve_minor`, in the currency paid in."""

    currency: Currency
    payable_minor: int
    reserve_minor: int
    paid_minor: int
    rate: Fraction  # of the currency paid in, per unit of this one


@dataclass(frozen=True)
class RateMissing:
    """No rate young enough: nothing is decided."""


@dataclass(frozen=True)
class NothingDue:
    uses: tuple[ReserveUse, ...]


@dataclass(frozen=True)
class CarriedOver:
    uses: tuple[ReserveUse, ...]
    left: Money  # what was too little


@dataclass(frozen=True, kw_only=True)
class Pays:
    uses: tuple[ReserveUse, ...]
    parts: tuple[Part, ...]
    amount: Money  # what is sent, the fee taken off
    transfer_fee: Money  # zero, unless it was too little for too long


type Decision = RateMissing | NothingDue | CarriedOver | Pays


def rates_into(
    fx_rates: Sequence[FxRate], paid_in: Currency, today: date
) -> dict[Currency, Fraction]:
    """Units of `paid_in` per unit of each currency that a chain of young rates links
    to it."""
    oldest = today - timedelta(days=RATE_DAYS)
    young: list[FxRate] = []
    for fx in fx_rates:
        if fx.as_of >= oldest:
            young.append(fx)
    rates: dict[Currency, Fraction] = {}
    for currency in Currency:
        found = chained_rate(tuple(young), currency, paid_in)
        if not isinstance(found, FxMissing):
            rates[currency] = found
    return rates


def _worth_of_one(currency: Currency, paid_in: Currency, rate: Fraction) -> Fraction:
    """A minor unit of the currency, in minor units of the one paid in."""
    return rate * Fraction(10 ** exponent(paid_in), 10 ** exponent(currency))


def decide(
    balance: Sequence[CurrencyPayable],
    holds: Sequence[Hold],
    reserve_bps: int,
    paid_in: PayoutCurrency,
    rates: Mapping[Currency, Fraction],
    carried_over: int,
    now: datetime,
) -> Decision:
    """`holds` the oldest first; `carried_over`: the months in a row before this one."""
    to = paid_in.minimum.currency
    payable: dict[Currency, int] = {}
    added: dict[Currency, int] = {}
    for each in balance:
        payable[each.currency] = each.payable_minor
        added[each.currency] = each.added_minor

    # Holds whose time is over are the merchant's again.
    uses: list[ReserveUse] = []
    standing: list[Hold] = []
    for hold in holds:
        if hold.ends_at > now:
            standing.append(hold)
            continue
        uses.append(ReserveUse(hold.id, hold.left, ReserveUseReason.ENDED))
        currency = hold.left.currency
        payable[currency] = payable.get(currency, 0) + hold.left.amount_minor

    value = Fraction(0)
    for currency, amount_minor in payable.items():
        if amount_minor == 0:
            continue
        rate = rates.get(currency)
        if rate is None:
            return RateMissing()
        value += amount_minor * _worth_of_one(currency, to, rate)

    if value < 0:
        for hold in standing:
            rate = rates.get(hold.left.currency)
            if rate is None:
                return RateMissing()
            one = _worth_of_one(hold.left.currency, to, rate)
            wanted = round_fraction(-value / one, RoundingMode.CEILING)
            taken = min(hold.left.amount_minor, wanted)
            uses.append(
                ReserveUse(
                    hold.id, Money(taken, hold.left.currency), ReserveUseReason.DEBT
                )
            )
            value += taken * one
            if value >= 0:
                break
        return NothingDue(tuple(uses))
    if value == 0:
        return NothingDue(tuple(uses))

    parts: list[Part] = []
    total = 0
    for currency in Currency:
        payable_minor = payable.get(currency, 0)
        added_minor = max(0, added.get(currency, 0))
        reserve = round_fraction(
            Fraction(added_minor * reserve_bps, BPS), RESERVE_ROUNDING
        )
        if payable_minor == 0 and reserve == 0:
            continue
        rate = rates.get(currency)
        if rate is None:
            return RateMissing()
        paid = converted_minor(
            Money(payable_minor - reserve, currency), to, rate, PAID_ROUNDING
        )
        parts.append(
            Part(
                currency=currency,
                payable_minor=payable_minor,
                reserve_minor=reserve,
                paid_minor=paid,
                rate=rate,
            )
        )
        total += paid

    fee = Money(0, to)
    if total < paid_in.minimum.amount_minor:
        fee = paid_in.transfer_fee
        if carried_over < PAID_ANYWAY_AFTER or total <= fee.amount_minor:
            return CarriedOver(tuple(uses), Money(total, to))
    return Pays(
        uses=tuple(uses),
        parts=tuple(parts),
        amount=Money(total - fee.amount_minor, to),
        transfer_fee=fee,
    )
