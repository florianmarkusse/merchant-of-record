"""Shared steps of the return tests: an order whose parcel was sent, what the merchant
wants done with goods sent back, and a return asked, sent and looked at."""

import asyncio
import random
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from postgresql_kit.connection import transaction
from postgresql_kit.rows import fetch_all

from mor.audit import Actor, ActorKind
from mor.carriers.records import CarrierTrackingMode
from mor.checkout.addresses import Address
from mor.db.connect import Connection, connect
from mor.ids import ActorId, CountryCode, DialCode, OrderId, ReturnRequestId
from mor.markets.records import MarketSet
from mor.merchants.return_settings import (
    ReturnChoices,
    Wanted,
    set_return_settings,
)
from mor.money.amount import Money
from mor.orders.store import lock_order
from mor.refunds.records import RefundBearer, RefundReason
from mor.returns.records import ReturnReason, ReturnRequest, ReturnUnits
from mor.returns.requests import AskedBefore, NotReturnable, ReturnAsked, ask_return
from mor.returns.store import lock_return, order_returns
from mor.shipments.records import Shipment
from mor.shipments.store import lock_return_shipment
from tests.helpers import ENV
from tests.payments.support import (
    ACTOR,
    FAT_SALE_KEYED,
    SG_ADDRESS,
    SGD_PRICE,
    Setup,
    Wiring,
    drain,
    with_setup,
)
from tests.refunds.support import only_order
from tests.shipments.support import Carrier, labelled_shipment, make_carrier


BUYER = Actor(ActorKind.BUYER, ActorId("buyer"))
STAFF = Actor(ActorKind.STAFF, ActorId("staff"))
MERCHANT = Actor(ActorKind.MERCHANT_API_KEY, ActorId("key"))
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)


def depot(line1: str = "9 Depot Lane") -> Address:
    """Where the merchant wants its goods. `line1` picks the return's tracking script
    at the fake."""
    return Address(
        name="Returns Desk",
        email="returns@example.test",
        phone_dial_code=DialCode("+65"),
        phone_number="61234567",
        line1=line1,
        line2=None,
        city="Singapore",
        region=None,
        postcode="654321",
        country=CountryCode("SG"),
    )


@dataclass(frozen=True)
class Sold:
    """The order and the carrier its parcel went with."""

    order_id: OrderId
    carrier: Carrier


async def scan(setup: Setup, carrier: Carrier, shipment: Shipment, whole: bool) -> None:
    """The next event of its script, or the whole rest, taken in."""
    released = await setup.wired.control.post(
        f"{carrier.base}/events/release",
        json={"tracking_number": shipment.tracking_number, "all": whole},
    )
    assert released.status_code == 200, released.text
    await drain(setup)


async def want(setup: Setup, wanted: Wanted) -> None:
    async with await connect(setup.url) as conn, transaction(conn):
        await set_return_settings(
            conn,
            setup.shop.merchant_id,
            ReturnChoices(wanted, ()),
            ACTOR,
            setup.clock[0],
            setup.rng,
        )


def with_sold(
    url: str,
    wanted: Wanted | None,
    body: Callable[[Setup, Sold], Awaitable[None]],
    *,
    arrives: bool = True,
    mode: CarrierTrackingMode = CarrierTrackingMode.PUSH_FAT,
    wiring: Wiring = FAT_SALE_KEYED,
    buyer: dict[str, str] = SG_ADDRESS,
    price: Money = SGD_PRICE,
    market: MarketSet | None = None,
) -> None:
    """Two units of one line, delivered unless `arrives` is false, then `body`."""

    async def run(setup: Setup) -> None:
        if wanted is not None:
            await want(setup, wanted)
        carrier = await make_carrier(setup, mode)
        shipment = await labelled_shipment(setup)
        setup.clock[0] += 6 * HOUR
        if arrives:
            await scan(setup, carrier, shipment, whole=True)
        await body(setup, Sold(await only_order(setup), carrier))

    asyncio.run(with_setup(url, wiring, run, price, buyer=buyer, market=market))


