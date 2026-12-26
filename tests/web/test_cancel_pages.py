"""Cancelling an order at its edges (docs/design-refunds.md §7, §9): the merchant's
API, the buyer's order page and the staff pages, on a real database against the fake
carrier. Every merchant, buyer and address here is made up."""

import asyncio
from dataclasses import dataclass
from typing import Any

import httpx2
import pytest
from conventions_core.dates import nato_minute

from mor.carriers.records import CarrierTrackingMode
from mor.db.connect import connect
from mor.messaging.guard import DuplicateGuard
from mor.messaging.routing import ConsumerName
from mor.orders.store import order_by_session
from mor.public_ids import order_public_id, shipment_public_id
from mor.shipments.records import BookingState, Shipment
from tests.helpers import count_rows
from tests.payments.support import (
    FAT_SALE_KEYED,
    Setup,
    approve_at_the_psp,
    drain,
    drain_all_but,
    merchant_auth,
    stranger_auth,
    with_setup,
    words,
)
from tests.shipments.support import (
    Carrier,
    labelled_shipment,
    make_carrier,
    shipment_of_session,
)


SAME_SITE = {"origin": "http://mor"}
CROSS_SITE = {"origin": "http://evil"}
ASKED = "SELECT count(*) FROM shipment_cancellation"


async def _scan(setup: Setup, carrier: Carrier, shipment: Shipment) -> None:
    released = await setup.wired.control.post(
        f"{carrier.base}/events/release",
        json={"tracking_number": shipment.tracking_number},
    )
    assert released.status_code == 200, released.text


# --- the merchant's API -------------------------------------------------------


async def _cancel(
    setup: Setup,
    auth: dict[str, str],
    shipment: Shipment,
    key: str | None,
    content: bytes = b"",
) -> httpx2.Response:
    headers = dict(auth)
    if key is not None:
        headers["idempotency-key"] = key
    return await setup.wired.control.post(
        f"http://mor/v1/orders/{order_public_id(shipment.order_id)}/cancel",
        headers=headers,
        content=content,
    )


async def _order(
    setup: Setup, auth: dict[str, str], shipment: Shipment
) -> dict[str, Any]:
    read = await setup.wired.control.get(
        f"http://mor/v1/orders/{order_public_id(shipment.order_id)}", headers=auth
    )
    assert read.status_code == 200, read.text
    return read.json()


@dataclass(frozen=True)
class _Refused:
    status: int
    code: str


def _refused(answer: httpx2.Response) -> _Refused:
    return _Refused(answer.status_code, answer.json()["error"]["code"])


def test_a_merchant_cancels_once_per_key_and_reads_how_it_ended(
    database_url: str,
) -> None:
    async def body(setup: Setup) -> None:
        await make_carrier(setup, CarrierTrackingMode.PUSH_FAT)
        shipment = await labelled_shipment(setup)
        auth = await merchant_auth(setup)
        assert (await _order(setup, auth, shipment))["cancellation"] is None
        assert _refused(await _cancel(setup, auth, shipment, None)) == _Refused(
            400, "idempotency_key_missing"
        )
        assert (
            _refused(await _cancel(setup, auth, shipment, "k-1", b'{"a": 1}')).status
            == 400
        )
        other = await stranger_auth(setup)
        assert _refused(await _cancel(setup, other, shipment, "k-1")) == _Refused(
            404, "not_found"
        )
        assert await count_rows(setup.url, ASKED) == 0

        asked = await _cancel(setup, auth, shipment, "k-1")
        assert asked.status_code == 200, asked.text
        cancellation = asked.json()
        assert cancellation["object"] == "cancellation"
        assert cancellation["order_id"] == order_public_id(shipment.order_id)
        assert cancellation["state"] == "asked"
        read = await _order(setup, auth, shipment)
        assert read["cancellation"] == cancellation
        label = await setup.wired.control.get(
            f"http://mor/v1/orders/{order_public_id(shipment.order_id)}/label",
            headers=auth,
        )
        assert label.status_code == 404

        await drain(setup)
        replayed = await _cancel(setup, auth, shipment, "k-1")
        assert (replayed.status_code, replayed.content) == (200, asked.content)
        ended = cancellation | {"state": "cancelled"}
        assert (await _cancel(setup, auth, shipment, "k-2", b"{}")).json() == ended
        read = await _order(setup, auth, shipment)
        assert read["cancellation"] == ended
        assert [refund["reason"] for refund in read["refunds"]] == ["cancelled"]
        parcel = read["shipment"]
        assert (parcel["booking"], parcel["label_url"]) == ("cancelled", None)

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


