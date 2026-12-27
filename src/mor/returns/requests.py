"""Asking for a return and deciding it (docs/design-refunds.md §8):

    may_return              what a page offers its buyer; `ask_return` decides again
    ask_return              the buyer, or staff for them, under the order's lock
    approve_claim, reject_claim   the merchant, or staff
    reopen_return           a person, once it closed
    refund_without_return   a person, where no label could be booked

    requested ─▶ approved ─▶ closed ─▶ approved
        └▶ rejected

A withdrawal inside its window is approved as it is made; a claim waits for the
merchant, and for staff once the merchant's time is over. What follows from each is in
`mor.returns.flow`. Locks go order, return, shipment. Nothing is written before a
refusal, and nothing here commits.
"""

import random
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from mor.audit import Actor, ActorKind
from mor.checkout.addresses import Address
from mor.checkout.sessions import read_address, session_by_id
from mor.config import Environment
from mor.db.connect import Connection
from mor.disputes.store import RefundBlocker
from mor.ids import ActorId, MerchantReturnChoiceId, ReturnRequestId
from mor.markets.store import load_in_force, read_market
from mor.merchants.return_settings import choice_in_force, read_choice
from mor.messaging.facts import (
    Fact,
    ReturnApprovedV1,
    ReturnCloseDueV1,
    ReturnRefundDueV1,
    ReturnRejectedV1,
    ReturnReopenedV1,
    ReturnRequestedV1,
)
from mor.messaging.store import append_fact
from mor.orders.store import LockedOrder, Order, lock_order
from mor.quote.returning import counts_placeholders, return_services
from mor.refunds.records import RefundReason
from mor.refunds.requests import (
    NotRefundable,
    RefundMade,
    RefundUnits,
    request_refund,
    units_left,
)
from mor.returns.records import (
    LockedReturn,
    ReturnReason,
    ReturnRequest,
    ReturnState,
    ReturnUnits,
)
from mor.returns.store import (
    NewReturn,
    gives_parts_back,
    insert_return,
    is_refunded,
    lock_return,
    order_of_return,
    order_returns,
    return_units,
    set_decided,
    set_open_until,
    units_in_open_returns,
)
from mor.shipments.cancellations import read_cancellation
from mor.shipments.polling import poll_from_now
from mor.shipments.records import (
    BookingState,
    CancellationState,
    LockedShipment,
    Shipment,
    TrackingStatus,
)
from mor.shipments.store import lock_return_shipment, lock_shipment, order_shipment


# Of a withdrawal inside its window: nobody has to judge it.
APPROVER = Actor(ActorKind.SYSTEM, ActorId("return_withdrawal"))

ANSWER_WITHIN = timedelta(days=3)  # the merchant's time to judge a claim
REFUND_AFTER = timedelta(days=14)  # once asked, if the carrier has the parcel
SEND_WITHIN = timedelta(days=30)  # of the label


@dataclass(frozen=True)
class OrderAndReturn:
    order: LockedOrder
    held: LockedReturn


async def lock_with_order(
    conn: Connection, return_id: ReturnRequestId
) -> OrderAndReturn:
    """The order's lock, then the return's. The caller has the id from a fact, or
    read the return."""
    order = await lock_order(conn, await order_of_return(conn, return_id))
    assert order is not None, return_id  # the return's foreign key
    return OrderAndReturn(order, await lock_return(conn, return_id))


# --- asking -------------------------------------------------------------------


@dataclass(frozen=True)
class ReturnAsked:
    return_id: ReturnRequestId


@dataclass(frozen=True)
class AskedBefore:
    """A form sent twice: the return it made."""

    made: ReturnRequest


type NotReturnableReason = Literal[
    "number_ahead",  # not the number the order's next return would get
    "no_units",
    "unknown_line",
    "more_than_left",  # refunded, or in another open return
    "whole_only",  # the PSP gives no parts back
    "not_sent",  # it can still be cancelled, or was
    "not_with_buyer",  # lost, brought back or destroyed: a person refunds it
    "not_delivered",  # a claim is about goods the buyer has seen
    "not_explained",
    "window_closed",
]


@dataclass(frozen=True)
class NotReturnable:
    reason: NotReturnableReason


def _by_line(units: Sequence[ReturnUnits | RefundUnits]) -> dict[int, int]:
    summed: dict[int, int] = {}
    for part in units:
        summed[part.line] = summed.get(part.line, 0) + part.quantity
    return summed


