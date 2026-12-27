"""What follows from an approved return (docs/design-refunds.md §8). Local consumers,
each under the order's lock, then the return's, then its shipment's:

    return_label_create ← return_approved: the shipment from the buyer to the address
                          the merchant chose, which `carrier_book` books like any other
    return_send_by      ← shipment_label_booked: 30 days to send it
    return_close        ← return_close_due: not sent by then
    return_refund       ← return_approved, return_sent, shipment_delivered,
                          return_refund_due, return_reopened: the buyer's money, once

Time only starts a step: what stands is read again under the locks, so facts may come
late, twice and in any order. Never commits.
"""

import random
from dataclasses import dataclass, replace
from datetime import datetime

from messaging_kit.outcome import Applied, ConsumerOutcome, Stale

from mor.audit import Actor, ActorKind
from mor.carriers.accounts import carrier_account
from mor.carriers.port import Incoterm
from mor.carriers.records import CarrierAccount
from mor.checkout.addresses import Address
from mor.checkout.records import SoldLine
from mor.checkout.sessions import read_address, session_by_id
from mor.config import Environment
from mor.db.connect import Connection
from mor.ids import ActorId, CountryCode, ServiceCode
from mor.markets.records import MarketSet, Service
from mor.markets.store import read_market
from mor.merchants.return_settings import read_choice
from mor.messaging.facts import (
    ReturnClosedV1,
    ShipmentCreatedV1,
    ShipmentLabelFailedV1,
)
from mor.messaging.store import append_fact
from mor.orders.store import LockedOrder
from mor.quote.returning import counts_placeholders, return_services
from mor.quote.shipping import carries_duties_paid
from mor.refunds.requests import RefundMade
from mor.returns.records import LockedReturn, ReturnState
from mor.returns.requests import (
    REFUND_AFTER,
    SEND_WITHIN,
    refund_units,
    schedule_close,
)
from mor.returns.store import is_refunded, return_units, set_closed, set_open_until
from mor.shipments.flow import customs_from
from mor.shipments.records import (
    BookingState,
    CarrierOperation,
    OfReturn,
    Shipment,
    ShipmentFailure,
    TrackingStatus,
)
from mor.shipments.store import (
    NewShipment,
    insert_customs_lines,
    insert_shipment,
    lock_return_shipment,
    new_request,
    next_sequence,
    order_shipment,
)


LABEL_ACTOR = Actor(ActorKind.SYSTEM, ActorId("return_label_create"))
REFUND_ACTOR = Actor(ActorKind.SYSTEM, ActorId("return_refund"))
CLOSE_ACTOR = Actor(ActorKind.SYSTEM, ActorId("return_close"))


# --- its label ----------------------------------------------------------------


@dataclass(frozen=True)
class _Carried:
    service: Service
    account: CarrierAccount | None  # none: we have one with none of the carriers


def _service(market: MarketSet, code: ServiceCode) -> Service:
    for service in market.services:
        if service.code == code:
            return service
    raise AssertionError(f"`return_service` names {code}, no service of its load")


async def _carried_by(
    conn: Connection,
    market: MarketSet,
    leaves_from: CountryCode,
    goes_to: CountryCode,
    environment: Environment,
) -> _Carried:
    """The first service between the two whose carrier we have an account with, or else
    the first."""
    offered = return_services(
        market, leaves_from, goes_to, counts_placeholders(environment)
    )
    assert offered, (leaves_from, goes_to)  # the return was asked by the same load
    for candidate in offered:
        service = _service(market, candidate.service)
        account = await carrier_account(conn, service.carrier)
        if account is not None:
            return _Carried(service, account)
    return _Carried(_service(market, offered[0].service), None)