async def ask(
    setup: Setup,
    sold: Sold,
    *,
    number: int = 1,
    quantity: int = 1,
    line: int = 0,
    reason: ReturnReason = RefundReason.WITHDRAWAL,
    explanation: str = "",
) -> ReturnAsked | AskedBefore | NotReturnable:
    async with await connect(setup.url) as conn, transaction(conn):
        order = await lock_order(conn, sold.order_id)
        assert order is not None
        return await ask_return(
            conn,
            order,
            number,
            reason,
            explanation,
            [ReturnUnits(line, quantity)],
            ENV,
            BUYER,
            setup.clock[0],
            setup.rng,
        )


async def asked(
    setup: Setup, sold: Sold, *, number: int = 1, quantity: int = 1
) -> ReturnRequestId:
    """A withdrawal, and what follows from it at once."""
    made = await ask(setup, sold, number=number, quantity=quantity)
    assert isinstance(made, ReturnAsked), made
    await drain(setup)
    return made.return_id


async def claimed(
    setup: Setup, sold: Sold, *, number: int = 1, quantity: int = 1
) -> ReturnRequestId:
    made = await ask(
        setup,
        sold,
        number=number,
        quantity=quantity,
        reason=RefundReason.DEFECTIVE,
        explanation="a seam is open",
    )
    assert isinstance(made, ReturnAsked), made
    await drain(setup)
    return made.return_id


async def step[T](
    setup: Setup,
    act: Callable[
        [Connection, ReturnRequestId, Actor, datetime, random.Random], Awaitable[T]
    ],
    return_id: ReturnRequestId,
    actor: Actor = STAFF,
) -> T:
    """A person's step, and what follows from it at once."""
    async with await connect(setup.url) as conn, transaction(conn):
        done = await act(conn, return_id, actor, setup.clock[0], setup.rng)
    await drain(setup)
    return done


async def returns_of(setup: Setup, sold: Sold) -> Sequence[ReturnRequest]:
    async with await connect(setup.url) as conn:
        return await order_returns(conn, sold.order_id)


async def read_return(setup: Setup, return_id: ReturnRequestId) -> ReturnRequest:
    async with await connect(setup.url) as conn, transaction(conn):
        return await lock_return(conn, return_id)


async def return_parcel(setup: Setup, return_id: ReturnRequestId) -> Shipment | None:
    async with await connect(setup.url) as conn, transaction(conn):
        return await lock_return_shipment(conn, return_id)


async def sent_parcel(setup: Setup, return_id: ReturnRequestId) -> Shipment:
    shipment = await return_parcel(setup, return_id)
    assert shipment is not None
    return shipment


@dataclass(frozen=True, kw_only=True)
class PaidBack:
    return_id: ReturnRequestId | None
    reason: RefundReason
    bearer: RefundBearer
    units: int


async def paid_back(setup: Setup) -> list[PaidBack]:
    async with await connect(setup.url) as conn:
        return await fetch_all(
            conn,
            """
            SELECT r.return_id, r.reason, r.bearer, sum(l.quantity)::int AS units
            FROM refund r JOIN refund_line l ON l.refund_id = r.id
            GROUP BY r.id ORDER BY r.requested_at, r.id
            """,
            {},
            PaidBack,
        )


async def carrier_leaves(setup: Setup) -> None:
    """Our account with the carrier ends, so no return is booked with it."""
    await _our_carrier_is(setup, "gone")


async def carrier_is_back(setup: Setup) -> None:
    await _our_carrier_is(setup, "carrier")


async def _our_carrier_is(setup: Setup, carrier: str) -> None:
    async with await connect(setup.url) as conn, transaction(conn):
        await conn.execute(
            """
            WITH ours AS (SELECT id FROM carrier_account ORDER BY id FOR UPDATE)
            UPDATE carrier_account a SET carrier = %(carrier)s
            FROM ours WHERE a.id = ours.id
            """,
            {"carrier": carrier},
        )