@pytest.mark.parametrize("known", [True, False])
def test_a_merchant_too_late_is_told_so(database_url: str, known: bool) -> None:
    """`known`: we heard of the scan before the merchant asked."""

    async def body(setup: Setup) -> None:
        carrier = await make_carrier(setup, CarrierTrackingMode.PUSH_FAT)
        shipment = await labelled_shipment(setup)
        auth = await merchant_auth(setup)
        await _scan(setup, carrier, shipment)
        if known:
            await drain(setup)
        else:
            assert (await _cancel(setup, auth, shipment, "k-0")).status_code == 200
            await drain(setup)
        late = _Refused(409, "too_late_to_cancel")
        assert _refused(await _cancel(setup, auth, shipment, "k-1")) == late
        # The refusal is no answer to replay: the key is free.
        assert _refused(await _cancel(setup, auth, shipment, "k-1")) == late
        cancellation = (await _order(setup, auth, shipment))["cancellation"]
        if known:
            assert cancellation is None
        else:
            assert cancellation["state"] == "too_late"

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


def test_an_order_without_its_shipment_yet_asks_to_come_back(database_url: str) -> None:
    async def body(setup: Setup) -> None:
        await make_carrier(setup, CarrierTrackingMode.PUSH_FAT)
        await approve_at_the_psp(setup)
        await drain_all_but(setup, ConsumerName.SHIPMENT_CREATE)
        auth = await merchant_auth(setup)
        async with await connect(setup.url) as conn:
            order = await order_by_session(conn, setup.session_id)
        assert order is not None
        send = f"http://mor/v1/orders/{order_public_id(order.id)}/cancel"
        headers = {**auth, "idempotency-key": "k-1"}
        early = await setup.wired.control.post(send, headers=headers)
        assert _refused(early) == _Refused(409, "order_not_ready")
        buyers = await setup.wired.control.post(
            f"http://mor/o/{order.buyer_token}/cancel", headers=SAME_SITE
        )
        assert buyers.status_code == 409
        assert "Try again in a few seconds" in buyers.text
        await drain(setup)
        assert (
            await setup.wired.control.post(send, headers=headers)
        ).status_code == 200

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


# --- the buyer's page ---------------------------------------------------------


async def _order_url(setup: Setup) -> str:
    async with await connect(setup.url) as conn:
        order = await order_by_session(conn, setup.session_id)
    assert order is not None
    return f"http://mor/o/{order.buyer_token}"


def test_the_buyer_confirms_and_reads_how_it_goes(database_url: str) -> None:
    async def body(setup: Setup) -> None:
        await make_carrier(setup, CarrierTrackingMode.PUSH_FAT)
        await labelled_shipment(setup)
        api = setup.wired.control
        url = await _order_url(setup)
        assert (
            f'href="{url.removeprefix("http://mor")}/cancel"'
            in (await api.get(url)).text
        )
        question = await api.get(f"{url}/cancel")
        assert "This cannot be undone" in words(question.text)
        # Under `no-referrer` a browser would send the form with no origin.
        assert question.headers["referrer-policy"] == "same-origin"
        evil = await api.post(f"{url}/cancel", headers=CROSS_SITE)
        assert evil.status_code == 403
        assert await count_rows(setup.url, ASKED) == 0

        for _ in range(2):
            sent = await api.post(f"{url}/cancel", headers=SAME_SITE)
            assert sent.status_code == 303
            assert sent.headers["location"] == url.removeprefix("http://mor")
        page = words((await api.get(url)).text)
        assert "Your order is being cancelled." in page
        assert "Cancel this order" not in page
        # Nothing to ask any more.
        assert (await api.get(f"{url}/cancel")).status_code == 303

        await drain(setup)
        page = words((await api.get(url)).text)
        assert "Your order is cancelled and will not be sent." in page
        assert "Thank you, your order is paid" not in page
        assert "We refunded" in page
        for path in ("GET", "POST"):
            unknown = await api.request(
                path, "http://mor/o/nobodys/cancel", headers=SAME_SITE
            )
            assert unknown.status_code == 404

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


def test_a_buyer_too_late_is_told_whom_to_ask(database_url: str) -> None:
    async def body(setup: Setup) -> None:
        carrier = await make_carrier(setup, CarrierTrackingMode.PUSH_FAT)
        shipment = await labelled_shipment(setup)
        api = setup.wired.control
        url = await _order_url(setup)
        await _scan(setup, carrier, shipment)
        await api.post(f"{url}/cancel", headers=SAME_SITE)
        await drain(setup)
        page = words((await api.get(url)).text)
        assert "It was too late to cancel your order" in page
        assert "The carrier has your parcel." in page
        assert f"Tracking number: {shipment.tracking_number}" in page
        assert "Cancel this order" not in page

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


def test_a_buyer_whose_page_is_older_than_the_scan_is_told_at_once(
    database_url: str,
) -> None:
    async def body(setup: Setup) -> None:
        carrier = await make_carrier(setup, CarrierTrackingMode.PUSH_FAT)
        shipment = await labelled_shipment(setup)
        await _scan(setup, carrier, shipment)
        await drain(setup)
        url = await _order_url(setup)
        assert "/cancel" not in (await setup.wired.control.get(url)).text
        late = await setup.wired.control.post(f"{url}/cancel", headers=SAME_SITE)
        assert late.status_code == 409
        assert "It is too late" in late.text
        assert await count_rows(setup.url, ASKED) == 0

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


