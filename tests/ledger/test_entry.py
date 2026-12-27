import random
import uuid
from datetime import UTC, datetime, timedelta, timezone

import pytest

from mor.audit import Actor, ActorKind
from mor.ids import ActorId, JournalKey, MerchantId, OrderId, PspAccountId
from mor.ledger.account import MerchantPayable, PspClearing, RevenueMorMargin
from mor.ledger.entry import (
    Line,
    NoOrderNamed,
    UnbalancedEntry,
    build_entry,
    credit,
    debit,
)
from mor.money.amount import Money
from mor.money.currency import Currency


NOW = datetime(2026, 11, 16, 9, 30, tzinfo=UTC)
SYSTEM = Actor(ActorKind.SYSTEM, ActorId("test"))
CLEARING = PspClearing(PspAccountId(uuid.UUID(int=1)))
MARGIN = RevenueMorMargin()


def _sgd(amount_minor: int) -> Money:
    return Money(amount_minor, Currency.SGD)


def test_debit_is_positive_and_credit_negative() -> None:
    assert debit(CLEARING, _sgd(500)).amount == _sgd(500)
    assert credit(MARGIN, _sgd(500)).amount == _sgd(-500)


def test_debit_or_credit_of_zero_or_negative_is_a_bug() -> None:
    for amount in [_sgd(0), _sgd(-1)]:
        with pytest.raises(UnbalancedEntry):
            debit(CLEARING, amount)
        with pytest.raises(UnbalancedEntry):
            credit(CLEARING, amount)


def test_each_balanced_entry_gets_an_id_of_its_own(rng: random.Random) -> None:
    lines = [debit(CLEARING, _sgd(500)), credit(MARGIN, _sgd(500))]
    first = build_entry(JournalKey("k1"), "test", NOW, SYSTEM, lines, NOW, rng)
    second = build_entry(JournalKey("k2"), "test", NOW, SYSTEM, lines, NOW, rng)
    assert first.id != second.id


def test_unbalanced_entry_is_a_bug(rng: random.Random) -> None:
    lines = [debit(CLEARING, _sgd(500)), credit(MARGIN, _sgd(499))]
    with pytest.raises(UnbalancedEntry, match="off by 1"):
        build_entry(JournalKey("k"), "test", NOW, SYSTEM, lines, NOW, rng)


def test_entry_must_balance_in_each_currency_separately(rng: random.Random) -> None:
    # Equal numbers in two currencies are not a balance.
    lines = [
        debit(CLEARING, _sgd(500)),
        credit(MARGIN, Money(500, Currency.MYR)),
    ]
    with pytest.raises(UnbalancedEntry):
        build_entry(JournalKey("k"), "test", NOW, SYSTEM, lines, NOW, rng)


def test_one_line_or_a_zero_line_is_a_bug(rng: random.Random) -> None:
    with pytest.raises(UnbalancedEntry):
        build_entry(
            JournalKey("k"), "test", NOW, SYSTEM, [debit(CLEARING, _sgd(1))], NOW, rng
        )
    zero = Line(MARGIN, _sgd(0))
    lines = [debit(CLEARING, _sgd(1)), credit(MARGIN, _sgd(1)), zero]
    with pytest.raises(UnbalancedEntry):
        build_entry(JournalKey("k"), "test", NOW, SYSTEM, lines, NOW, rng)


def test_naive_or_non_utc_timestamps_are_refused(rng: random.Random) -> None:
    lines = [debit(CLEARING, _sgd(500)), credit(MARGIN, _sgd(500))]
    naive = NOW.replace(tzinfo=None)
    bangkok = datetime(2026, 11, 16, 16, 30, tzinfo=timezone(timedelta(hours=7)))
    for moment in [naive, bangkok]:
        with pytest.raises(ValueError):
            build_entry(JournalKey("k"), "test", moment, SYSTEM, lines, NOW, rng)
        with pytest.raises(ValueError):
            build_entry(JournalKey("k"), "test", NOW, SYSTEM, lines, moment, rng)


def test_a_merchants_balance_changes_only_for_an_order(rng: random.Random) -> None:
    owed = MerchantPayable(MerchantId(uuid.UUID(int=2)))
    lines = [debit(CLEARING, _sgd(500)), credit(owed, _sgd(500))]
    with pytest.raises(NoOrderNamed):
        build_entry(JournalKey("k"), "test", NOW, SYSTEM, lines, NOW, rng)
    order_id = OrderId(uuid.UUID(int=3))
    entry = build_entry(
        JournalKey("k"), "test", NOW, SYSTEM, lines, NOW, rng, order_id=order_id
    )
    assert entry.order_id == order_id