async def create_label(
    conn: Connection,
    order: LockedOrder,
    held: LockedReturn,
    environment: Environment,
    now: datetime,
    rng: random.Random,
) -> ConsumerOutcome:
    """Consumer `return_label_create`: the return's shipment, once, with the parcel
    of the one it came by and the customs lines of the units returned. Booked
    duty-paid where the service allows, so nothing is asked at the receiver's door."""
    if held.state != ReturnState.APPROVED or not held.goes_back:
        return Stale()
    if await lock_return_shipment(conn, held.id) is not None:
        return Stale()
    outbound = await order_shipment(conn, order.id)
    assert outbound is not None, order.id  # it was on its way when this was asked
    session = await session_by_id(conn, order.session_id)
    assert session is not None, order.id
    buyer = await read_address(conn, order.address_id)
    assert buyer is not None, order.id
    assert held.choice_id is not None, held.id  # a CHECK
    goes_to = await read_choice(conn, held.choice_id)
    assert isinstance(goes_to, Address), held.id  # else the buyer keeps the goods
    market = await read_market(conn, held.market_load_id)
    carried = await _carried_by(
        conn, market, buyer.country, goes_to.country, environment
    )
    account = carried.account
    paid = carries_duties_paid(market, carried.service, goes_to.country)
    shipment_id = await insert_shipment(
        conn,
        NewShipment(
            order_id=order.id,
            sequence=await next_sequence(conn, order.id),
            carrier=carried.service.carrier,
            carrier_account_id=None if account is None else account.id,
            service=carried.service.code,
            market_load_id=held.market_load_id,
            parcel=outbound.parcel,
            journey=OfReturn(held.id, order.address_id, held.choice_id),
            incoterm=Incoterm.DDP if paid else Incoterm.DAP,
            booking_state=(
                BookingState.LABEL_FAILED if account is None else BookingState.BOOKING
            ),
            failure=ShipmentFailure.NO_CARRIER_ACCOUNT if account is None else None,
            detail=(
                f"no account for {carried.service.code}'s carrier"
                if account is None
                else None
            ),
        ),
        now,
        rng,
    )
    assert shipment_id is not None, held.id  # the order's lock gave its number
    returned: list[SoldLine] = []
    for part in await return_units(conn, held.id):
        returned.append(replace(session.lines[part.line], quantity=part.quantity))
    await insert_customs_lines(conn, shipment_id, customs_from(tuple(returned)))
    if account is None:
        failed = ShipmentLabelFailedV1(
            shipment_id=shipment_id,
            order_id=order.id,
            failure=ShipmentFailure.NO_CARRIER_ACCOUNT,
        )
        await append_fact(conn, failed, LABEL_ACTOR, now, rng)
        return Applied()
    await new_request(conn, shipment_id, CarrierOperation.BOOK, 1, None, now, rng)
    created = ShipmentCreatedV1(shipment_id=shipment_id, order_id=order.id)
    await append_fact(conn, created, LABEL_ACTOR, now, rng)
    return Applied()


# --- its last day -------------------------------------------------------------


async def start_send_by(
    conn: Connection, held: LockedReturn, now: datetime, rng: random.Random
) -> ConsumerOutcome:
    """Consumer `return_send_by`: once, as a return gets one label."""
    if held.state != ReturnState.APPROVED or held.closes_at is not None:
        return Stale()
    closes_at = now + SEND_WITHIN
    await set_open_until(conn, held, closes_at)
    await schedule_close(conn, held, closes_at, CLOSE_ACTOR, now, rng)
    return Applied()


async def close_return(
    conn: Connection, held: LockedReturn, now: datetime, rng: random.Random
) -> ConsumerOutcome:
    """Consumer `return_close`. A return opened again closes by the later moment. One
    whose parcel the carrier has is not closed, nor one refunded already."""
    if (
        held.state != ReturnState.APPROVED
        or held.closes_at is None
        or now < held.closes_at
        or await is_refunded(conn, held.id)
    ):
        return Stale()
    shipment = await lock_return_shipment(conn, held.id)
    assert shipment is not None, held.id  # `closes_at` is from its label
    if shipment.tracking_status != TrackingStatus.NONE:
        return Stale()
    await set_closed(conn, held)
    closed = ReturnClosedV1(return_id=held.id, order_id=held.order_id)
    await append_fact(conn, closed, CLOSE_ACTOR, now, rng)
    return Applied()


# --- its refund ---------------------------------------------------------------


def refund_is_due(held: LockedReturn, shipment: Shipment | None, now: datetime) -> bool:
    """Once it is back, or once the buyer has waited long enough with the parcel in
    the carrier's hands, whatever became of it there. One the buyer keeps, at once."""
    if not held.goes_back:
        return True
    if shipment is None:
        return False
    match shipment.tracking_status:
        case TrackingStatus.DELIVERED:
            return True
        case TrackingStatus.NONE:
            return False
        case (
            TrackingStatus.PICKED_UP
            | TrackingStatus.IN_TRANSIT
            | TrackingStatus.HELD_AT_CUSTOMS
            | TrackingStatus.RETURNING
            | TrackingStatus.RETURNED
            | TrackingStatus.LOST
            | TrackingStatus.DESTROYED
        ):
            return now >= held.requested_at + REFUND_AFTER


async def refund_return(
    conn: Connection,
    order: LockedOrder,
    held: LockedReturn,
    now: datetime,
    rng: random.Random,
) -> ConsumerOutcome:
    """Consumer `return_refund`."""
    if held.state != ReturnState.APPROVED or await is_refunded(conn, held.id):
        return Stale()
    shipment = await lock_return_shipment(conn, held.id)
    if not refund_is_due(held, shipment, now):
        return Stale()
    made = await refund_units(conn, order, held, REFUND_ACTOR, now, rng)
    return Applied() if isinstance(made, RefundMade) else Stale()
