"""The journal entries of a payout run and of what becomes of its payout
(docs/design-payouts.md §3, §6). Pure.

what a run takes out of the reserve:
  Dr reserve:{merchant}
  Cr merchant_payable:{merchant}
a payout, per currency of the balance:
  Dr merchant_payable:{merchant}            what is payable; Cr for a debt set off
  Cr reserve:{merchant}                     what we hold back
  Cr fx_position                            the rest, if it is paid in another
and in the currency paid in:
  Dr fx_position                            that rest converted
  Cr merchant_payout_in_transit:{merchant}  what we send
  Cr transfer_fee_collected                 the fee, for a payout below the minimum
a payout withdrawn: the same the other way round, but for the reserve, which stays held
a transfer that failed or came back, in the currency paid in:
  Dr merchant_payout_in_transit:{merchant}
  Cr merchant_payable:{merchant}
and the other way round for one given up that the rail made after all
"""

import random
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from mor.audit import Actor
from mor.ids import JournalKey, MerchantId, MerchantPayoutRunId, PayoutInstructionId
from mor.ledger.account import (
    Account,
    FxPosition,
    MerchantPayable,
    MerchantPayoutInTransit,
    Reserve,
    TransferFeeCollected,
)
from mor.ledger.entry import JournalEntry, Line, build_entry, credit, debit
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.payouts.deciding import Pays, ReserveUse


def _post(lines: list[Line], account: Account, amount: Money) -> None:
    """A debit, or a credit of what is below zero. Nothing for zero."""
    if amount.amount_minor > 0:
        lines.append(debit(account, amount))
    elif amount.amount_minor < 0:
        lines.append(credit(account, Money(-amount.amount_minor, amount.currency)))


def reserve_entry(
    run_id: MerchantPayoutRunId,
    merchant_id: MerchantId,
    uses: Sequence[ReserveUse],
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> JournalEntry:
    lines: list[Line] = []
    for use in uses:
        lines.append(debit(Reserve(merchant_id), use.amount))
        lines.append(credit(MerchantPayable(merchant_id), use.amount))
    return build_entry(
        JournalKey(f"payout-reserve:{run_id}"),
        "reserve given back",
        now,
        actor,
        lines,
        now,
        rng,
        payout_run_id=run_id,
    )


def payout_entry(
    run_id: MerchantPayoutRunId,
    merchant_id: MerchantId,
    pays: Pays,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> JournalEntry:
    paid_in = pays.amount.currency
    lines: list[Line] = []
    for part in pays.parts:
        rest = part.payable_minor - part.reserve_minor
        _post(
            lines,
            MerchantPayable(merchant_id),
            Money(part.payable_minor, part.currency),
        )
        _post(lines, Reserve(merchant_id), Money(-part.reserve_minor, part.currency))
        if part.currency != paid_in:
            _post(lines, FxPosition(), Money(-rest, part.currency))
            _post(lines, FxPosition(), Money(part.paid_minor, paid_in))
    lines.append(credit(MerchantPayoutInTransit(merchant_id), pays.amount))
    _post(
        lines,
        TransferFeeCollected(),
        Money(-pays.transfer_fee.amount_minor, paid_in),
    )
    return build_entry(
        JournalKey(f"merchant-payout:{run_id}"),
        "payout to the merchant",
        now,
        actor,
        lines,
        now,
        rng,
        payout_run_id=run_id,
    )


@dataclass(frozen=True, kw_only=True)
class SentPart:
    """What a payout took of one currency, less what went to the reserve."""

    currency: Currency
    rest_minor: int
    paid_minor: int  # the same, in the currency paid in


def withdrawn_entry(
    run_id: MerchantPayoutRunId,
    merchant_id: MerchantId,
    parts: Sequence[SentPart],
    amount: Money,
    transfer_fee: Money,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> JournalEntry:
    """Nothing was sent, so nothing was converted and no fee is due: each currency goes
    back as it was."""
    lines: list[Line] = []
    for part in parts:
        rest = Money(part.rest_minor, part.currency)
        _post(
            lines, MerchantPayable(merchant_id), Money(-part.rest_minor, part.currency)
        )
        if part.currency != amount.currency:
            _post(lines, FxPosition(), rest)
            _post(lines, FxPosition(), Money(-part.paid_minor, amount.currency))
    lines.append(debit(MerchantPayoutInTransit(merchant_id), amount))
    _post(lines, TransferFeeCollected(), transfer_fee)
    return build_entry(
        JournalKey(f"merchant-payout-withdrawn:{run_id}"),
        "payout withdrawn",
        now,
        actor,
        lines,
        now,
        rng,
        payout_run_id=run_id,
    )


def transfer_entry(
    run_id: MerchantPayoutRunId,
    merchant_id: MerchantId,
    instruction_id: PayoutInstructionId,
    step: int,
    amount: Money,
    *,
    sent: bool,
    moved_at: datetime,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> JournalEntry:
    """`sent`: the money left after all. Otherwise it is the merchant's balance again,
    in the currency it was converted to."""
    payable = MerchantPayable(merchant_id)
    in_transit = MerchantPayoutInTransit(merchant_id)
    match sent:
        case True:
            lines = [debit(payable, amount), credit(in_transit, amount)]
            what = "transfer to the merchant made after all"
        case False:
            lines = [debit(in_transit, amount), credit(payable, amount)]
            what = "transfer to the merchant not paid"
    return build_entry(
        JournalKey(f"payout-transfer:{instruction_id}:{step}"),
        what,
        moved_at,
        actor,
        lines,
        now,
        rng,
        payout_run_id=run_id,
    )