def test_a_merchants_try_that_came_too_late_is_not_the_buyers_to_read(
    database_url: str,
) -> None:
    async def body(setup: Setup) -> None:
        carrier = await make_carrier(setup, CarrierTrackingMode.PUSH_FAT)
        shipment = await labelled_shipment(setup)
        await _scan(setup, carrier, shipment)
        await _cancel(setup, await merchant_auth(setup), shipment, "k-1")
        await drain(setup)
        page = (await setup.wired.control.get(await _order_url(setup))).text
        assert "The carrier has your parcel." in page
        assert "too late" not in page

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


# --- the staff pages ----------------------------------------------------------


def test_staff_cancel_and_say_what_the_carrier_answered(database_url: str) -> None:
    async def body(setup: Setup) -> None:
        carrier = await make_carrier(
            setup, CarrierTrackingMode.PUSH_FAT, DuplicateGuard.NONE
        )
        shipment = await labelled_shipment(setup)
        api = setup.wired.control
        address = f"http://mor/staff/shipments/{shipment_public_id(shipment.id)}"
        send = f"{address}/cancel"
        ask = {"step": "ask"}
        assert "Cancel the order" in (await api.get(address)).text
        evil = await api.post(send, data=ask, headers=CROSS_SITE)
        assert evil.status_code == 403
        for bad in ({}, {"step": "sell"}):
            refused = await api.post(send, data=bad, headers=SAME_SITE)
            assert refused.status_code == 400
        early = await api.post(send, data={"step": "cancelled"}, headers=SAME_SITE)
        assert "not+recorded" in early.headers["location"]

        asked = await api.post(send, data=ask, headers=SAME_SITE)
        assert "ask+the+carrier" in asked.headers["location"]
        page = words((await api.get(address)).text)
        assert f"Asked by staff, {nato_minute(setup.clock[0])}." in page
        assert f"to cancel {shipment.tracking_number}." in page
        listing = (await api.get("http://mor/staff/shipments")).text
        assert "to be cancelled: ask the carrier" in listing
        assert "Say what the carrier answered" in listing

        await api.post(
            f"{carrier.base}/shipments/{shipment.tracking_number}/cancel-by-phone"
        )
        told = await api.post(send, data={"step": "cancelled"}, headers=SAME_SITE)
        assert "is+recorded" in told.headers["location"]
        late = await api.post(send, data={"step": "carrier_has_it"}, headers=SAME_SITE)
        assert "not+recorded" in late.headers["location"]
        await drain(setup)
        ended = await shipment_of_session(setup)
        assert ended.booking_state == BookingState.CANCELLED
        page = words((await api.get(address)).text)
        assert "The order is cancelled" in page
        assert "The carrier has the parcel" not in page

        unknown = f"http://mor/staff/shipments/shp_{'0' * 32}/cancel"
        gone = await api.post(unknown, data=ask, headers=SAME_SITE)
        assert gone.status_code == 404

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


def test_staff_hear_that_the_carrier_has_it_and_cannot_ask_once_scanned(
    database_url: str,
) -> None:
    async def body(setup: Setup) -> None:
        carrier = await make_carrier(
            setup, CarrierTrackingMode.PUSH_FAT, DuplicateGuard.NONE
        )
        shipment = await labelled_shipment(setup)
        api = setup.wired.control
        address = f"http://mor/staff/shipments/{shipment_public_id(shipment.id)}"
        await api.post(f"{address}/cancel", data={"step": "ask"}, headers=SAME_SITE)
        await _scan(setup, carrier, shipment)
        await api.post(
            f"{address}/cancel", data={"step": "carrier_has_it"}, headers=SAME_SITE
        )
        await drain(setup)
        ended = await shipment_of_session(setup)
        assert ended.booking_state == BookingState.LABELLED
        page = words((await api.get(address)).text)
        assert "Not cancelled: the carrier has the parcel" in page

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


def test_staff_are_not_offered_to_cancel_a_parcel_on_its_way(
    database_url: str,
) -> None:
    async def body(setup: Setup) -> None:
        carrier = await make_carrier(setup, CarrierTrackingMode.PUSH_FAT)
        shipment = await labelled_shipment(setup)
        await _scan(setup, carrier, shipment)
        await drain(setup)
        api = setup.wired.control
        address = f"http://mor/staff/shipments/{shipment_public_id(shipment.id)}"
        page = (await api.get(address)).text
        assert "Too late: the carrier has the parcel." in page
        assert 'value="ask"' not in page
        late = await api.post(
            f"{address}/cancel", data={"step": "ask"}, headers=SAME_SITE
        )
        assert "not+cancelled" in late.headers["location"]

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))
