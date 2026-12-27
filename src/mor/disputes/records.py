"""The dispute's closed sets, and what an event does to one (docs/design-disputes.md
§2, §3). Pure: every (state, event) pair has an answer, and a property checks it.

    inquiry ─▶ needs_response ─▶ under_review ─▶ won | lost
       └▶ closed        └▶ accepted           won ◀─▶ lost (a later round)

Events come late, twice and out of order, and any may be the first. So a dispute's
state is `state_after` all of them, in the order the PSP says they happened.
"""

from collections.abc import Sequence
from enum import StrEnum

from mor.psp.port import DisputeEventKind, DisputeStatus


class DisputeBearer(StrEnum):
    """Matches the `dispute_bearer` enum type."""

    MERCHANT = "merchant"
    OURS = "ours"


class DisputeCause(StrEnum):
    """Matches the `dispute_cause` enum type: why a person says it was lost, which need
    not be what the buyer's bank said."""

    NOT_RECEIVED = "not_received"
    NOT_AS_DESCRIBED = "not_as_described"
    FRAUD = "fraud"
    UNRECOGNISED = "unrecognised"
    OTHER = "other"


class DisputeAnswerOutcome(StrEnum):
    """Matches the `dispute_answer_outcome` enum type: what became of an answer of
    ours."""

    ON_ITS_WAY = "on_its_way"
    TAKEN = "taken"
    REFUSED = "refused"
    NEEDS_PERSON = "needs_person"  # its answer was lost, and nothing says if it arrived


def merchant_caused(cause: DisputeCause) -> bool:
    match cause:
        case DisputeCause.NOT_RECEIVED | DisputeCause.NOT_AS_DESCRIBED:
            return True
        case DisputeCause.FRAUD | DisputeCause.UNRECOGNISED | DisputeCause.OTHER:
            return False


def _at_least(state: DisputeStatus | None, reached: DisputeStatus) -> DisputeStatus:
    """`reached` for one that is no dispute yet, as far as we heard."""
    match state:
        case None | DisputeStatus.INQUIRY | DisputeStatus.CLOSED:
            return reached
        case (
            DisputeStatus.NEEDS_RESPONSE
            | DisputeStatus.UNDER_REVIEW
            | DisputeStatus.WON
            | DisputeStatus.LOST
            | DisputeStatus.ACCEPTED
        ):
            return state


def after_event(state: DisputeStatus | None, kind: DisputeEventKind) -> DisputeStatus:
    """`state`: None before the first event. News of its money says that it is a
    dispute, and no more."""
    match kind:
        case DisputeEventKind.INQUIRY_OPENED:
            return DisputeStatus.INQUIRY if state is None else state
        case DisputeEventKind.INQUIRY_CLOSED:
            return _at_least(state, DisputeStatus.CLOSED)
        case (
            DisputeEventKind.OPENED
            | DisputeEventKind.FUNDS_TAKEN
            | DisputeEventKind.FUNDS_RETURNED
        ):
            return _at_least(state, DisputeStatus.NEEDS_RESPONSE)
        case DisputeEventKind.UNDER_REVIEW:
            if state == DisputeStatus.NEEDS_RESPONSE:
                return DisputeStatus.UNDER_REVIEW
            return _at_least(state, DisputeStatus.UNDER_REVIEW)
        case DisputeEventKind.WON:
            # What we accepted is over for good.
            if state == DisputeStatus.ACCEPTED:
                return state
            return DisputeStatus.WON
        case DisputeEventKind.LOST:
            if state == DisputeStatus.ACCEPTED:
                return state
            return DisputeStatus.LOST
        case DisputeEventKind.ACCEPTED:
            return DisputeStatus.ACCEPTED


def state_after(kinds: Sequence[DisputeEventKind]) -> DisputeStatus:
    """At least one, in the order they happened."""
    state: DisputeStatus | None = None
    for kind in kinds:
        state = after_event(state, kind)
    assert state is not None, "a dispute is made by an event"
    return state


def is_open(state: DisputeStatus) -> bool:
    """The PSP refunds nothing meanwhile. An inquiry is none yet: a full refund can
    settle it."""
    match state:
        case DisputeStatus.NEEDS_RESPONSE | DisputeStatus.UNDER_REVIEW:
            return True
        case (
            DisputeStatus.INQUIRY
            | DisputeStatus.WON
            | DisputeStatus.LOST
            | DisputeStatus.ACCEPTED
            | DisputeStatus.CLOSED
        ):
            return False


def is_over(state: DisputeStatus) -> bool:
    """For now: a later round may turn a result around."""
    match state:
        case (
            DisputeStatus.WON
            | DisputeStatus.LOST
            | DisputeStatus.ACCEPTED
            | DisputeStatus.CLOSED
        ):
            return True
        case (
            DisputeStatus.INQUIRY
            | DisputeStatus.NEEDS_RESPONSE
            | DisputeStatus.UNDER_REVIEW
        ):
            return False


def is_lost(state: DisputeStatus) -> bool:
    match state:
        case DisputeStatus.LOST | DisputeStatus.ACCEPTED:
            return True
        case (
            DisputeStatus.INQUIRY
            | DisputeStatus.NEEDS_RESPONSE
            | DisputeStatus.UNDER_REVIEW
            | DisputeStatus.WON
            | DisputeStatus.CLOSED
        ):
            return False
