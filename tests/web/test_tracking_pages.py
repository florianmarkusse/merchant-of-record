"""Where a parcel is, as the buyer, the merchant and staff read it
(docs/design-shipments.md §7): from the carrier's events to the order page, the
orders API and the staff Shipments page."""

import asyncio
from datetime import timedelta

import pytest
from conventions_core.dates import rfc3339_seconds
from postgresql_kit.connection import transaction
from postgresql_kit.rows import one_value

from mor.carriers.records import CarrierTrackingMode
from mor.db.connect import connect
from mor.dev_vendors.carrier import SCRIPTS
from mor.ids import CarrierEventId
from mor.merchants.store import KeyEnv, create_api_key
from mor.messaging.guard import DuplicateGuard
from mor.orders.store import order_by_session
from mor.public_ids import order_public_id
from mor.shipments.inbound import store_inbox
from mor.shipments.records import BookingState, Shipment
from tests.payments.support import (
    FAT_SALE_KEYED,
    SG_ADDRESS,
    Setup,
    approve_at_the_psp,
    drain,
    drain_all_but_invoices,
    with_setup,
)
from tests.shipments.support import (
    Carrier,
    fat_body,
    fault,
    labelled_shipment,
    make_carrier,
    shipment_of_session,
)


async def _order_page(setup: Setup) -> str:
    async with await connect(setup.url) as conn:
        order = await order_by_session(conn, setup.session_id)
    assert order is not None
    page = await setup.wired.control.get(f"http://mor/o/{order.buyer_token}")
    assert page.status_code == 200
    return page.text


async def _staff_page(setup: Setup) -> str:
    page = await setup.wired.control.get("http://mor/staff/shipments")
    assert page.status_code == 200
    return page.text


async def _api_milestones(setup: Setup, shipment: Shipment) -> list[dict[str, object]]:
    async with await connect(setup.url) as conn, transaction(conn):
        key = await create_api_key(
            conn, setup.shop.merchant_id, KeyEnv.TEST, setup.clock[0], setup.rng
        )
    order = await setup.wired.control.get(
        f"http://mor/v1/orders/{order_public_id(shipment.order_id)}",
        headers={"authorization": f"Bearer {key.text}"},
    )
    assert order.status_code == 200, order.text
    return order.json()["shipment"]["milestones"]


async def _release(
    setup: Setup, carrier: Carrier, tracking_number: str | None, **extra: object
) -> None:
    released = await setup.wired.control.post(
        f"{carrier.base}/events/release",
        json={"tracking_number": tracking_number, **extra},
    )
    assert released.status_code == 200, released.text


def _assert_in_order(page: str, *texts: str) -> None:
    at = 0
    for text in texts:
        found = page.find(text, at)
        assert found >= 0, f"{text!r} not found after character {at}"
        at = found + len(text)


def test_a_parcel_no_carrier_has_yet_is_being_prepared(database_url: str) -> None:
    """Also when its booking failed: that is ours to solve, not the buyer's."""

    async def body(setup: Setup) -> None:
        await approve_at_the_psp(setup)
        await drain(setup)
        stuck = await shipment_of_session(setup)
        assert stuck.booking_state == BookingState.LABEL_FAILED
        page = await _order_page(setup)
        assert "is preparing your parcel." in page
        assert "prepares and sends your order." in page
        assert "Tracking number" not in page

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


@pytest.mark.parametrize(
    ("prefix", "steps", "said"),
    [
        ("", 1, "The carrier has your parcel."),
        ("", 2, "Your parcel is on its way."),
        ("", 3, "Your parcel is being held at customs."),
        ("", 6, "Your parcel was delivered."),
        ("RETURN ", 4, "Your parcel is on its way back to"),
        ("RETURN ", 5, "Your parcel was returned to"),
        ("LOST ", 3, "The carrier reports your parcel lost."),
        ("DESTROY ", 4, "could not deliver your parcel and destroyed it."),
    ],
)
def test_the_buyer_reads_where_the_parcel_is(
    database_url: str, prefix: str, steps: int, said: str
) -> None:
    async def body(setup: Setup) -> None:
        carrier = await make_carrier(setup, CarrierTrackingMode.PUSH_FAT)
        shipment = await labelled_shipment(setup)
        for _ in range(steps):
            setup.clock[0] += timedelta(hours=1)
            await _release(setup, carrier, shipment.tracking_number)
        await drain(setup)
        page = await _order_page(setup)
        assert said in page
        assert f"Tracking number: {shipment.tracking_number}" in page
        assert "prepares and sends your order." not in page

    buyer = SG_ADDRESS | {"line1": f"{prefix}{SG_ADDRESS['line1']}"}
    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, buyer=buyer))


