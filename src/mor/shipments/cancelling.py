"""Cancelling an order before the carrier has it (docs/design-refunds.md §7). The
label is cancelled first, and only then is anything refunded
(`mor.refunds.requests.refund_cancelled`).

    ask_cancel      the merchant, the buyer or staff, under the shipment's lock
    carrier_cancel ← shipment_cancel_wanted (effect): the carrier's call
    confirm_cancelled, carrier_has_it   a person, where the carrier has no call or
                                        its answer could not be read

    labelled ──asked──▶ cancelling ──┬─▶ cancelled ─▶ refund
    booking ──asked, its label came──┘   │
        │                                └─▶ labelled again: the carrier has it
        └─ asked, and no label is made ──▶ cancelled

A booking goes on while its answer is out, so its state says so still: what the
answer brings is cancelled then (`mor.shipments.flow`). The carrier's word decides:
its answer, or a scan it already sent. That we have heard of no scan proves nothing.
"""

import random
from dataclasses import dataclass
from datetime import datetime

import httpx2
from messaging_kit.outcome import Applied, Done, NoCall, RetryLater, Stale

from mor.audit import Actor, ActorKind
from mor.carriers import registry
from mor.carriers.accounts import read_carrier_account
from mor.carriers.port import Cancelled, CancelResult, NotCancellable
from mor.carriers.records import CarrierAccount
from mor.config import Environment
from mor.db.connect import Connection
from mor.ids import ActorId, CarrierRequestId, ShipmentId, TrackingNumber
from mor.messaging.facts import ShipmentNeedsPersonV1
from mor.messaging.guard import VendorRequestState
from mor.messaging.store import append_fact
from mor.shipments.cancellations import (
    end_cancelled,
    end_too_late,
    insert_cancellation,
    leave_to_a_person,
    read_cancellation,
    start_cancelling,
)
from mor.shipments.records import (
    BookingState,
    Cancellation,
    CancellationState,
    CarrierOperation,
    LockedShipment,
    OfReturn,
    Shipment,
    ToBuyer,
    TrackingStatus,
)
from mor.shipments.store import (
    finish_request,
    latest_request,
    lock_shipment,
    mark_sent,
    unsend_request,
)
from mor.vendor_failures import OutcomeUnknown, Unavailable, UndecodableBody


CANCEL_ACTOR = Actor(ActorKind.SYSTEM, ActorId("carrier_cancel"))


# --- asking -------------------------------------------------------------------


@dataclass(frozen=True)
class OnItsWay:
    """The carrier's scans say it has the parcel: nothing was asked."""


@dataclass(frozen=True)
class IsAReturn:
    """Only the parcel to the buyer is cancelled, with its order."""


async def _account(conn: Connection, shipment: Shipment) -> CarrierAccount:
    """A shipment with a label has an account (`shipment`'s CHECK)."""
    assert shipment.carrier_account_id is not None, shipment.id
    return await read_carrier_account(conn, shipment.carrier_account_id)


async def _nothing_was_booked(conn: Connection, shipment: Shipment) -> bool:
    """Whether a `booking` shipment's request can have made no label: no call of it
    ever reached the carrier. Read under the row lock, and `sent` is committed before
    any call, so none is out."""
    request = await latest_request(conn, shipment.id, CarrierOperation.BOOK)
    assert request is not None, shipment.id  # made before `booking`
    return request.state == VendorRequestState.NOT_SENT


