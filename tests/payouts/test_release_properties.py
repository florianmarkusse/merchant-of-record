"""When an order's money may be paid out, and what of a balance is payable
(docs/design-payouts.md §1, §2). Pure."""

import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from hypothesis import given, strategies

from mor.ids import OrderId
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.payouts.balance import OrderOwed, sum_balances
from mor.payouts.release import (
    Held,
    HoldReason,
    OrderFacts,
    ParcelFacts,
    Releasable,
    Release,
    release_of,
)
from mor.shipments.records import BookingState, PollingState, TrackingStatus


NOW = datetime(2027, 2, 1, 0, 0, tzinfo=UTC)
ARRIVED = ParcelFacts(
    booking_state=BookingState.LABELLED,
    tracking_status=TrackingStatus.DELIVERED,
    return_window_ends_at=NOW,
    polling_state=PollingState.OVER,
)
DONE = OrderFacts(
    parcel=ARRIVED,
    will_not_be_sent=False,
    refunded_as_cancelled=False,
    refunded_as_undelivered=False,
    return_undecided=False,
    return_unrefunded=False,
    dispute_open=False,
    loss_undecided=False,
    loss_decided=False,
    settled=True,
    in_bank=True,
)


def _with(
    status: TrackingStatus, booking: BookingState = BookingState.LABELLED
) -> OrderFacts:
    parcel = replace(
        ARRIVED,
        booking_state=booking,
        tracking_status=status,
        return_window_ends_at=(
            ARRIVED.return_window_ends_at
            if status == TrackingStatus.DELIVERED
            else None
        ),
    )
    return replace(DONE, parcel=parcel)


def test_an_order_is_payable_from_the_moment_its_return_window_closes() -> None:
    assert release_of(DONE, NOW) == Releasable()
    just_before = NOW - timedelta(microseconds=1)
    assert release_of(DONE, just_before) == Held(("return_window_open",))


@pytest.mark.parametrize(
    ("facts", "reason"),
    [
        (replace(DONE, parcel=None), "not_sent"),
        (
            replace(DONE, parcel=None, will_not_be_sent=True),
            "cancelled_not_refunded",
        ),
        (_with(TrackingStatus.NONE), "not_sent"),
        (_with(TrackingStatus.NONE, BookingState.LABEL_FAILED), "not_sent"),
        (_with(TrackingStatus.NONE, BookingState.CANCELLING), "not_sent"),
        (_with(TrackingStatus.PICKED_UP), "on_its_way"),
        (_with(TrackingStatus.HELD_AT_CUSTOMS), "on_its_way"),
        (_with(TrackingStatus.RETURNING), "on_its_way"),
        (_with(TrackingStatus.LOST), "undelivered_not_refunded"),
        (_with(TrackingStatus.RETURNED), "undelivered_not_refunded"),
        (_with(TrackingStatus.DESTROYED), "undelivered_not_refunded"),
        (
            _with(TrackingStatus.NONE, BookingState.CANCELLED),
            "cancelled_not_refunded",
        ),
        (
            replace(DONE, parcel=replace(ARRIVED, polling_state=PollingState.POLLING)),
            "delivery_still_checked",
        ),
        (
            replace(DONE, parcel=replace(ARRIVED, polling_state=PollingState.STOPPED)),
            "delivery_still_checked",
        ),
        (replace(DONE, return_undecided=True), "return_open"),
        (replace(DONE, return_unrefunded=True), "return_open"),
        (replace(DONE, dispute_open=True), "dispute_open"),
        (replace(DONE, loss_undecided=True), "loss_undecided"),
        (replace(DONE, settled=False, in_bank=False), "not_settled"),
        (replace(DONE, in_bank=False), "not_in_bank"),
    ],
)
def test_each_thing_still_open_holds_an_order_by_itself(
    facts: OrderFacts, reason: HoldReason
) -> None:
    assert release_of(facts, NOW) == Held((reason,))


@pytest.mark.parametrize(
    "facts",
    [
        replace(
            _with(TrackingStatus.NONE, BookingState.CANCELLED),
            refunded_as_cancelled=True,
        ),
        replace(DONE, parcel=None, will_not_be_sent=True, refunded_as_cancelled=True),
        replace(_with(TrackingStatus.LOST), refunded_as_undelivered=True),
        replace(_with(TrackingStatus.DESTROYED), refunded_as_undelivered=True),
        # The dispute took what a refund would have: none will follow.
        replace(_with(TrackingStatus.LOST), loss_decided=True),
        replace(DONE, return_unrefunded=True, loss_decided=True),
    ],
)
def test_an_order_that_ended_otherwise_is_payable_too(facts: OrderFacts) -> None:
    assert release_of(facts, NOW) == Releasable()


def test_every_reason_is_named_at_once() -> None:
    facts = replace(_with(TrackingStatus.IN_TRANSIT), dispute_open=True, settled=False)
    assert release_of(facts, NOW) == Held(("on_its_way", "dispute_open", "not_settled"))


_releases: strategies.SearchStrategy[Release] = strategies.sampled_from(
    [Releasable(), Held(("return_open",))]
)
_amounts = strategies.lists(
    strategies.builds(
        Money,
        strategies.integers(-(10**12), 10**12),
        strategies.sampled_from([Currency.VND, Currency.USD]),
    ),
    min_size=1,
    max_size=2,
    unique_by=lambda amount: amount.currency,
)


@strategies.composite
def _orders(draw: strategies.DrawFn) -> OrderOwed:
    return OrderOwed(
        order_id=OrderId(uuid.UUID(int=draw(strategies.integers(1, 10**6)))),
        shipment_id=None,
        paid_at=NOW,
        owed=tuple(draw(_amounts)),
        release=draw(_releases),
    )


@given(
    strategies.lists(_orders(), max_size=8),
    strategies.lists(
        strategies.builds(
            Money,
            strategies.integers(-10_000, 10_000),
            strategies.sampled_from([Currency.SGD, Currency.VND]),
        ),
        max_size=3,
    ),
)
def test_payable_is_what_is_released_less_every_debt(
    orders: list[OrderOwed], rest: list[Money]
) -> None:
    released: dict[Currency, int] = {}
    owed: dict[Currency, int] = {}
    for amount in rest:  # payable in full, or a debt
        currency = amount.currency
        owed[currency] = owed.get(currency, 0) + amount.amount_minor
        released[currency] = released.get(currency, 0) + amount.amount_minor
    for order in orders:
        for amount in order.owed:
            currency = amount.currency
            minor = amount.amount_minor
            owed[currency] = owed.get(currency, 0) + minor
            counts = order.release == Releasable() or minor < 0
            released[currency] = released.get(currency, 0) + (minor if counts else 0)
    balances = sum_balances(orders, rest)
    assert {each.currency for each in balances} == set(owed)
    for each in balances:
        assert each.owed_minor == owed[each.currency]
        assert each.payable_minor == released[each.currency]
        assert each.payable_minor <= each.owed_minor