def test_milestones_of_one_page_are_listed_in_the_order_reached(
    database_url: str,
) -> None:
    """The poll brings the whole journey at once, so every milestone is
    reached at one moment: the events' dates tell them apart."""

    async def body(setup: Setup) -> None:
        carrier = await make_carrier(setup, CarrierTrackingMode.POLL)
        shipment = await labelled_shipment(setup)
        for _ in SCRIPTS["withdrawn"]:
            setup.clock[0] += timedelta(hours=1)
            await _release(setup, carrier, shipment.tracking_number)
        await drain(setup)
        async with await connect(setup.url) as conn:
            moments = await one_value(
                conn,
                "SELECT count(DISTINCT reached_at)::int FROM shipment_milestone",
                {},
                int,
            )
        assert moments == 1

        listed = await _api_milestones(setup, shipment)
        reached: list[str] = []
        dates: list[str] = []
        for milestone in listed:
            reached.append(f"{milestone['milestone']} {milestone['number']}")
            dates.append(str(milestone["occurred_at"]))
        assert reached == [
            "picked_up 1",
            "delivered 1",
            "delivery_withdrawn 1",
            "delivered 2",
        ]
        assert dates == sorted(dates)
        _assert_in_order(
            await _order_page(setup),
            "Your parcel was delivered.",
            "Picked up by the carrier:",
            "Delivered:",
            "Delivery corrected:",
            "Delivered:",
        )

    buyer = SG_ADDRESS | {"line1": f"WITHDRAW {SG_ADDRESS['line1']}"}
    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, buyer=buyer))


def test_a_milestone_dated_ahead_shows_when_we_heard_of_it(database_url: str) -> None:
    async def body(setup: Setup) -> None:
        carrier = await make_carrier(setup, CarrierTrackingMode.PUSH_FAT)
        shipment = await labelled_shipment(setup)
        setup.clock[0] += timedelta(hours=1)
        heard_at = setup.clock[0]
        await _release(setup, carrier, shipment.tracking_number, dated_ahead=True)
        await drain(setup)
        assert await _api_milestones(setup, shipment) == [
            {
                "milestone": "picked_up",
                "number": 1,
                "occurred_at": rfc3339_seconds(heard_at),
            }
        ]

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


async def _push(
    setup: Setup,
    carrier: Carrier,
    event_id: CarrierEventId,
    number: str,
    delay: timedelta,
) -> None:
    """One event pushed now, `delay` after its date, for whatever tracking
    number, and applied."""
    async with await connect(setup.url) as conn, transaction(conn):
        await store_inbox(
            conn,
            carrier.id,
            CarrierTrackingMode.PUSH_FAT,
            fat_body(
                event_id,
                number,
                "in_transit",
                rfc3339_seconds(setup.clock[0] - delay),
            ),
            setup.clock[0],
            setup.rng,
        )
    await drain(setup)


def test_staff_see_the_shortest_delay_of_the_last_days(database_url: str) -> None:
    """A delay of whole hours shows, though an older event had none."""

    async def body(setup: Setup) -> None:
        carrier = await make_carrier(setup, CarrierTrackingMode.PUSH_FAT)
        number = (await labelled_shipment(setup)).tracking_number
        assert number is not None
        await _push(
            setup, carrier, CarrierEventId("TE-1"), number, timedelta(minutes=2)
        )
        assert "0 h 2 min" in await _staff_page(setup)

        setup.clock[0] += timedelta(days=31)
        assert "no event" in await _staff_page(setup)
        await _push(setup, carrier, CarrierEventId("TE-2"), number, timedelta(hours=9))
        await _push(setup, carrier, CarrierEventId("TE-3"), number, timedelta(hours=7))
        page = await _staff_page(setup)
        assert "7 h 0 min" in page
        assert "0 h 2 min" not in page
        assert "Some events are dated in the future" not in page

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


def test_staff_see_events_of_no_shipment_until_a_label_has_them(
    database_url: str,
) -> None:
    async def body(setup: Setup) -> None:
        carrier = await make_carrier(setup, CarrierTrackingMode.PUSH_FAT)
        await fault(setup, "timeout_after_work")
        await approve_at_the_psp(setup)
        await drain_all_but_invoices(setup)
        await _release(setup, carrier, await _number_at_the_carrier(setup))
        await drain_all_but_invoices(setup)
        page = await _staff_page(setup)
        _assert_in_order(page, "Events of no shipment", "unknown")

        await drain(setup)
        booked = await shipment_of_session(setup)
        assert booked.booking_state == BookingState.LABELLED
        assert "Events of no shipment" not in await _staff_page(setup)

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


async def _number_at_the_carrier(setup: Setup) -> str:
    """The one label the carrier holds, whose number we were not told."""
    async with await connect(setup.url) as conn:
        return await one_value(
            conn, "SELECT tracking_number FROM fake_vendor.carrier_shipment", {}, str
        )


def test_staff_see_an_extra_label_as_ours_after_the_unknown(database_url: str) -> None:
    async def body(setup: Setup) -> None:
        carrier = await make_carrier(
            setup, CarrierTrackingMode.PUSH_FAT, DuplicateGuard.COMPENSABLE
        )
        await fault(setup, "timeout_after_work")
        await approve_at_the_psp(setup)
        await drain_all_but_invoices(setup)
        extra = await _number_at_the_carrier(setup)
        await _push(
            setup, carrier, CarrierEventId("TE-NOT-OURS"), "NOT-OURS", timedelta()
        )
        setup.clock[0] += timedelta(minutes=5)
        await _push(setup, carrier, CarrierEventId("TE-EXTRA"), extra, timedelta())
        booked = await shipment_of_session(setup)
        assert booked.booking_state == BookingState.LABELLED
        assert booked.tracking_number != extra
        # The extra label's event is the newer one, yet comes second.
        _assert_in_order(
            await _staff_page(setup),
            "Events of no shipment",
            "NOT-OURS",
            "unknown",
            extra,
            "extra label we cancel",
        )

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))
