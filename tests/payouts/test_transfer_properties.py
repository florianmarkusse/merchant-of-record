"""What a rail's news does to a transfer, whatever its order
(`mor.payouts.transfers`)."""

from hypothesis import given, strategies

from mor.payouts.records import PayoutState
from mor.payouts.transfers import (
    StaleNews,
    TransferState,
    after_status,
    is_sent,
    payout_state,
    split,
)
from mor.rails.port import TransferStatus


STATES = strategies.sampled_from(TransferState)
NEWS = strategies.lists(strategies.sampled_from(TransferStatus), max_size=8)
OVER = (TransferState.FAILED, TransferState.RETURNED)


def _after(state: TransferState, news: list[TransferStatus]) -> TransferState:
    for status in news:
        became = after_status(state, status)
        if not isinstance(became, StaleNews):
            state = became
    return state


@given(state=STATES, news=NEWS)
def test_news_told_again_changes_nothing(
    state: TransferState, news: list[TransferStatus]
) -> None:
    once = _after(state, news)
    if news:
        assert _after(once, news[-1:]) == once or once == TransferState.PAID


@given(state=STATES, news=NEWS)
def test_money_that_came_back_stays_back(
    state: TransferState, news: list[TransferStatus]
) -> None:
    """Of what the rail itself ended nothing is sent again."""
    if state in OVER:
        assert _after(state, news) == state


@given(order=strategies.permutations([TransferStatus.PAID, TransferStatus.RETURNED]))
def test_a_transfer_that_came_back_ends_so_in_either_order(
    order: list[TransferStatus],
) -> None:
    assert _after(TransferState.PENDING, order) == TransferState.RETURNED


@given(states=strategies.lists(STATES, min_size=1, max_size=6))
def test_a_payout_is_paid_only_when_all_of_it_is(states: list[TransferState]) -> None:
    became = payout_state(states)
    all_paid = all(state == TransferState.PAID for state in states)
    assert (became == PayoutState.PAID) == all_paid
    waits = (
        TransferState.REQUESTED,
        TransferState.PENDING,
        TransferState.NEEDS_PERSON,
    )
    assert (became == PayoutState.INSTRUCTED) == any(s in waits for s in states)
    if became in (PayoutState.FAILED, PayoutState.RETURNED):
        assert not all(is_sent(state) for state in states)


@given(
    amount=strategies.integers(min_value=1, max_value=10**12),
    most=strategies.none() | strategies.integers(min_value=10**9, max_value=10**12),
)
def test_a_split_loses_nothing(amount: int, most: int | None) -> None:
    parts = split(amount, most)
    assert sum(parts) == amount
    assert min(parts) > 0
    assert most is None or max(parts) <= most
    assert len(parts) == (1 if most is None else -(-amount // most))