async def _units_free(conn: Connection, order: Order) -> dict[int, int]:
    """Each line's units not refunded and in no open return, where there are any."""
    free = _by_line(await units_left(conn, order))
    for line, quantity in _by_line(await units_in_open_returns(conn, order.id)).items():
        if line in free:
            free[line] = max(free[line] - quantity, 0)
    return free


async def _units_refused(
    conn: Connection, order: LockedOrder, asked: dict[int, int], line_count: int
) -> NotReturnableReason | None:
    if not asked:
        return "no_units"
    free = await _units_free(conn, order)
    for line, quantity in asked.items():
        if not 0 <= line < line_count:
            return "unknown_line"
        if quantity > free.get(line, 0):
            return "more_than_left"
    if not await gives_parts_back(conn, order.id):
        left = _by_line(await units_left(conn, order))
        if asked != left:
            return "whole_only"
    return None


async def _parcel_refuses(
    conn: Connection, shipment: Shipment, reason: ReturnReason, now: datetime
) -> NotReturnableReason | None:
    """By where the parcel to the buyer is: a step that decides holds its lock."""
    asked = await read_cancellation(conn, shipment.id)
    too_late = asked is not None and asked.state == CancellationState.TOO_LATE
    if shipment.booking_state != BookingState.LABELLED:
        return "not_sent"
    if shipment.tracking_status == TrackingStatus.NONE and not too_late:
        return "not_sent"
    if shipment.tracking_status in (
        TrackingStatus.LOST,
        TrackingStatus.RETURNED,
        TrackingStatus.DESTROYED,
    ):
        return "not_with_buyer"
    match reason:
        case RefundReason.WITHDRAWAL:
            ends_at = shipment.return_window_ends_at  # none: not delivered yet
            return None if ends_at is None or now < ends_at else "window_closed"
        case RefundReason.DEFECTIVE | RefundReason.NOT_AS_DESCRIBED:
            if shipment.tracking_status != TrackingStatus.DELIVERED:
                return "not_delivered"
            return None


@dataclass(frozen=True)
class MayReturn:
    free: tuple[ReturnUnits, ...]  # by line, those with any
    whole_only: bool  # all of them or none: the PSP gives no parts back


async def may_return(
    conn: Connection, order: Order, reason: ReturnReason, now: datetime
) -> MayReturn | NotReturnable:
    """What the buyer may ask for as it stands now, for the pages: nothing is held."""
    shipment = await order_shipment(conn, order.id)
    if shipment is None:
        return NotReturnable("not_sent")  # paid a moment ago
    refused = await _parcel_refuses(conn, shipment, reason, now)
    if refused is not None:
        return NotReturnable(refused)
    left = await _units_free(conn, order)
    free: list[ReturnUnits] = []
    for line in sorted(left):
        if left[line] > 0:
            free.append(ReturnUnits(line, left[line]))
    if not free:
        return NotReturnable("more_than_left")
    return MayReturn(tuple(free), not await gives_parts_back(conn, order.id))


async def _goes_to(
    conn: Connection, choice_id: MerchantReturnChoiceId | None
) -> Address | None:
    if choice_id is None:
        return None
    wanted = await read_choice(conn, choice_id)
    return wanted if isinstance(wanted, Address) else None


