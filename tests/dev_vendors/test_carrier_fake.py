"""The fake carrier's tracking: scripts released on request, signed pushes
and the tracking page per label (docs/design-shipments.md §3)."""

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import httpx2
import msgspec
import pytest

import mor.dev_vendors.connection
from mor.dates import parse_instant
from mor.dev_vendors.carrier import (
    AHEAD,
    SIGNATURE_HEADER,
    FatWebhook,
    ThinWebhook,
    make_app,
    sign,
)
from tests.helpers import NO_HTTP, never_answer


NOW = datetime(2027, 1, 1, 9, 0, tzinfo=UTC)
A = "/_fake/carrier/keyed/acct"
SECRET = "whsec-test"


def _client(
    database_url: str,
    outgoing: httpx2.AsyncClient = NO_HTTP,
    clock: Callable[[], datetime] = lambda: NOW,
) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(
        transport=httpx2.ASGITransport(
            app=make_app(
                database_url,
                mor.dev_vendors.connection.connect,
                outgoing,
                clock,
                never_answer,
            )
        ),
        base_url="http://fake",
    )


def _receiving(
    received: list[httpx2.Request], statuses: list[int]
) -> httpx2.AsyncClient:
    """Our side as the fake sees it: records each push and answers the
    next planned status, then 200."""

    def answer(request: httpx2.Request) -> httpx2.Response:
        received.append(request)
        if statuses:
            return httpx2.Response(statuses.pop(0))
        return httpx2.Response(200)

    return httpx2.AsyncClient(transport=httpx2.MockTransport(answer))


def _party(line1: str, country: str) -> dict[str, str | None]:
    return {
        "name": "Lan Nguyen",
        "email": "lan@example.test",
        "phone": "+6500000000",
        "line1": line1,
        "line2": None,
        "city": "Singapore",
        "region": None,
        "postcode": "018956",
        "country": country,
    }


def _book_body(line1: str) -> dict[str, object]:
    return {
        "reference": "shp-1",
        "service": "FAKE-EXPRESS",
        "shipper": _party("2 Workshop Lane", "VN"),
        "receiver": _party(line1, "SG"),
        "parcel": {"weight_g": 400, "length_mm": 300, "width_mm": 200, "height_mm": 50},
        "incoterm": "dap",
        "items": [
            {
                "description": "Cotton shirt",
                "hs_code": "620520",
                "origin": "VN",
                "quantity": 1,
                "value_minor": 2500,
                "currency": "SGD",
            }
        ],
    }


async def _book(http: httpx2.AsyncClient, line1: str = "1 Test Street") -> str:
    response = await http.post(
        f"{A}/shipments",
        json=_book_body(line1),
        headers={"Idempotency-Key": f"key-{line1}"},
    )
    assert response.status_code == 201, response.text
    return response.json()["tracking_number"]


async def _release(
    http: httpx2.AsyncClient, tracking_number: str, **extra: object
) -> httpx2.Response:
    return await http.post(
        f"{A}/events/release", json={"tracking_number": tracking_number, **extra}
    )


async def _codes(http: httpx2.AsyncClient, tracking_number: str) -> list[str]:
    page = await http.get(f"{A}/tracking?tracking_number={tracking_number}")
    codes: list[str] = []
    for event in page.json()["events"]:
        codes.append(event["code"])
    return codes


def test_a_label_plays_its_script_one_event_at_a_time(database_url: str) -> None:
    now = [NOW]

    async def scenario() -> None:
        async with _client(database_url, clock=lambda: now[0]) as http:
            tracking_number = await _book(http)
            for _ in range(6):
                now[0] += timedelta(hours=2)
                released = await _release(http, tracking_number)
                assert released.status_code == 200
                assert released.json()["released"][0]["push"] == "not_subscribed"
            done = await _release(http, tracking_number)
            page = await http.get(f"{A}/tracking?tracking_number={tracking_number}")
        assert done.status_code == 409
        assert done.json()["error"] == "script_done"
        codes: list[str] = []
        occurred: list[datetime] = []
        for event in page.json()["events"]:
            codes.append(event["code"])
            moment = parse_instant(event["occurred_at"])
            assert moment is not None, event
            occurred.append(moment)
        assert codes == [
            "picked_up",
            "in_transit",
            "customs_hold",
            "customs_released",
            "out_for_delivery",
            "delivered",
        ]
        # Each happened as it was released.
        assert occurred == [NOW + timedelta(hours=2 * n) for n in range(1, 7)]

    asyncio.run(scenario())


