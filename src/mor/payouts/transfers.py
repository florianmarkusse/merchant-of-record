"""What a rail's news does to one transfer of a payout, where its money then is, and
what the payout is by all its transfers (docs/design-payouts.md §6, §9). Pure.

    requested ─▶ pending ─▶ paid ─▶ returned
        │            └────▶ failed
        └─ no answer, not found ─▶ needs_person ─ a person: it never left ─▶ given_up

News of one that needs a person, or that a person gave up, still counts: the rail knows
better than we do.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum

from mor.payouts.records import PayoutState
from mor.rails.port import TransferStatus


class TransferState(StrEnum):
    """Matches the `payout_transfer_state` enum type."""

    REQUESTED = "requested"
    PENDING = "pending"
    PAID = "paid"
    FAILED = "failed"
    RETURNED = "returned"
    NEEDS_PERSON = "needs_person"
    GIVEN_UP = "given_up"


@dataclass(frozen=True)
class StaleNews:
    """The transfer is already past what the rail says."""


def after_status(
    state: TransferState, status: TransferStatus
) -> TransferState | StaleNews:
    match state:
        case (
            TransferState.REQUESTED
            | TransferState.NEEDS_PERSON
            | TransferState.GIVEN_UP
        ):
            match status:
                case TransferStatus.PENDING:
                    return TransferState.PENDING
                case TransferStatus.PAID:
                    return TransferState.PAID
                case TransferStatus.FAILED:
                    return TransferState.FAILED
                case TransferStatus.RETURNED:
                    return TransferState.RETURNED
        case TransferState.PENDING:
            match status:
                case TransferStatus.PENDING:
                    return StaleNews()
                case TransferStatus.PAID:
                    return TransferState.PAID
                case TransferStatus.FAILED:
                    return TransferState.FAILED
                case TransferStatus.RETURNED:
                    return TransferState.RETURNED
        case TransferState.PAID:
            match status:
                case TransferStatus.PENDING | TransferStatus.PAID:
                    return StaleNews()
                case TransferStatus.FAILED | TransferStatus.RETURNED:
                    return TransferState.RETURNED  # either way the money came back
        case TransferState.FAILED | TransferState.RETURNED:
            return StaleNews()


def is_sent(state: TransferState) -> bool:
    """Whether its money counts as sent, or is the merchant's balance again. One that
    waits for a person may have left, so it counts as sent."""
    match state:
        case (
            TransferState.REQUESTED
            | TransferState.PENDING
            | TransferState.PAID
            | TransferState.NEEDS_PERSON
        ):
            return True
        case TransferState.FAILED | TransferState.RETURNED | TransferState.GIVEN_UP:
            return False


def can_look_again(state: TransferState) -> bool:
    """Whether a person may have the rail asked for it once more: one in doubt or that
    takes long, and one paid, as its money can still come back. One not answered yet is
    asked for by its own fact."""
    match state:
        case TransferState.PENDING | TransferState.PAID | TransferState.NEEDS_PERSON:
            return True
        case (
            TransferState.REQUESTED
            | TransferState.FAILED
            | TransferState.RETURNED
            | TransferState.GIVEN_UP
        ):
            return False


def payout_state(states: Sequence[TransferState]) -> PayoutState:
    """Of an approved payout, which has at least one transfer. It has ended once all of
    them have, and is paid only if all are."""
    failed = False
    returned = False
    for state in states:
        match state:
            case (
                TransferState.REQUESTED
                | TransferState.PENDING
                | TransferState.NEEDS_PERSON
            ):
                return PayoutState.INSTRUCTED
            case TransferState.FAILED | TransferState.GIVEN_UP:
                failed = True
            case TransferState.RETURNED:
                returned = True
            case TransferState.PAID:
                pass
    if failed:
        return PayoutState.FAILED
    if returned:
        return PayoutState.RETURNED
    return PayoutState.PAID


def split(amount_minor: int, most_minor: int | None) -> tuple[int, ...]:
    """The transfers that carry an amount, none above `most_minor`."""
    if most_minor is None:
        return (amount_minor,)
    parts: list[int] = []
    left = amount_minor
    while left > 0:
        part = min(left, most_minor)
        parts.append(part)
        left -= part
    return tuple(parts)