async def ask_return(
    conn: Connection,
    order: LockedOrder,
    number: int,
    reason: ReturnReason,
    explanation: str,
    units: Sequence[ReturnUnits],
    environment: Environment,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> ReturnAsked | AskedBefore | NotReturnable:
    """`number`: what the order's next return would be called when the form was shown.
    What the merchant wants done with the goods is copied as it is now, and never
    decides whether the buyer may return them."""
    before = await order_returns(conn, order.id)
    for made in before:
        if made.number == number:
            return AskedBefore(made)
    if number != len(before) + 1:
        return NotReturnable("number_ahead")
    said = explanation.strip()
    for wanted in units:
        if wanted.quantity < 1:
            return NotReturnable("no_units")
    asked = _by_line(units)
    session = await session_by_id(conn, order.session_id)
    assert session is not None, order.id  # the order's foreign key
    refused = await _units_refused(conn, order, asked, len(session.lines))
    if refused is not None:
        return NotReturnable(refused)
    outbound = await order_shipment(conn, order.id)
    if outbound is None:
        return NotReturnable("not_sent")  # paid a moment ago
    shipment = await lock_shipment(conn, outbound.id)
    refused = await _parcel_refuses(conn, shipment, reason, now)
    if refused is not None:
        return NotReturnable(refused)
    if reason != RefundReason.WITHDRAWAL and not said:
        return NotReturnable("not_explained")

    in_force = await load_in_force(conn)
    assert in_force is not None, order.id  # the order was quoted from a load
    buyer = await read_address(conn, order.address_id)
    assert buyer is not None, order.id  # the order's foreign key
    choice_id = await choice_in_force(conn, order.merchant_id, buyer.country)
    goes_to = await _goes_to(conn, choice_id)
    goes_back = False
    if goes_to is not None:
        services = return_services(
            await read_market(conn, in_force.load_id),
            buyer.country,
            goes_to.country,
            counts_placeholders(environment),
        )
        goes_back = bool(services)
    by_itself = reason == RefundReason.WITHDRAWAL
    sorted_units: list[ReturnUnits] = []
    for line in sorted(asked):
        sorted_units.append(ReturnUnits(line, asked[line]))
    return_id = await insert_return(
        conn,
        NewReturn(
            order_id=order.id,
            number=number,
            reason=reason,
            explanation=said,
            market_load_id=in_force.load_id,
            choice_id=choice_id,
            goes_back=goes_back,
            answer_due_at=None if by_itself else now + ANSWER_WITHIN,
            asked_by=actor,
            decided_by=APPROVER if by_itself else None,
        ),
        sorted_units,
        now,
        rng,
    )
    requested = ReturnRequestedV1(return_id=return_id, order_id=order.id)
    await append_fact(conn, requested, actor, now, rng)
    if by_itself:
        held = await lock_return(conn, return_id)
        await _approved(conn, held, APPROVER, now, rng)
    return ReturnAsked(return_id)


async def _approved(
    conn: Connection,
    held: LockedReturn,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> None:
    """The facts of an approval. The buyer's wait counts from the request, however
    long the claim was judged."""
    approved = ReturnApprovedV1(return_id=held.id, order_id=held.order_id)
    await append_fact(conn, approved, actor, now, rng)
    if held.goes_back:
        due = ReturnRefundDueV1(return_id=held.id, order_id=held.order_id)
        await append_fact(
            conn,
            due,
            actor,
            now,
            rng,
            deliver_at=max(now, held.requested_at + REFUND_AFTER),
        )


# --- a claim, judged -------------------------------------------------------------


@dataclass(frozen=True)
class ClaimDecided:
    pass


type NotDecidedReason = Literal[
    "decided_before",
    "staff_decide",  # the merchant's time to answer is over
    "refunded",  # nothing of it is left to give back
    "reason_missing",
]


@dataclass(frozen=True)
class ClaimNotDecided:
    reason: NotDecidedReason


def _not_open(
    held: LockedReturn, actor: Actor, now: datetime
) -> NotDecidedReason | None:
    if held.state != ReturnState.REQUESTED:
        return "decided_before"
    assert held.answer_due_at is not None, held.id  # only a claim is `requested`
    match actor.kind:
        case ActorKind.MERCHANT_API_KEY | ActorKind.MERCHANT_SHOP:
            return "staff_decide" if now >= held.answer_due_at else None
        case ActorKind.STAFF:
            return None
        case ActorKind.SYSTEM | ActorKind.BUYER:
            raise AssertionError(f"{actor.kind} judges no claim")


async def _units_to_refund(
    conn: Connection, order: LockedOrder, held: LockedReturn
) -> list[RefundUnits]:
    """The return's units, but for those refunded since."""
    left = _by_line(await units_left(conn, order))
    owed: list[RefundUnits] = []
    for part in await return_units(conn, held.id):
        quantity = min(part.quantity, left.get(part.line, 0))
        if quantity > 0:
            owed.append(RefundUnits(part.line, quantity))
    return owed


async def approve_claim(
    conn: Connection,
    return_id: ReturnRequestId,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> ClaimDecided | ClaimNotDecided:
    locked = await lock_with_order(conn, return_id)
    refused = _not_open(locked.held, actor, now)
    if refused is not None:
        return ClaimNotDecided(refused)
    if not await _units_to_refund(conn, locked.order, locked.held):
        return ClaimNotDecided("refunded")
    await set_decided(conn, locked.held, None, actor, now)
    await _approved(conn, locked.held, actor, now, rng)
    return ClaimDecided()


async def reject_claim(
    conn: Connection,
    return_id: ReturnRequestId,
    because: str,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> ClaimDecided | ClaimNotDecided:
    """`because` is what the buyer reads."""
    locked = await lock_with_order(conn, return_id)
    refused = _not_open(locked.held, actor, now)
    if refused is not None:
        return ClaimNotDecided(refused)
    said = because.strip()
    if not said:
        return ClaimNotDecided("reason_missing")
    await set_decided(conn, locked.held, said, actor, now)
    rejected = ReturnRejectedV1(return_id=return_id, order_id=locked.order.id)
    await append_fact(conn, rejected, actor, now, rng)
    return ClaimDecided()


# --- giving the money back ----------------------------------------------------------


@dataclass(frozen=True)
class HeldUp:
    """By a dispute of the payment. `mor.disputes.resuming` asks again once an open one
    ends."""

    reason: RefundBlocker


async def refund_units(
    conn: Connection,
    order: LockedOrder,
    held: LockedReturn,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> RefundMade | HeldUp | None:
    """The return's units not refunded since. None: nothing is left to give back.
    Once: the caller read under the return's lock that it is not refunded."""
    owed = await _units_to_refund(conn, order, held)
    if not owed:
        return None
    made = await request_refund(
        conn, order, held.reason, owed, actor, now, rng, return_id=held.id
    )
    match made:
        case RefundMade():
            return made
        case NotRefundable(reason=reason):
            # The units are there, and all that is left where the PSP gives no parts
            # back: that was asked for, and a refund since would have taken all.
            if reason in ("disputed", "taken_by_dispute"):
                return HeldUp(reason)
            assert reason == "no_amount", (held.id, reason)
            return None


# --- a person -------------------------------------------------------------------


@dataclass(frozen=True)
class ReturnReopened:
    closes_at: datetime


@dataclass(frozen=True)
class NotReopened:
    """`units_gone`: refunded, or in another return, since it closed."""

    reason: Literal["not_closed", "units_gone"]


async def reopen_return(
    conn: Connection,
    return_id: ReturnRequestId,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> ReturnReopened | NotReopened:
    """For as long again. A parcel scanned since it closed counts from now on, so its
    buyer is refunded."""
    locked = await lock_with_order(conn, return_id)
    held = locked.held
    if held.state != ReturnState.CLOSED:
        return NotReopened("not_closed")
    free = await _units_free(conn, locked.order)
    for part in await return_units(conn, held.id):
        if part.quantity > free.get(part.line, 0):
            return NotReopened("units_gone")
    closes_at = now + SEND_WITHIN
    await set_open_until(conn, held, closes_at)
    shipment = await lock_return_shipment(conn, held.id)
    assert shipment is not None, held.id  # it closes only after its label
    await poll_from_now(conn, shipment, actor, now, rng)
    reopened = ReturnReopenedV1(return_id=held.id, order_id=held.order_id)
    await append_fact(conn, reopened, actor, now, rng)
    await schedule_close(conn, held, closes_at, actor, now, rng)
    return ReturnReopened(closes_at)


async def schedule_close(
    conn: Connection,
    held: LockedReturn,
    closes_at: datetime,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> None:
    due: Fact = ReturnCloseDueV1(return_id=held.id, order_id=held.order_id)
    await append_fact(conn, due, actor, now, rng, deliver_at=closes_at)


@dataclass(frozen=True)
class NotRefundedWithout:
    """`has_label`: it has one, or may get one yet, so the buyer can send it."""

    reason: Literal["not_approved", "refunded", "has_label"] | RefundBlocker


def _no_label_came(shipment: LockedShipment | None) -> bool:
    if shipment is None:
        return False  # approved a moment ago
    match shipment.booking_state:
        case BookingState.LABEL_FAILED | BookingState.NEEDS_PERSON:
            return True
        case (
            BookingState.BOOKING
            | BookingState.DEDUPLICATING
            | BookingState.LABELLED
            | BookingState.CANCELLING
            | BookingState.CANCELLED
        ):
            return False


async def refund_without_return(
    conn: Connection,
    return_id: ReturnRequestId,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> RefundMade | NotRefundedWithout:
    """The buyer keeps the goods, as no label could be booked. Its shipment is booked
    no more (`mor.shipments.flow.book_again`), which reads the refund under the
    shipment's lock."""
    locked = await lock_with_order(conn, return_id)
    held = locked.held
    if held.state != ReturnState.APPROVED or not held.goes_back:
        return NotRefundedWithout("not_approved")
    if await is_refunded(conn, held.id):
        return NotRefundedWithout("refunded")
    if not _no_label_came(await lock_return_shipment(conn, held.id)):
        return NotRefundedWithout("has_label")
    made = await refund_units(conn, locked.order, held, actor, now, rng)
    match made:
        case RefundMade():
            return made
        case HeldUp(reason=reason):
            return NotRefundedWithout(reason)
        case None:
            return NotRefundedWithout("refunded")
