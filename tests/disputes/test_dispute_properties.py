"""A dispute's states and entries, without a database (docs/design-disputes.md §2,
§3)."""

import random
import uuid
from datetime import UTC, datetime, timedelta
from fractions import Fraction

from hypothesis import given, strategies

from mor.audit import Actor, ActorKind
from mor.disputes.entries import (
    MerchantLoss,
    conversion_fee_in,
    decision_entry,
    funds_entry,
    loss_entry,
    merchant_loss,
)
from mor.disputes.records import (
    after_event,
    is_lost,
    is_open,
    is_over,
    state_after,
)
from mor.disputes.store import DisputeNews, taken_net
from mor.ids import (
    ActorId,
    DisputeId,
    MerchantId,
    OrderId,
    PspAccountId,
    PspEventId,
)
from mor.ledger.entry import JournalEntry
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.psp.port import DisputeEventKind, DisputeReason, DisputeStatus
from mor.settlement.dispute_lines import Booked, line_standing


NOW = datetime(2027, 1, 1, tzinfo=UTC)
ACTOR = Actor(ActorKind.SYSTEM, ActorId("test"))
DISPUTE = DisputeId(uuid.UUID(int=1))
ACCOUNT = PspAccountId(uuid.UUID(int=2))
MERCHANT = MerchantId(uuid.UUID(int=3))
ORDER = OrderId(uuid.UUID(int=5))
KINDS = strategies.sampled_from(list(DisputeEventKind))
AMOUNTS = strategies.integers(min_value=1, max_value=10**12)
SMALL = strategies.integers(min_value=0, max_value=10**6)


def test_every_state_and_event_has_an_answer() -> None:
    for kind in DisputeEventKind:
        for state in (None, *DisputeStatus):
            answer = after_event(state, kind)
            # Said twice, it changes nothing more.
            assert after_event(answer, kind) == answer, (state, kind)
            if state == DisputeStatus.ACCEPTED:
                assert answer == state
            if state is not None and is_over(state) and is_open(answer):
                assert state == DisputeStatus.CLOSED, (state, kind)


def test_a_state_is_at_most_one_of_open_and_over() -> None:
    for state in DisputeStatus:
        assert not (is_open(state) and is_over(state))
        assert is_over(state) or not is_lost(state)


@given(strategies.lists(KINDS, min_size=1))
def test_the_newest_result_stands_whatever_came_before(
    kinds: list[DisputeEventKind],
) -> None:
    results: dict[DisputeEventKind, DisputeStatus | None] = {
        DisputeEventKind.WON: DisputeStatus.WON,
        DisputeEventKind.LOST: DisputeStatus.LOST,
    }
    expected: DisputeStatus | None = None
    for kind in kinds:
        if kind == DisputeEventKind.ACCEPTED:
            expected = DisputeStatus.ACCEPTED
            break
        expected = results.get(kind, expected)
    state = state_after(kinds)
    if expected is None:
        assert not is_lost(state)
        assert state != DisputeStatus.WON
    else:
        assert state == expected


def _balances(entry: JournalEntry) -> None:
    sums: dict[Currency, int] = {}
    for each in entry.lines:
        sums[each.amount.currency] = (
            sums.get(each.amount.currency, 0) + each.amount.amount_minor
        )
    assert entry.lines
    assert set(sums.values()) == {0}, entry


def _opposite(booked: JournalEntry, back: JournalEntry) -> None:
    assert booked.idempotency_key != back.idempotency_key
    left: dict[object, int] = {}
    for each in (*booked.lines, *back.lines):
        key = (each.account, each.amount.currency)
        left[key] = left.get(key, 0) + each.amount.amount_minor
    assert set(left.values()) == {0}


@given(AMOUNTS)
def test_the_money_s_entries_balance_and_undo_each_other(minor: int) -> None:
    amount = Money(minor, Currency.SGD)
    rng = random.Random(0)
    taken = funds_entry(
        DISPUTE, PspEventId("e1"), ACCOUNT, amount, "taken", NOW, ACTOR, NOW, rng
    )
    back = funds_entry(
        DISPUTE, PspEventId("e2"), ACCOUNT, amount, "returned", NOW, ACTOR, NOW, rng
    )
    lost = loss_entry(DISPUTE, 1, ACCOUNT, amount, "booked", NOW, ACTOR, NOW, rng)
    won = loss_entry(DISPUTE, 1, ACCOUNT, amount, "reversed", NOW, ACTOR, NOW, rng)
    for entry in (taken, back, lost, won):
        _balances(entry)
    _opposite(taken, back)
    _opposite(lost, won)


@given(
    lost=AMOUNTS,
    more=SMALL,
    fee=SMALL,
    collected=SMALL,
    given_back=SMALL,
    to=strategies.sampled_from([Currency.SGD, Currency.VND]),
    rate=strategies.fractions(
        min_value=Fraction(1, 1000), max_value=30_000, max_denominator=10**6
    ),
)
def test_what_the_merchant_bears_balances(
    lost: int,
    more: int,
    fee: int,
    collected: int,
    given_back: int,
    to: Currency,
    rate: Fraction,
) -> None:
    captured = lost + more
    back = min(given_back, collected)
    conversion = conversion_fee_in(lost, captured, min(collected, captured), back)
    assert 0 <= conversion <= collected - back or conversion == 0
    by_rate = Fraction(1) if to == Currency.SGD else rate
    borne: MerchantLoss = merchant_loss(
        Money(lost, Currency.SGD), fee, conversion, to, by_rate
    )
    if to == Currency.SGD:
        assert borne.merchant.amount_minor == lost + fee - conversion
    rng = random.Random(0)
    booked = decision_entry(
        DISPUTE, 1, borne, ACCOUNT, ORDER, MERCHANT, "booked", NOW, ACTOR, NOW, rng
    )
    undone = decision_entry(
        DISPUTE, 1, borne, ACCOUNT, ORDER, MERCHANT, "reversed", NOW, ACTOR, NOW, rng
    )
    _balances(booked)
    _balances(undone)
    _opposite(booked, undone)


def _moved(number: int, kind: DisputeEventKind, amount_minor: int) -> DisputeNews:
    return DisputeNews(
        vendor_event_id=PspEventId(f"e{number}"),
        kind=kind,
        amount_minor=amount_minor,
        reason=DisputeReason.FRAUD,
        vendor_reason="fraudulent",
        respond_by=NOW + timedelta(days=7),
        occurred_at=NOW,
        recorded_at=NOW,
    )


def test_a_line_is_of_a_move_that_no_line_was_booked_for() -> None:
    taken = DisputeEventKind.FUNDS_TAKEN
    events = [
        _moved(1, DisputeEventKind.OPENED, 700),
        _moved(2, taken, 700),
        _moved(3, DisputeEventKind.FUNDS_RETURNED, 700),
        _moved(4, taken, 700),
    ]
    assert taken_net(events) == 700
    amount = Fraction(700)
    assert line_standing([], taken, amount, Booked(0, 0)) == "wait"
    assert line_standing(events, taken, amount, Booked(1, 1)) == "book"
    assert line_standing(events, taken, amount, Booked(2, 2)) == "wait"
    assert line_standing(events, taken, Fraction(701), Booked(1, 0)) == "amount_differs"
    assert line_standing(events, taken, Fraction(1401, 2), Booked(0, 0)) == (
        "amount_differs"
    )
