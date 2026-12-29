"""Shared setup for the shipment tests: the carrier every service of the
quote set names, an account of it subscribed at the fake, a fault scripted
there, and the session's shipment."""

import json
from dataclasses import dataclass
from datetime import timedelta

from postgresql_kit.connection import transaction
from postgresql_kit.rows import fetch_all

from mor.carriers.accounts import create_carrier_account
from mor.carriers.records import (
    CarrierCancelMode,
    CarrierProvider,
    CarrierTrackingMode,
    PriceExpiry,
)
from mor.db.connect import connect
from mor.dev_vendors.carrier import PushHow
from mor.ids import CarrierAccountId, CarrierCode, CarrierEventId, TrackingNumber
from mor.messaging.guard import DuplicateGuard
from mor.orders.store import order_by_session
from mor.provider_accounts import ProviderAccountKind
from mor.seed import carrier_cancel_mode, carrier_flavour
from mor.shipments.records import BookingState, Shipment
from mor.shipments.store import order_shipment
from tests.helpers import VENDOR_TIMEOUT
from tests.payments.support import Setup, approve_at_the_psp, drain


CARRIER = CarrierCode("carrier")  # every service of the quote set's
CARRIER_SECRET = "whsec-carrier-test"


async def fault(setup: Setup, script: str, operation: str = "book") -> None:
    """The fake carrier's next `operation` fails as `script` says."""
    response = await setup.wired.control.post(
        "http://mor/_fake/carrier/faults",
        json={"fault": script, "operation": operation},
    )
    assert response.status_code == 204, response.text


async def shipment_of_session(setup: Setup) -> Shipment:
    """The shipment of the order the setup's session became."""
    async with await connect(setup.url) as conn:
        order = await order_by_session(conn, setup.session_id)
        assert order is not None
        shipment = await order_shipment(conn, order.id)
    assert shipment is not None
    return shipment


@dataclass(frozen=True)
class Carrier:
    id: CarrierAccountId
    base: str  # the fake's path for this account


async def release_events(
    setup: Setup,
    carrier: Carrier,
    number: TrackingNumber | None,
    *,
    whole: bool = False,
    push: PushHow = "once",
    step: int | None = None,
    dated_ahead: bool = False,
) -> None:
    released = await setup.wired.control.post(
        f"{carrier.base}/events/release",
        json={
            "tracking_number": number,
            "all": whole,
            "push": push,
            "step": step,
            "dated_ahead": dated_ahead,
        },
    )
    assert released.status_code == 200, released.text


@dataclass(frozen=True)
class FakeLabel:
    tracking_number: TrackingNumber
    state: str


async def labels_at_the_carrier(setup: Setup, shipment: Shipment) -> list[FakeLabel]:
    async with await connect(setup.url) as conn:
        return await fetch_all(
            conn,
            """
            SELECT tracking_number, state::text AS state
            FROM fake_vendor.carrier_shipment
            WHERE reference = %(reference)s ORDER BY tracking_number
            """,
            {"reference": str(shipment.id)},
            FakeLabel,
        )


async def make_carrier(
    setup: Setup,
    mode: CarrierTrackingMode,
    guard: DuplicateGuard = DuplicateGuard.VENDOR_CONSTRAINT,
    cancel_mode: CarrierCancelMode | None = None,
    poll_interval: timedelta = timedelta(minutes=5),
) -> Carrier:
    """A carrier account in the mode asked for, its webhook subscribed at
    the fake as on the carrier's dashboard. `cancel_mode`: as that fake cancels,
    unless given."""
    base = f"http://mor/_fake/carrier/{carrier_flavour(guard)}/acct"
    async with await connect(setup.url) as conn, transaction(conn):
        account_id = await create_carrier_account(
            conn,
            CARRIER,
            CarrierProvider.FAKE,
            ProviderAccountKind.FAKE,
            base,
            VENDOR_TIMEOUT,
            timedelta(hours=24),
            PriceExpiry.CARRIER_FIRST,
            setup.clock[0],
            setup.rng,
            book_guard=guard,
            cancel_mode=cancel_mode or carrier_cancel_mode(guard),
            tracking_mode=mode,
            poll_interval=poll_interval,
            webhook_secret=CARRIER_SECRET,
        )
    match mode:
        case CarrierTrackingMode.PUSH_FAT | CarrierTrackingMode.PUSH_THIN:
            payload = "fat" if mode == CarrierTrackingMode.PUSH_FAT else "thin"
            subscribed = await setup.wired.control.post(
                f"{base}/webhooks",
                json={
                    "url": f"http://mor/webhooks/carrier/{account_id}",
                    "secret": CARRIER_SECRET,
                    "payload": payload,
                },
            )
            assert subscribed.status_code == 204, subscribed.text
        case CarrierTrackingMode.POLL:
            pass
    return Carrier(account_id, base)


async def labelled_shipment(setup: Setup) -> Shipment:
    await approve_at_the_psp(setup)
    await drain(setup)
    shipment = await shipment_of_session(setup)
    assert shipment.booking_state == BookingState.LABELLED
    return shipment


def fat_body(
    event_id: CarrierEventId,
    tracking_number: str,
    code: str = "picked_up",
    occurred_at: str = "2043-11-18T12:00:00Z",
) -> bytes:
    """A push of one event, as the fake carrier writes it."""
    return json.dumps(
        {
            "events": [
                {
                    "id": event_id,
                    "tracking_number": tracking_number,
                    "reference": "not-ours",
                    "code": code,
                    "occurred_at": occurred_at,
                }
            ]
        }
    ).encode()