def test_the_address_line_picks_the_script(database_url: str) -> None:
    async def scenario() -> dict[str, list[str]]:
        found: dict[str, list[str]] = {}
        async with _client(database_url) as http:
            for script in ("LOST", "FOUND", "DESTROY", "RETURN", "WITHDRAW"):
                line1 = f"{script} 3 Street"
                tracking_number = await _book(http, line1)
                await _release(http, tracking_number, all=True)
                found[script] = await _codes(http, tracking_number)
        return found

    assert asyncio.run(scenario()) == {
        "LOST": ["picked_up", "in_transit", "lost"],
        "FOUND": ["picked_up", "in_transit", "lost", "delivered"],
        "DESTROY": ["picked_up", "in_transit", "out_for_delivery", "destroyed"],
        "RETURN": [
            "picked_up",
            "in_transit",
            "customs_hold",
            "return_started",
            "returned",
        ],
        "WITHDRAW": [
            "picked_up",
            "in_transit",
            "delivered",
            "delivery_corrected",
            "out_for_delivery",
            "delivered",
        ],
    }


async def _occurred(
    http: httpx2.AsyncClient, tracking_number: str
) -> dict[str, datetime]:
    page = await http.get(f"{A}/tracking?tracking_number={tracking_number}")
    found: dict[str, datetime] = {}
    for event in page.json()["events"]:
        moment = parse_instant(event["occurred_at"])
        assert moment is not None, event
        found[event["code"]] = moment
    return found


def test_a_step_released_out_of_turn_arrives_before_earlier_ones(
    database_url: str,
) -> None:
    now = [NOW]

    async def scenario() -> None:
        async with _client(database_url, clock=lambda: now[0]) as http:
            tracking_number = await _book(http)
            now[0] += timedelta(hours=3)
            await _release(http, tracking_number, step=2)
            again = await _release(http, tracking_number, step=2)
            now[0] += timedelta(hours=3)
            await _release(http, tracking_number, all=True)
            codes = await _codes(http, tracking_number)
            occurred = await _occurred(http, tracking_number)
        assert again.status_code == 409
        assert again.json()["error"] == "already_released"
        assert codes[:3] == ["customs_hold", "picked_up", "in_transit"]
        # Between booking and the hold, and between the hold and the release.
        assert occurred == {
            "picked_up": NOW + timedelta(hours=1),
            "in_transit": NOW + timedelta(hours=2),
            "customs_hold": NOW + timedelta(hours=3),
            "customs_released": NOW + timedelta(hours=4),
            "out_for_delivery": NOW + timedelta(hours=5),
            "delivered": NOW + timedelta(hours=6),
        }

    asyncio.run(scenario())


def test_a_release_dated_ahead_moves_only_its_own_events(database_url: str) -> None:
    now = [NOW]

    async def scenario() -> dict[str, datetime]:
        async with _client(database_url, clock=lambda: now[0]) as http:
            tracking_number = await _book(http)
            now[0] += timedelta(hours=1)
            await _release(http, tracking_number, dated_ahead=True)
            now[0] += timedelta(hours=1)
            await _release(http, tracking_number)
            return await _occurred(http, tracking_number)

    assert asyncio.run(scenario()) == {
        "picked_up": NOW + timedelta(hours=1) + AHEAD,
        "in_transit": NOW + timedelta(hours=2),
    }


@pytest.mark.parametrize(
    ("flavour", "call"),
    [
        ("keyed", "cancel"),
        ("cancellable", "cancel"),
        ("keyed", "cancel-by-phone"),
        ("plain", "cancel-by-phone"),
    ],
)
def test_a_label_is_cancelled_until_the_carrier_has_its_parcel(
    database_url: str, flavour: str, call: str
) -> None:
    async def scenario() -> None:
        account = f"/_fake/carrier/{flavour}/acct"
        async with _client(database_url) as http:
            labels: list[str] = []
            for key in ("k-1", "k-2"):
                made = await http.post(
                    f"{account}/shipments",
                    json=_book_body("1 Test Street"),
                    headers={"Idempotency-Key": key},
                )
                labels.append(f"{account}/shipments/{made.json()['tracking_number']}")
            unsent, sent = labels
            # Cancelled twice stays cancelled, also once its parcel was handed over.
            assert (await http.post(f"{unsent}/{call}")).status_code == 200
            for label in labels:
                scanned = await http.post(
                    f"{account}/events/release",
                    json={"tracking_number": label.rpartition("/")[2]},
                )
                assert scanned.status_code == 200, scanned.text
            assert (await http.post(f"{unsent}/{call}")).status_code == 200
            refused = await http.post(f"{sent}/{call}")
            assert refused.status_code == 409
            assert refused.json()["error"] == "not_cancellable"
            assert (await http.post(f"{sent}0/{call}")).status_code == 404

    asyncio.run(scenario())


