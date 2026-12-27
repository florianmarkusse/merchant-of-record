"""A dispute's journal entries (docs/design-disputes.md §3). Pure.

its money taken, and the reverse when it is given back:
  Dr dispute_held:{psp account}      what the bank took
  Cr psp_clearing:{psp account}      the same

lost, and the reverse when it is won after all:
  Dr dispute_borne                   what it holds
  Cr dispute_held:{psp account}      the same

a person decides that the merchant bears it, and the reverse of that:
  Dr fx_fee_collected                the conversion fee in it, never the merchant's
  Dr merchant_payable                the rest, in the merchant's currency
  Cr dispute_borne                   what was lost
  Cr psp_fee_variance:{psp account}  the PSP's fee for the dispute
  Where the merchant has another currency, the rest goes through `fx_position`.
"""

import random
from dataclasses import dataclass
from datetime import datetime
from fractions import Fraction
from typing import Literal

from mor.audit import Actor
from mor.ids import (
    DisputeId,
    JournalKey,
    MerchantId,
    OrderId,
    PspAccountId,
    PspEventId,
)
from mor.ledger.account import (
    Account,
    DisputeBorne,
    DisputeHeld,
    FxFeeCollected,
    FxPosition,
    MerchantPayable,
    PspClearing,
    PspFeeVariance,
)
from mor.ledger.entry import JournalEntry, Line, build_entry, credit, debit
from mor.money.amount import Money
from mor.money.convert import converted_minor
from mor.money.currency import Currency
from mor.money.rounding import RoundingMode, round_fraction


BEARING_ROUNDING = RoundingMode.HALF_EVEN

# Whether an entry books something or takes back what was booked.
type Direction = Literal["booked", "reversed"]


def _signed(minor: int, direction: Direction) -> int:
    match direction:
        case "booked":
            return minor
        case "reversed":
            return -minor


def _suffix(direction: Direction) -> str:
    match direction:
        case "booked":
            return ""
        case "reversed":
            return ":reversed"


def funds_entry(
    dispute_id: DisputeId,
    vendor_event_id: PspEventId,
    psp_account_id: PspAccountId,
    amount: Money,
    moved: Literal["taken", "returned"],
    moved_at: datetime,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> JournalEntry:
    held = DisputeHeld(psp_account_id)
    clearing = PspClearing(psp_account_id)
    match moved:
        case "taken":
            lines = [debit(held, amount), credit(clearing, amount)]
        case "returned":
            lines = [debit(clearing, amount), credit(held, amount)]
    return build_entry(
        JournalKey(f"dispute-funds:{dispute_id}:{vendor_event_id}"),
        f"dispute {dispute_id}: money {moved}",
        moved_at,
        actor,
        lines,
        now,
        rng,
    )


def loss_entry(
    dispute_id: DisputeId,
    loss: int,
    psp_account_id: PspAccountId,
    lost: Money,
    direction: Direction,
    at: datetime,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> JournalEntry:
    """`loss`: which of its losses, counted from 1."""
    held = DisputeHeld(psp_account_id)
    match direction:
        case "booked":
            lines = [debit(DisputeBorne(), lost), credit(held, lost)]
        case "reversed":
            lines = [debit(held, lost), credit(DisputeBorne(), lost)]
    return build_entry(
        JournalKey(f"dispute-lost:{dispute_id}:{loss}{_suffix(direction)}"),
        f"loss {loss} of dispute {dispute_id} {direction}",
        at,
        actor,
        lines,
        now,
        rng,
    )


@dataclass(frozen=True, kw_only=True)
class MerchantLoss:
    """What the merchant bears of a lost dispute: what was lost and the PSP's fee, less
    the conversion fee, all three in the dispute's currency; `merchant` is that in the
    merchant's."""

    lost: Money
    fee_minor: int
    conversion_fee_minor: int
    merchant: Money


def conversion_fee_in(
    lost_minor: int, captured_minor: int, collected_minor: int, given_back_minor: int
) -> int:
    """The part of the conversion fee the buyer paid that belongs to what was lost, and
    no more than is left of it."""
    share = round_fraction(
        Fraction(collected_minor * lost_minor, captured_minor), BEARING_ROUNDING
    )
    return max(0, min(share, collected_minor - given_back_minor))


def merchant_loss(
    lost: Money,
    fee_minor: int,
    conversion_fee_minor: int,
    to: Currency,
    rate: Fraction,
) -> MerchantLoss:
    """`rate`: units of `to` per unit of the dispute's currency."""
    borne = Money(lost.amount_minor + fee_minor - conversion_fee_minor, lost.currency)
    return MerchantLoss(
        lost=lost,
        fee_minor=fee_minor,
        conversion_fee_minor=conversion_fee_minor,
        merchant=Money(converted_minor(borne, to, rate, BEARING_ROUNDING), to),
    )


def decision_entry(
    dispute_id: DisputeId,
    number: int,
    borne: MerchantLoss,
    psp_account_id: PspAccountId,
    order_id: OrderId,
    merchant_id: MerchantId,
    direction: Direction,
    at: datetime,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> JournalEntry:
    """Of decision `number`, that the merchant bears it."""
    lines: list[Line] = []
    currency = borne.lost.currency

    def post(account: Account, minor: int, in_currency: Currency) -> None:
        if minor != 0:
            lines.append(Line(account, Money(_signed(minor, direction), in_currency)))

    lost = borne.lost.amount_minor
    share = borne.merchant
    post(DisputeBorne(), -lost, currency)
    post(PspFeeVariance(psp_account_id), -borne.fee_minor, currency)
    post(FxFeeCollected(), borne.conversion_fee_minor, currency)
    if share.currency != currency:
        rest = lost + borne.fee_minor - borne.conversion_fee_minor
        post(FxPosition(), rest, currency)
        post(FxPosition(), -share.amount_minor, share.currency)
    post(MerchantPayable(merchant_id), share.amount_minor, share.currency)
    return build_entry(
        JournalKey(f"dispute-decision:{dispute_id}:{number}{_suffix(direction)}"),
        f"decision {number} on dispute {dispute_id}, the merchant's, {direction}",
        at,
        actor,
        lines,
        now,
        rng,
        order_id=order_id,
    )
