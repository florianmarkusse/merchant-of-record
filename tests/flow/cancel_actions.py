"""Who cancels an order in the fuzzers, and the person who asks a carrier without a
call for it (docs/design-refunds.md §7)."""

import random
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

import httpx2
from postgresql_kit.connection import transaction
from postgresql_kit.rows import fetch_all

from mor.audit import Actor, ActorKind
from mor.carriers.records import CarrierCancelMode
from mor.db.connect import Connection
from mor.ids import ActorId, OrderId, ShipmentId, TrackingNumber
from mor.messaging.delivery import Candidate
from mor.messaging.guard import DuplicateGuard
from mor.messaging.routing import ConsumerName
from mor.messaging.worker import find_candidates
from mor.orders.store import lock_order
from mor.refunds.records import OrderRefundReason, RefundReason
from mor.refunds.requests import RefundUnits, request_refund
from mor.shipments.cancelling import (
    IsAReturn,
    OnItsWay,
    ask_cancel,
    carrier_has_it,
    confirm_cancelled,
)
from mor.shipments.records import BookingState, Cancellation, TrackingStatus
from mor.shipments.store import read_shipment
from tests.flow.payment_checks import (
    catch_up,
    crash_in_a_local_step,
    handled_of,
    meet_again,
)
from tests.helpers import deliver
from tests.payments.support import ACTOR


ASKERS = (
    Actor(ActorKind.BUYER, ActorId("order-page")),
    Actor(ActorKind.MERCHANT_API_KEY, ActorId("a-key")),
    Actor(ActorKind.STAFF, ActorId("staff")),
)
STAFF = ASKERS[2]
# Before a cancel, one the merchant bears and one we do; every order has two units.
EARLIER: tuple[OrderRefundReason, ...] = (RefundReason.WITHDRAWAL, RefundReason.LOST)


def cancel_mode_of(guard: DuplicateGuard, by_hand: bool) -> CarrierCancelMode:
    """`by_hand`: as drawn for an account that can go either way. An extra label of a
    `compensable` one goes by its call, and the fake of `none` has no call."""
    match guard:
        case DuplicateGuard.VENDOR_CONSTRAINT:
            return CarrierCancelMode.BY_HAND if by_hand else CarrierCancelMode.API
        case DuplicateGuard.COMPENSABLE:
            return CarrierCancelMode.API
        case DuplicateGuard.NONE:
            return CarrierCancelMode.BY_HAND


@dataclass(frozen=True, kw_only=True)
class Cancellable:
    id: ShipmentId
    order_id: OrderId
    booking_state: BookingState
    tracking_number: TrackingNumber | None
    silent: bool  # nothing scanned, neither known to us nor at the carrier


async def not_asked(conn: Connection) -> list[Cancellable]:
    return await fetch_all(
        conn,
        """
        SELECT s.id, s.order_id, s.booking_state, s.tracking_number,
               s.tracking_status = 'none'
                 AND NOT EXISTS (SELECT 1 FROM fake_vendor.carrier_track_event e
                                 WHERE e.tracking_number = s.tracking_number)
                 AS silent
        FROM shipment s
        WHERE NOT EXISTS (SELECT 1 FROM shipment_cancellation c
                          WHERE c.shipment_id = s.id)
        ORDER BY s.id
        """,
        {},
        Cancellable,
    )


