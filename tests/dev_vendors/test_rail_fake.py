"""The fake rail keeps the promises the payout tests rely on."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime

import httpx2
import pytest

import mor.dev_vendors.connection
from mor.dev_vendors.rail import SIGNATURE_HEADER, make_app, sign
from tests.helpers import count_rows, never_answer


NOW = datetime(2026, 11, 25, 9, 30, tzinfo=UTC)
ACCOUNT = "/_fake/rail/acct"
TRANSFER = {
    "reference": "ref-1",
    "amount": "50.00",
    "currency": "SGD",
    "method": "local_transfer",
    "holder": "Synthetic Co",
    "bank": "Test Bank",
    "account_number": "0123456789",
}
KEY = {"Idempotency-Key": "key-1"}


def _run(
    url: str,
    keyed: bool,
    body: Callable[[httpx2.AsyncClient, list[httpx2.Request]], Awaitable[None]],
) -> None:
    """`body` with the fake's API and the webhooks it sent, each answered 200."""
    heard: list[httpx2.Request] = []

    def receive(request: httpx2.Request) -> httpx2.Response:
        heard.append(request)
        return httpx2.Response(200)

    async def scenario() -> None:
        outgoing = httpx2.AsyncClient(transport=httpx2.MockTransport(receive))
        connect = mor.dev_vendors.connection.connect
        app = make_app(url, connect, outgoing, lambda: NOW, never_answer)
        async with (
            outgoing,
            httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app), base_url="http://fake"
            ) as http,
        ):
            setup = await http.post(
                f"{ACCOUNT}/setup",
                json={
                    "keyed": keyed,
                    "webhook_url": "http://mor/webhook",
                    "webhook_secret": "secret",
                },
            )
            assert setup.status_code == 204, setup.text
            await body(http, heard)

    asyncio.run(scenario())


@pytest.mark.parametrize(("keyed", "left"), [(True, 1), (False, 2)])
def test_only_an_account_with_keys_makes_a_repeated_transfer_once(
    database_url: str, keyed: bool, left: int
) -> None:
    async def body(http: httpx2.AsyncClient, _heard: list[httpx2.Request]) -> None:
        for _ in range(2):
            made = await http.post(f"{ACCOUNT}/transfers", json=TRANSFER, headers=KEY)
            assert made.status_code == 201, made.text
        found = await http.get(f"{ACCOUNT}/transfers", params={"reference": "ref-1"})
        assert len(found.json()["transfers"]) == left

    _run(database_url, keyed, body)


@pytest.mark.parametrize(
    ("fault", "status", "left"),
    [
        ("fail_500", 500, 0),
        ("fail_500_after_work", 500, 1),
        ("account_refused", 422, 0),
    ],
)
def test_a_fault_is_met_once(
    database_url: str, fault: str, status: int, left: int
) -> None:
    async def body(http: httpx2.AsyncClient, _heard: list[httpx2.Request]) -> None:
        scripted = {"account": "acct", "fault": fault}
        assert (await http.post("/_fake/rail/fault", json=scripted)).status_code == 204
        met = await http.post(f"{ACCOUNT}/transfers", json=TRANSFER, headers=KEY)
        assert met.status_code == status
        rows = "SELECT count(*) FROM fake_vendor.rail_fake_transfer"
        assert await count_rows(database_url, rows) == left
        after = await http.post(f"{ACCOUNT}/transfers", json=TRANSFER, headers=KEY)
        assert after.status_code == 201

    _run(database_url, True, body)


def test_a_transfer_ends_only_as_a_transfer_can_and_each_end_is_pushed_signed(
    database_url: str,
) -> None:
    async def body(http: httpx2.AsyncClient, heard: list[httpx2.Request]) -> None:
        made = await http.post(f"{ACCOUNT}/transfers", json=TRANSFER, headers=KEY)
        page = f"{ACCOUNT}/transfers/{made.json()['transfer']['id']}"
        for outcome, status in (
            ("returned", 409),
            ("paid", 200),
            ("failed", 409),
            ("returned", 200),
            ("paid", 409),
        ):
            ended = await http.post(f"{page}/release", json={"outcome": outcome})
            assert ended.status_code == status, (outcome, ended.text)
        kinds = [event["kind"] for event in (await http.get(page)).json()["events"]]
        assert kinds == ["paid", "returned"]
        assert len(heard) == 2
        for request in heard:
            assert request.headers[SIGNATURE_HEADER] == sign("secret", request.content)
        await http.post(f"{ACCOUNT}/events/redeliver")
        # The newest first.
        assert [r.content for r in heard[2:]] == [heard[1].content, heard[0].content]

    _run(database_url, True, body)
