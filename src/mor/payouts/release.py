"""Whether a merchant may be paid for an order yet (docs/design-payouts.md §1). Pure:
the payout run, the staff page and the merchant's API ask the same function, so what a
merchant is told is what the run does.

An order is releasable once nothing we know of can still take its money back: its
parcel's story is over, no return or dispute is open, and the buyer's money is in our
bank. What comes after that is a deduction like any other.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from mor.shipments.records import BookingState, PollingState, TrackingStatus


type HoldReason = Literal[
    "not_sent",
    "on_its_way",
    "return_window_open",
    "delivery_still_checked",  # a polled carrier's last look is to come
    "cancelled_not_refunded",
    "undelivered_not_refunded",  # lost, brought back or destroyed: a person refunds it
    "return_open",
    "dispute_open",
    "loss_undecided",  # a lost dispute nobody was named to bear
    "not_settled",  # by the PSP
    "not_in_bank",  # settled, and its payout to us not seen by our bank
]


@dataclass(frozen=True, kw_only=True)
class ParcelFacts:
    """Of the parcel to the buyer, never of a return's."""

    booking_state: BookingState
    tracking_status: TrackingStatus
    return_window_ends_at: datetime | None
    polling_state: PollingState


@dataclass(frozen=True, kw_only=True)
class OrderFacts:
    parcel: ParcelFacts | None  # none: not made yet, or never
    will_not_be_sent: bool  # its merchant did not confirm it, or its buyer cancelled
    refunded_as_cancelled: bool  # or as out of stock
    refunded_as_undelivered: bool
    return_undecided: bool  # a claim nobody judged
    return_unrefunded: bool  # one approved whose buyer is not refunded
    dispute_open: bool
    loss_undecided: bool
    loss_decided: bool
    settled: bool
    in_bank: bool


@dataclass(frozen=True)
class Releasable:
    pass


@dataclass(frozen=True)
class Held:
    reasons: tuple[HoldReason, ...]  # at least one


type Release = Releasable | Held


def _undelivered(facts: OrderFacts) -> HoldReason | None:
    """A lost dispute took what a refund would have given back, so no refund follows
    it: who bears it was decided there."""
    if facts.refunded_as_undelivered or facts.loss_decided:
        return None
    return "undelivered_not_refunded"


def _parcel(facts: OrderFacts, now: datetime) -> HoldReason | None:
    if facts.will_not_be_sent:
        return None if facts.refunded_as_cancelled else "cancelled_not_refunded"
    parcel = facts.parcel
    if parcel is None:
        return "not_sent"
    match parcel.booking_state:
        case (
            BookingState.BOOKING
            | BookingState.DEDUPLICATING
            | BookingState.LABEL_FAILED
            | BookingState.NEEDS_PERSON
            | BookingState.CANCELLING
        ):
            return "not_sent"
        case BookingState.CANCELLED:
            return None if facts.refunded_as_cancelled else "cancelled_not_refunded"
        case BookingState.LABELLED:
            pass
    match parcel.tracking_status:
        case TrackingStatus.NONE:
            return "not_sent"
        case (
            TrackingStatus.PICKED_UP
            | TrackingStatus.IN_TRANSIT
            | TrackingStatus.HELD_AT_CUSTOMS
            | TrackingStatus.RETURNING
        ):
            return "on_its_way"
        case TrackingStatus.LOST | TrackingStatus.RETURNED | TrackingStatus.DESTROYED:
            return _undelivered(facts)
        case TrackingStatus.DELIVERED:
            # `shipment_return_window_check`: a standing delivery has its window.
            assert parcel.return_window_ends_at is not None
            if now < parcel.return_window_ends_at:
                return "return_window_open"
    match parcel.polling_state:
        case PollingState.POLLING | PollingState.STOPPED:
            return "delivery_still_checked"
        case PollingState.OVER | PollingState.NOT_POLLED:
            return None


def release_of(facts: OrderFacts, now: datetime) -> Release:
    """With every reason, so that nobody clears one to find the next."""
    reasons: list[HoldReason] = []
    of_parcel = _parcel(facts, now)
    if of_parcel is not None:
        reasons.append(of_parcel)
    # After a decided loss nothing is left to refund a return from.
    unrefunded = facts.return_unrefunded and not facts.loss_decided
    if facts.return_undecided or unrefunded:
        reasons.append("return_open")
    if facts.dispute_open:
        reasons.append("dispute_open")
    if facts.loss_undecided:
        reasons.append("loss_undecided")
    if not facts.settled:
        reasons.append("not_settled")
    elif not facts.in_bank:
        reasons.append("not_in_bank")
    if reasons:
        return Held(tuple(reasons))
    return Releasable()
