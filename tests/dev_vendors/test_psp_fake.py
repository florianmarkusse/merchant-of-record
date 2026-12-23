"""The fake PSP keeps the promises the fuzzers rely on."""

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import LiteralString

import httpx2
from postgresql_kit.connection import transaction
from postgresql_kit.rows import fetch_all, one_value

import mor.dev_vendors.connection
from mor.db.connect import connect
from mor.dev_vendors.psp import make_app
from tests.helpers import NO_HTTP, never_answer


NOW = datetime(2026, 11, 25, 9, 30, tzinfo=UTC)


def _client(database_url: str) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(
        transport=httpx2.ASGITransport(
            app=make_app(
                database_url,
                mor.dev_vendors.connection.connect,
                NO_HTTP,
                lambda: NOW,
                never_answer,
            )
        ),
        base_url="http://fake",
    )


@dataclass(frozen=True)
class _SettledLine:
    reference: str


def test_a_cut_lists_payments_made_at_one_moment_in_the_order_they_were_made(
    database_url: str,
) -> None:
    # A fuzzer replays the same draws and must meet the same lines in the
    # same order; a reference is the caller's id, which has no order.
    references = [f"attempt-{number}" for number in (3, 7, 0, 5, 1, 6, 2, 4)]

    async def scenario() -> list[str]:
        async with _client(database_url) as http:
            setup = await http.post(
                "/_fake/psp/acct/setup", json={"capture": "sale", "keyed": False}
            )
            assert setup.status_code == 204, setup.text
            for reference in references:
                made = await http.post(
                    "/_fake/psp/acct/payments",
                    json={
                        "reference": reference,
                        "amount_minor": 1000,
                        "currency": "SGD",
                        "method": "card",
                        "return_url": "http://mor/c/back",
                    },
                )
                assert made.status_code == 201, made.text
                payment_id = made.json()["payment"]["id"]
                paid = await http.post(
                    f"/_fake/psp/acct/payments/{payment_id}/release",
                    json={"outcome": "paid"},
                )
                assert paid.status_code == 200, paid.text
            cut = await http.post("/_fake/psp/acct/settlements", json={})
            assert cut.status_code == 200, cut.text
        async with await connect(database_url) as conn:
            lines = await fetch_all(
                conn,
                "SELECT reference FROM fake_vendor.psp_fake_settlement_line"
                " ORDER BY seq",
                {},
                _SettledLine,
            )
            return [line.reference for line in lines]

    assert asyncio.run(scenario()) == references


async def _committed(database_url: str, sql: LiteralString) -> str:
    """What another connection sees now, without waiting for a lock."""
    async with await connect(database_url) as conn:
        return await one_value(conn, sql, {}, str)


def test_a_push_goes_out_once_its_news_is_committed(database_url: str) -> None:
    """A vendor's webhook is sent outside its own transaction: whoever gets it
    finds the payment as it says, and no lock is held while it is out."""
    seen: list[str] = []

    async def receive(request: httpx2.Request) -> httpx2.Response:
        seen.append(
            await _committed(
                database_url, "SELECT status::text FROM fake_vendor.psp_fake_payment"
            )
        )
        seen.append(
            await _committed(
                database_url, "SELECT push::text FROM fake_vendor.psp_fake_event"
            )
        )
        async with await connect(database_url) as conn, transaction(conn):
            await conn.execute(
                "SELECT 1 FROM fake_vendor.psp_fake_payment FOR UPDATE NOWAIT"
            )
            await conn.execute(
                "SELECT 1 FROM fake_vendor.psp_fake_event FOR UPDATE NOWAIT"
            )
        # Refused the first time, so the redelivery has one to send.
        return httpx2.Response(500 if len(seen) == 2 else 200)

    async def scenario() -> None:
        outgoing = httpx2.AsyncClient(transport=httpx2.MockTransport(receive))
        app = make_app(
            database_url,
            mor.dev_vendors.connection.connect,
            outgoing,
            lambda: NOW,
            never_answer,
        )
        async with (
            outgoing,
            httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app), base_url="http://fake"
            ) as http,
        ):
            setup = await http.post(
                "/_fake/psp/acct/setup",
                json={
                    "capture": "sale",
                    "keyed": False,
                    "webhook_url": "http://mor/webhook",
                    "webhook_secret": "whsec-test",
                    "webhook_payload": "full",
                },
            )
            assert setup.status_code == 204, setup.text
            made = await http.post(
                "/_fake/psp/acct/payments",
                json={
                    "reference": "attempt-1",
                    "amount_minor": 1000,
                    "currency": "SGD",
                    "method": "card",
                    "return_url": "http://mor/c/back",
                },
            )
            payment_id = made.json()["payment"]["id"]
            paid = await http.post(
                f"/_fake/psp/acct/payments/{payment_id}/release",
                json={"outcome": "paid"},
            )
            assert paid.status_code == 200, paid.text
            again = await http.post("/_fake/psp/acct/events/redeliver", json={})
            assert again.status_code == 200, again.text
        push = await _committed(
            database_url, "SELECT push::text FROM fake_vendor.psp_fake_event"
        )
        assert push == "delivered"
        assert again.json()["redelivered"] == 1

    asyncio.run(scenario())
    assert seen == ["captured", "failed", "captured", "failed"]
