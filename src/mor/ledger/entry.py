import random
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from mor.audit import Actor
from mor.ids import JournalEntryId, JournalKey, MerchantPayoutRunId, OrderId, new_uuid7
from mor.ledger.account import Account, MerchantPayable
from mor.money.amount import Money, negated
from mor.money.currency import Currency


@dataclass(eq=False)
class UnbalancedEntry(Exception):
    """An entry that breaks double-entry rules: a bug in the code that built
    it. The database refuses it too, at commit."""

    detail: str


@dataclass(eq=False)
class NothingNamed(Exception):
    """An entry changes what we owe a merchant and names neither its order nor the
    payout run that made it: a payout could not tell what of it to hold
    (docs/design-payouts.md §2). The database refuses it too, at commit."""

    idempotency_key: JournalKey


@dataclass(frozen=True)
class Line:
    """Debit positive, credit negative. Built with `debit` and `credit`, or with
    `post` from an amount that already has its sign."""

    account: Account
    amount: Money


@dataclass(frozen=True, kw_only=True)
class JournalEntry:
    id: JournalEntryId
    idempotency_key: JournalKey
    description: str
    effective_at: datetime
    recorded_at: datetime
    actor: Actor
    order_id: OrderId | None  # whose money it moves, where it is one order's
    payout_run_id: MerchantPayoutRunId | None  # the run that moved it, never both
    lines: tuple[Line, ...]


def debit(account: Account, amount: Money) -> Line:
    if amount.amount_minor <= 0:
        raise UnbalancedEntry(f"debit of {amount} must be positive")
    return Line(account, amount)


def credit(account: Account, amount: Money) -> Line:
    if amount.amount_minor <= 0:
        raise UnbalancedEntry(f"credit of {amount} must be positive")
    return Line(account, negated(amount))


def post(lines: list[Line], account: Account, amount: Money) -> None:
    """Add a line for a signed amount: a debit above zero, a credit below it, and none
    for zero."""
    if amount.amount_minor != 0:
        lines.append(Line(account, amount))


@dataclass(frozen=True)
class _Balance:
    account: Account
    currency: Currency


def summed(lines: Sequence[Line]) -> list[Line]:
    """Combine lines on the same account and currency, keeping first-seen order
    and dropping zero sums."""
    totals: dict[_Balance, int] = {}
    for line in lines:
        key = _Balance(line.account, line.amount.currency)
        totals[key] = totals.get(key, 0) + line.amount.amount_minor
    result: list[Line] = []
    for balance, amount in totals.items():
        if amount != 0:
            result.append(Line(balance.account, Money(amount, balance.currency)))
    return result


def _require_utc(name: str, moment: datetime) -> None:
    if moment.utcoffset() != timedelta(0):
        raise ValueError(f"{name} must be aware UTC, got {moment!r}")


def build_entry(
    idempotency_key: JournalKey,
    description: str,
    effective_at: datetime,
    actor: Actor,
    lines: Sequence[Line],
    now: datetime,
    rng: random.Random,
    *,
    order_id: OrderId | None = None,
    payout_run_id: MerchantPayoutRunId | None = None,
) -> JournalEntry:
    """A balanced entry: at least two lines, summing to zero per currency.
    `effective_at` is when the money moved (a capture's time); `now` is when
    we record it. A line on a merchant's balance needs `order_id` or
    `payout_run_id`."""
    _require_utc("effective_at", effective_at)
    _require_utc("now", now)
    if len(lines) < 2:
        raise UnbalancedEntry(f"{idempotency_key}: needs at least two lines")
    totals: dict[Currency, int] = {}
    for line in lines:
        if line.amount.amount_minor == 0:
            raise UnbalancedEntry(f"{idempotency_key}: zero line on {line.account}")
        named = order_id is not None or payout_run_id is not None
        if isinstance(line.account, MerchantPayable) and not named:
            raise NothingNamed(idempotency_key)
        currency = line.amount.currency
        totals[currency] = totals.get(currency, 0) + line.amount.amount_minor
    for currency, total in totals.items():
        if total != 0:
            raise UnbalancedEntry(f"{idempotency_key}: {currency} is off by {total}")
    return JournalEntry(
        id=JournalEntryId(new_uuid7(now, rng)),
        idempotency_key=idempotency_key,
        description=description,
        effective_at=effective_at,
        recorded_at=now,
        actor=actor,
        order_id=order_id,
        payout_run_id=payout_run_id,
        lines=tuple(lines),
    )