def test_a_carrier_without_the_call_cancels_nothing_by_it(database_url: str) -> None:
    async def scenario() -> None:
        async with _client(database_url) as http:
            made = await http.post(
                "/_fake/carrier/plain/acct/shipments", json=_book_body("1 Test Street")
            )
            label = made.json()["tracking_number"]
            refused = await http.post(
                f"/_fake/carrier/plain/acct/shipments/{label}/cancel"
            )
            assert refused.status_code == 405

    asyncio.run(scenario())


def test_an_unknown_label_or_another_accounts_releases_nothing(
    database_url: str,
) -> None:
    async def scenario() -> None:
        async with _client(database_url) as http:
            tracking_number = await _book(http)
            elsewhere = await http.get(
                f"/_fake/carrier/keyed/other/tracking?tracking_number={tracking_number}"
            )
            unknown = await _release(http, "FK999")
        assert elsewhere.status_code == 404
        assert unknown.status_code == 404

    asyncio.run(scenario())


def test_a_subscribed_account_gets_signed_fat_and_thin_pushes(
    database_url: str,
) -> None:
    received: list[httpx2.Request] = []

    async def scenario() -> ThinWebhook:
        async with _client(database_url, _receiving(received, [])) as http:
            await http.post(
                f"{A}/webhooks",
                json={"url": "http://us/hook", "secret": SECRET, "payload": "fat"},
            )
            tracking_number = await _book(http)
            await _release(http, tracking_number)
            await http.post(
                f"{A}/webhooks",
                json={"url": "http://us/hook", "secret": SECRET, "payload": "thin"},
            )
            released = await _release(http, tracking_number)
        second_id = released.json()["released"][0]["event"]["id"]
        return ThinWebhook(second_id, tracking_number)

    notice = asyncio.run(scenario())
    fat, thin = received
    for push in received:
        assert push.headers[SIGNATURE_HEADER] == sign(SECRET, push.content)
    fat_body = msgspec.json.decode(fat.content, type=FatWebhook)
    assert [event.code for event in fat_body.events] == ["picked_up"]
    assert msgspec.json.decode(thin.content, type=ThinWebhook) == notice


def test_a_push_twice_or_badly_signed_is_sent_as_asked(database_url: str) -> None:
    received: list[httpx2.Request] = []

    async def scenario() -> None:
        async with _client(database_url, _receiving(received, [])) as http:
            await http.post(
                f"{A}/webhooks",
                json={"url": "http://us/hook", "secret": SECRET, "payload": "fat"},
            )
            tracking_number = await _book(http)
            await _release(http, tracking_number, push="twice")
            await _release(http, tracking_number, push="bad_signature")

    asyncio.run(scenario())
    first, repeat, bad = received
    assert first.content == repeat.content
    assert bad.headers[SIGNATURE_HEADER] != sign(SECRET, bad.content)


def test_a_failed_push_is_pushed_again_on_redelivery(database_url: str) -> None:
    received: list[httpx2.Request] = []

    async def scenario() -> None:
        async with _client(database_url, _receiving(received, [500])) as http:
            await http.post(
                f"{A}/webhooks",
                json={"url": "http://us/hook", "secret": SECRET, "payload": "fat"},
            )
            tracking_number = await _book(http)
            released = await _release(http, tracking_number, all=True)
            first = await http.post(f"{A}/events/redeliver")
            second = await http.post(f"{A}/events/redeliver")
        pushes: list[str] = []
        for entry in released.json()["released"]:
            pushes.append(entry["push"])
        assert pushes == ["failed"] + ["delivered"] * 5
        assert first.json()["redelivered"] == 1
        assert second.json()["redelivered"] == 0

    asyncio.run(scenario())
    assert received[0].content == received[-1].content


def test_tracking_faults_apply_to_the_next_fetches(database_url: str) -> None:
    async def scenario() -> None:
        async with _client(database_url) as http:
            tracking_number = await _book(http)
            await _release(http, tracking_number)
            for fault in ["fail_500", "timeout_after_work"]:
                await http.post(
                    "/_fake/carrier/faults",
                    json={"operation": "track", "fault": fault},
                )
            url = f"{A}/tracking?tracking_number={tracking_number}"
            failed = await http.get(url)
            timed_out = False
            try:
                async with asyncio.timeout(0.2):
                    await http.get(url)
            except TimeoutError:
                timed_out = True
            fine = await http.get(url)
        assert failed.status_code == 500
        assert timed_out
        assert fine.status_code == 200

    asyncio.run(scenario())
