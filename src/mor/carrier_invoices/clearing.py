"""What a carrier's line clears of what the buyer paid us for the shipment, and
what it leaves (docs/design-carrier-invoices.md §5). Pure.

What we held is read from the quote option the buyer paid, as the capture booked
it (`mor.orders.posting`). A group is cleared once, whole, by the first line that
bills it with a positive amount; all else a line bills is a difference.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from fractions import Fraction
from typing import Literal

from mor.carriers.port import ChargeGroup
from mor.markets.records import Collector
from mor.money.amount import Money, subtract
from mor.money.currency import Currency, exponent
from mor.money.rounding import RoundingMode, round_fraction
from mor.quote.build import Part
from mor.quote.groups import PartKind


CLEARING_ROUNDING = RoundingMode.HALF_EVEN

# What the buyer can have paid us for: never `other`, which no quote names.
type HeldChargeGroup = Literal[
    ChargeGroup.CARRIAGE, ChargeGroup.DUTY_PAID_FEE, ChargeGroup.BORDER
]
HELD_GROUPS: tuple[HeldChargeGroup, ...] = (
    ChargeGroup.CARRIAGE,
    ChargeGroup.DUTY_PAID_FEE,
    ChargeGroup.BORDER,
)


@dataclass(frozen=True)
class HeldGroup:
    """`amount` is what the capture booked, each part rounded; `exact` the same
    parts before rounding, in the currency's minor units."""

    group: HeldChargeGroup
    amount: Money
    exact: Fraction


def held_group_of(
    kind: PartKind, collector: Collector | None
) -> HeldChargeGroup | None:
    """The group a quote's part is held for. None: not for the carrier."""
    match kind:
        case PartKind.FREIGHT | PartKind.SURCHARGE | PartKind.FUEL:
            return ChargeGroup.CARRIAGE
        case PartKind.DUTY_PAID_FEE:
            return ChargeGroup.DUTY_PAID_FEE
        case (
            PartKind.DUTY
            | PartKind.ADDITIONAL_DUTY
            | PartKind.CUSTOMS_FEE
            | PartKind.IMPORT_TAX
            | PartKind.OTHER_TAX
        ):
            return ChargeGroup.BORDER if collector == Collector.BORDER else None
        case PartKind.GOODS | PartKind.PSP_FEE | PartKind.FX | PartKind.MOR_MARGIN:
            return None


def held_groups(parts: Sequence[Part], currency: Currency) -> tuple[HeldGroup, ...]:
    """What the paid option's parts hold for the carrier, in the quote's
    currency. A group that comes to nothing is left out."""
    held: list[HeldGroup] = []
    for group in HELD_GROUPS:
        booked = 0
        exact = Fraction(0)
        for part in parts:
            if held_group_of(part.kind, part.collector) == group:
                booked += part.amount.amount_minor
                exact += part.exact
        if booked != 0:
            held.append(HeldGroup(group, Money(booked, currency), exact))
    return tuple(held)


@dataclass(frozen=True)
class GroupBill:
    """What one line bills for one group, a credit negative."""

    group: ChargeGroup
    billed: Money


@dataclass(frozen=True)
class Cleared:
    held: HeldGroup
    converted: Money  # in the invoice's currency


@dataclass(frozen=True, kw_only=True)
class GroupOutcome:
    group: ChargeGroup
    billed: Money
    cleared: Cleared | None
    difference: Money  # billed less cleared: positive, and we held too little


def converted_held(held: HeldGroup, to: Currency, rate: Fraction) -> Money:
    """What we held, in the invoice's currency; `rate` is units of `to` per unit
    of the currency we held it in. From the exact amount: a price the carrier
    gave comes back as it gave it, where the rounding up of each part in the
    buyer's currency would leave a difference on every parcel. That rounding
    stays in `fx_position`."""
    if held.amount.currency == to:
        return held.amount
    major = held.exact / 10 ** exponent(held.amount.currency)
    return Money(
        round_fraction(major * rate * 10 ** exponent(to), CLEARING_ROUNDING), to
    )


def line_outcomes(
    bills: Sequence[GroupBill], open_groups: Sequence[HeldGroup], rate: Fraction
) -> tuple[GroupOutcome, ...]:
    """What one line does. `open_groups`: what we hold and no line has cleared
    yet, nothing for a cancelled label's line. A group billed at zero is left
    out."""
    outcomes: list[GroupOutcome] = []
    for bill in bills:
        if bill.billed.amount_minor == 0:
            continue
        cleared: Cleared | None = None
        difference = bill.billed
        if bill.billed.amount_minor > 0:
            for held in open_groups:
                if held.group == bill.group:
                    converted = converted_held(held, bill.billed.currency, rate)
                    cleared = Cleared(held, converted)
                    difference = subtract(bill.billed, converted)
        outcomes.append(
            GroupOutcome(
                group=bill.group,
                billed=bill.billed,
                cleared=cleared,
                difference=difference,
            )
        )
    return tuple(outcomes)