async def ask_cancel(
    conn: Connection,
    shipment_id: ShipmentId,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> Cancellation | OnItsWay | IsAReturn:
    """How the cancellation stands. Asked again, by whomever, it is the same one.
    Never commits."""
    shipment = await lock_shipment(conn, shipment_id)
    if isinstance(shipment.journey, OfReturn):
        return IsAReturn()
    asked = await read_cancellation(conn, shipment.id)
    if asked is not None:
        return asked
    if (
        shipment.booking_state == BookingState.LABELLED
        and shipment.tracking_status != TrackingStatus.NONE
    ):
        return OnItsWay()
    await insert_cancellation(conn, shipment, actor, now)
    match shipment.booking_state:
        case BookingState.LABEL_FAILED:
            await end_cancelled(conn, shipment, actor, now, rng)
        case BookingState.NEEDS_PERSON:
            # The carrier may hold a label it does not show.
            await leave_to_a_person(conn, shipment)
        case BookingState.BOOKING:
            if await _nothing_was_booked(conn, shipment):
                await end_cancelled(conn, shipment, actor, now, rng)
        case BookingState.DEDUPLICATING:
            pass
        case BookingState.LABELLED:
            assert shipment.tracking_number is not None  # a CHECK
            await start_cancelling(
                conn,
                shipment,
                await _account(conn, shipment),
                shipment.tracking_number,
                actor,
                now,
                rng,
            )
        case BookingState.CANCELLING | BookingState.CANCELLED:
            raise AssertionError(f"{shipment.id} {shipment.booking_state}, not asked")
    made = await read_cancellation(conn, shipment.id)
    assert made is not None, shipment.id
    return made


def cancel_offered(shipment: Shipment | None, asked: Cancellation | None) -> bool:
    """Whether a page offers to cancel; `ask_cancel` decides again. A shipment is
    made moments after the payment."""
    return (
        shipment is not None
        and isinstance(shipment.journey, ToBuyer)
        and asked is None
        and shipment.tracking_status == TrackingStatus.NONE
    )


# --- carrier_cancel -----------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class CancelLabel:
    account: CarrierAccount
    request_id: CarrierRequestId
    before: VendorRequestState  # the request's, before this call marked it sent
    tracking_number: TrackingNumber


async def prepare_cancel(
    conn: Connection, shipment_id: ShipmentId, now: datetime, rng: random.Random
) -> NoCall | CancelLabel:
    shipment = await lock_shipment(conn, shipment_id)
    asked = await read_cancellation(conn, shipment.id)
    if (
        shipment.booking_state != BookingState.CANCELLING
        or asked is None
        or asked.state != CancellationState.ASKED
    ):
        return NoCall(Stale())
    request = await latest_request(conn, shipment.id, CarrierOperation.CANCEL)
    assert request is not None, shipment.id  # made with `cancelling`
    assert request.target_tracking_number is not None  # a CHECK
    # Cancelling twice leaves a label cancelled: a lost answer is asked for again.
    await mark_sent(conn, request.id)
    return CancelLabel(
        account=await _account(conn, shipment),
        request_id=request.id,
        before=request.state,
        tracking_number=request.target_tracking_number,
    )


async def call_cancel(
    http: httpx2.AsyncClient, environment: Environment, call: CancelLabel
) -> CancelResult:
    return await registry.cancel(http, environment, call.account, call.tracking_number)


async def complete_cancel(
    conn: Connection,
    shipment_id: ShipmentId,
    call: CancelLabel,
    result: CancelResult,
    now: datetime,
    rng: random.Random,
) -> Done | RetryLater:
    """The worker holds the shipment's advisory lock since `prepare_cancel`, and a
    person ends only a cancellation left to them."""
    shipment = await lock_shipment(conn, shipment_id)
    assert shipment.booking_state == BookingState.CANCELLING, shipment.id
    match result:
        case Cancelled():
            await finish_request(
                conn, call.request_id, VendorRequestState.SUCCEEDED, now
            )
            await end_cancelled(conn, shipment, CANCEL_ACTOR, now, rng)
            return Done(Applied())
        case NotCancellable(detail=detail):
            await finish_request(
                conn, call.request_id, VendorRequestState.REFUSED, now, detail
            )
            await end_too_late(conn, shipment, CANCEL_ACTOR, now, rng)
            return Done(Applied())
        case Unavailable(detail=detail):
            await unsend_request(conn, call.request_id, call.before)
            return RetryLater(f"cancel unavailable: {detail}")
        case OutcomeUnknown(detail=detail):
            return RetryLater(f"cancel outcome unknown: {detail}")
        case UndecodableBody():
            await leave_to_a_person(conn, shipment)
            await append_fact(
                conn,
                ShipmentNeedsPersonV1(
                    shipment_id=shipment.id, order_id=shipment.order_id
                ),
                CANCEL_ACTOR,
                now,
                rng,
            )
            return Done(Applied())


# --- a person, who asked the carrier --------------------------------------------


@dataclass(frozen=True)
class CancelEnded:
    pass


@dataclass(frozen=True)
class NotByHand:
    """No person's answer is waited for, or not this one."""


async def _left_to_a_person(conn: Connection, shipment: LockedShipment) -> bool:
    asked = await read_cancellation(conn, shipment.id)
    return asked is not None and asked.state == CancellationState.BY_HAND


async def confirm_cancelled(
    conn: Connection,
    shipment_id: ShipmentId,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> CancelEnded | NotByHand:
    """The carrier told a person that no label of the shipment is live."""
    shipment = await lock_shipment(conn, shipment_id)
    if not await _left_to_a_person(conn, shipment):
        return NotByHand()
    await end_cancelled(conn, shipment, actor, now, rng)
    return CancelEnded()


async def carrier_has_it(
    conn: Connection,
    shipment_id: ShipmentId,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> CancelEnded | NotByHand:
    """The carrier told a person that it has the parcel. Nobody was ever given a
    label for a shipment that has none, so that one cannot be on its way."""
    shipment = await lock_shipment(conn, shipment_id)
    if (
        not await _left_to_a_person(conn, shipment)
        or shipment.booking_state != BookingState.CANCELLING
    ):
        return NotByHand()
    await end_too_late(conn, shipment, actor, now, rng)
    return CancelEnded()