async def ask(
    conn: Connection,
    shipment_id: ShipmentId,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> Cancellation | OnItsWay:
    """Refused at once only for a label that is scanned."""
    async with transaction(conn):
        asked = await ask_cancel(conn, shipment_id, actor, now, rng)
        assert not isinstance(asked, IsAReturn), shipment_id
        if isinstance(asked, OnItsWay):
            shipment = await read_shipment(conn, shipment_id)
            assert shipment.booking_state == BookingState.LABELLED, shipment
            assert shipment.tracking_status != TrackingStatus.NONE, shipment
    return asked


async def refund_before(
    conn: Connection,
    order_id: OrderId,
    reason: OrderRefundReason,
    units: int,
    now: datetime,
    rng: random.Random,
) -> None:
    """The merchant or staff, where so many units are left. The shipping goes back with
    an order's last unit, so only after both is any released by the cancelling."""
    async with transaction(conn):
        order = await lock_order(conn, order_id)
        await request_refund(
            conn, order, reason, [RefundUnits(0, units)], ACTOR, now, rng
        )


async def silent_labels(conn: Connection) -> list[Cancellable]:
    """The labels of orders that can be cancelled, whose next scan makes it too
    late."""
    found: list[Cancellable] = []
    for order in await not_asked(conn):
        if order.booking_state == BookingState.LABELLED and order.silent:
            found.append(order)
    return found


# --- what the worker does next --------------------------------------------------


# `crash`: as `looked`, and it dies in the step that gives the money back. `again`: as
# `looked`, and that step meets its fact once more, which among all handled facts it
# hardly ever did.
type After = Literal["nothing", "looked", "crash", "again"]
AFTER: tuple[After, ...] = ("nothing", "looked", "looked", "crash", "again")
CRASHED = f"crash in {ConsumerName.SHIPMENT_CANCEL_REFUND.value}"
MET_AGAIN = f"met again: {ConsumerName.SHIPMENT_CANCEL_REFUND.value}"


async def follow(
    worker: Connection,
    http: httpx2.AsyncClient,
    after: After,
    now: datetime,
    rng: random.Random,
) -> str | None:
    """The milestone it reached, `CRASHED` or `MET_AGAIN`, if any."""
    match after:
        case "nothing":
            return None
        case "looked":
            await catch_up(worker, http, now, rng)
            return None
        case "again":
            await catch_up(worker, http, now, rng)
            handled = await handled_of(worker, (ConsumerName.SHIPMENT_CANCEL_REFUND,))
            if not handled:
                return None
            await meet_again(handled[-1], now, rng)  # the newest: of this cancelling
            return MET_AGAIN
        case "crash":
            pass
    for _ in range(100):
        due: list[Candidate] = []
        refunds: list[Candidate] = []
        for candidate in await find_candidates(worker, now, 50):
            if candidate.consumer == ConsumerName.SHIPMENT_CANCEL_REFUND:
                refunds.append(candidate)
            else:
                due.append(candidate)
        if not due:
            for candidate in refunds:
                await crash_in_a_local_step(candidate, now, rng)
            return CRASHED if refunds else None
        for candidate in due:
            await deliver(worker, http, candidate, now, rng)
    raise AssertionError("the worker never caught up")


# --- a person asks the carrier ------------------------------------------------


@dataclass(frozen=True)
class ByHand:
    id: ShipmentId
    booking_state: BookingState


async def left_to_people(conn: Connection) -> list[ByHand]:
    return await fetch_all(
        conn,
        """
        SELECT s.id, s.booking_state
        FROM shipment s JOIN shipment_cancellation c ON c.shipment_id = s.id
        WHERE c.state = 'by_hand' ORDER BY s.id
        """,
        {},
        ByHand,
    )


@dataclass(frozen=True, kw_only=True)
class _Live:
    flavour: str
    account: str
    tracking_number: TrackingNumber


async def ask_the_carrier(
    conn: Connection,
    control: httpx2.AsyncClient,
    waiting: ByHand,
    now: datetime,
    rng: random.Random,
) -> None:
    """A person calls about every label the carrier has for it, and passes on what
    they were told; another person may have done so since."""
    labels = await fetch_all(
        conn,
        """
        SELECT flavour::text AS flavour, account, tracking_number
        FROM fake_vendor.carrier_shipment
        WHERE reference = %(reference)s AND state = 'live' ORDER BY tracking_number
        """,
        {"reference": str(waiting.id)},
        _Live,
    )
    has_it = False
    for label in labels:
        told = await control.post(
            f"http://mor/_fake/carrier/{label.flavour}/{label.account}"
            f"/shipments/{label.tracking_number}/cancel-by-phone"
        )
        assert told.status_code in (200, 409), told.text
        has_it = has_it or told.status_code == 409
    step = carrier_has_it if has_it else confirm_cancelled
    async with transaction(conn):
        await step(conn, waiting.id, STAFF, now, rng)
