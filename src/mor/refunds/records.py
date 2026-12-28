"""The refund's closed sets, who bears one, and what a PSP's news does to it
(docs/design-refunds.md §3, §4). Pure: every (state, status) pair has an answer,
and a property checks it.

    requested ─▶ pending ─▶ succeeded ─(the money came back)─▶ failed
        │            └────▶ failed
        └─ no answer, not found ─▶ needs_person ─ news of it after all ─▶ any

Each try at the PSP stands on its own by this table, so its money is booked once
whatever became of the others. The refund's state is read from its tries.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal

from mor.psp.port import RefundStatus


class RefundReason(StrEnum):
    """Matches the `refund_reason` enum type."""

    WITHDRAWAL = "withdrawal"
    DEFECTIVE = "defective"
    NOT_AS_DESCRIBED = "not_as_described"
    CANCELLED = "cancelled"  # before pickup
    OUT_OF_STOCK = "out_of_stock"  # the merchant had it not, or did not answer
    LOST = "lost"  # by the carrier
    UNDELIVERABLE = "undeliverable"  # returned or destroyed
    SECOND_CAPTURE = "second_capture"  # money taken that makes no order


type OrderRefundReason = Literal[
    RefundReason.WITHDRAWAL,
    RefundReason.DEFECTIVE,
    RefundReason.NOT_AS_DESCRIBED,
    RefundReason.CANCELLED,
    RefundReason.OUT_OF_STOCK,
    RefundReason.LOST,
    RefundReason.UNDELIVERABLE,
]


class RefundBearer(StrEnum):
    """Matches the `refund_bearer` enum type."""

    MERCHANT = "merchant"
    OURS = "ours"


def bearer_of(reason: OrderRefundReason) -> RefundBearer:
    match reason:
        case (
            RefundReason.WITHDRAWAL
            | RefundReason.DEFECTIVE
            | RefundReason.NOT_AS_DESCRIBED
            | RefundReason.CANCELLED
            | RefundReason.OUT_OF_STOCK
            | RefundReason.UNDELIVERABLE
        ):
            return RefundBearer.MERCHANT
        case RefundReason.LOST:
            return RefundBearer.OURS


def never_sent(reason: OrderRefundReason) -> bool:
    """Of a whole order whose parcel no carrier takes: what we held for one goes back
    too (docs/design-refunds.md §5)."""
    match reason:
        case RefundReason.CANCELLED | RefundReason.OUT_OF_STOCK:
            return True
        case (
            RefundReason.WITHDRAWAL
            | RefundReason.DEFECTIVE
            | RefundReason.NOT_AS_DESCRIBED
            | RefundReason.LOST
            | RefundReason.UNDELIVERABLE
        ):
            return False


class RefundState(StrEnum):
    """Matches the `refund_state` enum type: a refund's, and each try's."""

    REQUESTED = "requested"
    PENDING = "pending"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    NEEDS_PERSON = "needs_person"


@dataclass(frozen=True)
class StaleNews:
    """The try is already past what the PSP says."""


def after_status(outcome: RefundState, status: RefundStatus) -> RefundState | StaleNews:
    match outcome:
        case RefundState.REQUESTED | RefundState.NEEDS_PERSON:
            match status:
                case RefundStatus.PENDING:
                    return RefundState.PENDING
                case RefundStatus.SUCCEEDED:
                    return RefundState.SUCCEEDED
                case RefundStatus.FAILED:
                    return RefundState.FAILED
        case RefundState.PENDING:
            match status:
                case RefundStatus.PENDING:
                    return StaleNews()
                case RefundStatus.SUCCEEDED:
                    return RefundState.SUCCEEDED
                case RefundStatus.FAILED:
                    return RefundState.FAILED
        case RefundState.SUCCEEDED:
            match status:
                case RefundStatus.FAILED:
                    return RefundState.FAILED  # the money came back
                case RefundStatus.PENDING | RefundStatus.SUCCEEDED:
                    return StaleNews()
        case RefundState.FAILED:
            return StaleNews()


def refund_state(outcomes: Sequence[RefundState]) -> RefundState:
    """Of the tries' outcomes, oldest first. A try that paid, or may still pay,
    counts before the newest: an old one's lost answer can turn up late."""
    if RefundState.SUCCEEDED in outcomes:
        return RefundState.SUCCEEDED
    if RefundState.PENDING in outcomes:
        return RefundState.PENDING
    return outcomes[-1]
