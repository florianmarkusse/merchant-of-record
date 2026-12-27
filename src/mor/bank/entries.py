"""The bank's journal entries and the matching rule (docs/design-payments.md
§7, the bank statement). Pure.

    an entry the bank shows, as it is stored, in its currency:
      Dr bank:{bank account}             the amount (a debit the other way)
      Cr bank_suspense:{bank account}    the same
    an entry matched to what we knew of, by rule or by a person:
      Dr bank_suspense:{bank account}    what the bank shows (a debit the other way)
      Cr {what it clears}                the same

What it clears: `payout_in_transit` for a PSP's payout, `merchant_payout_in_transit`
for a transfer to a merchant and for its money coming back, `funds_in_transit` for
either side of a conversion (docs/design-payouts.md §10), `carrier_payable` for a
carrier's bill we paid.

What the bank shows is matched whatever we expected: a shortfall or an excess stays in
transit, shown to staff, never written off here.
"""

import random
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time

from mor.audit import Actor
from mor.bank.port import BankSide
from mor.ids import (
    BankAccountId,
    BankEntryId,
    BankTransactionId,
    CarrierCode,
    JournalKey,
    PayoutConversionId,
    PayoutInstructionId,
    SettlementPayoutId,
)
from mor.ledger.account import Account, Bank, BankSuspense
from mor.ledger.entry import JournalEntry, Line, build_entry, credit, debit
from mor.money.amount import Money


def entry_key(
    bank_account_id: BankAccountId, vendor_entry_id: BankTransactionId
) -> JournalKey:
    return JournalKey(f"bank-entry:{bank_account_id}:{vendor_entry_id}")


def match_key(
    bank_account_id: BankAccountId, vendor_entry_id: BankTransactionId
) -> JournalKey:
    return JournalKey(f"bank-match:{bank_account_id}:{vendor_entry_id}")


def booked_at(booked_on: date) -> datetime:
    """A bank books by day: the entry is effective at its start, in UTC."""
    return datetime.combine(booked_on, time(), UTC)


def _post(lines: list[Line], account: Account, amount: Money) -> None:
    """Debit a positive amount, credit a negative one."""
    if amount.amount_minor > 0:
        lines.append(debit(account, amount))
    else:
        lines.append(credit(account, Money(-amount.amount_minor, amount.currency)))


def bank_entry(
    bank_account_id: BankAccountId,
    vendor_entry_id: BankTransactionId,
    amount: Money,
    booked_on: date,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> JournalEntry:
    """What the bank shows, in `bank`, and unexplained until matched.
    `amount` is signed and never zero."""
    lines: list[Line] = []
    _post(lines, Bank(bank_account_id), amount)
    _post(
        lines,
        BankSuspense(bank_account_id),
        Money(-amount.amount_minor, amount.currency),
    )
    return build_entry(
        entry_key(bank_account_id, vendor_entry_id),
        f"bank entry {vendor_entry_id}",
        booked_at(booked_on),
        actor,
        lines,
        now,
        rng,
    )


def match_entry(
    bank_account_id: BankAccountId,
    vendor_entry_id: BankTransactionId,
    clears: Account,
    what: str,
    amount: Money,
    booked_on: date,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> JournalEntry:
    """An entry explained: it leaves suspense and clears what we had in transit or
    owed. `amount` is signed, as the bank shows it."""
    lines: list[Line] = []
    _post(lines, BankSuspense(bank_account_id), amount)
    _post(lines, clears, Money(-amount.amount_minor, amount.currency))
    return build_entry(
        match_key(bank_account_id, vendor_entry_id),
        f"bank entry {vendor_entry_id} is {what}",
        booked_at(booked_on),
        actor,
        lines,
        now,
        rng,
    )


# --- matching -----------------------------------------------------------------


def side_of(amount_minor: int) -> BankSide:
    """Of an entry, whose amount is never zero."""
    return BankSide.IN if amount_minor > 0 else BankSide.OUT


@dataclass(frozen=True)
class UnmatchedEntry:
    entry_id: BankEntryId
    side: BankSide
    remittance: str


@dataclass(frozen=True)
class PspPayout:
    payout_id: SettlementPayoutId


@dataclass(frozen=True)
class Transfer:
    """To a merchant: it goes out, and its money may come back in."""

    instruction_id: PayoutInstructionId


@dataclass(frozen=True)
class Conversion:
    """What it sold goes out of one account, what it bought comes into another."""

    conversion_id: PayoutConversionId


type Named = PspPayout | Transfer | Conversion


@dataclass(frozen=True)
class Carrier:
    """Whose bill an entry paid. Only a person says so: a carrier's debit need not name
    an invoice of ours."""

    carrier: CarrierCode


type Linkable = Named | Carrier


@dataclass(frozen=True)
class Expected:
    """What an entry of this side may be, and each reference that names it."""

    named: Named
    side: BankSide
    references: tuple[str, ...]


@dataclass(frozen=True)
class Pair:
    entry_id: BankEntryId
    named: Named


_TOKEN = re.compile(r"[A-Za-z0-9_-]+")


def tokens(remittance: str) -> frozenset[str]:
    """The words of a remittance text a reference can be: a payout's id is
    one of them whole, never a part of one (`stl_1` is not in `stl_12`)."""
    return frozenset(_TOKEN.findall(remittance))


def pairs(
    entries: Sequence[UnmatchedEntry], expected: Sequence[Expected]
) -> list[Pair]:
    """An entry and what is expected on its side pair when a reference of it is a whole
    word of the entry's text and each is the other's only candidate. Never by
    amount: two candidates on either side pair nothing, for a person."""
    candidates: dict[BankEntryId, list[Expected]] = {}
    claimed_by: dict[Expected, int] = {}
    for entry in entries:
        words = tokens(entry.remittance)
        found: list[Expected] = []
        for each in expected:
            if each.side == entry.side and not words.isdisjoint(each.references):
                found.append(each)
                claimed_by[each] = claimed_by.get(each, 0) + 1
        candidates[entry.entry_id] = found
    paired: list[Pair] = []
    for entry in entries:
        found = candidates[entry.entry_id]
        if len(found) == 1 and claimed_by[found[0]] == 1:
            paired.append(Pair(entry.entry_id, found[0].named))
    return paired
