"""The test setup's page (docs/design-test-setup.md §4), through our app and
the fakes in-process: it shows the seeded accounts, and a cross-site or
malformed POST is refused. What its buttons do is in
`tests/settlement/test_settlement_pages.py` and `tests/bank/test_bank_pages.py`."""

import asyncio
import random
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime

from postgresql_kit.connection import transaction

from mor.config import Settings
from mor.db.connect import connect
from mor.psp.port import PspAccount
from mor.seed import (
    SeedInProd,
    seed_bank_accounts,
    seed_psp_accounts,
    set_up_fake_psp,
)
from tests.helpers import ENV, KEYS, Wired, count_rows, wire


NOW = datetime(2026, 11, 17, 9, 30, tzinfo=UTC)
SELF_URL = "http://mor"
CUT = f"{SELF_URL}/_fake/sandbox/settlement"


async def _with_seed(
    url: str,
    rng: random.Random,
    body: Callable[[Wired, list[PspAccount]], Awaitable[None]],
) -> None:
    wired = wire(url, lambda: NOW, lambda: rng)
    async with wired.http, wired.control:
        settings = Settings(
            environment=ENV,
            database_url=url,
            self_url=SELF_URL,
            fake_psp_origin="http://psp.mor",
            storefront_origin="http://{slug}.shops.mor",
            secret_keys=KEYS,
        )
        async with await connect(url) as conn, transaction(conn):
            psps = await seed_psp_accounts(conn, settings, NOW, rng)
            assert not isinstance(psps, SeedInProd)
            banks = await seed_bank_accounts(conn, settings, psps, [], NOW, rng)
            assert not isinstance(banks, SeedInProd)
        assert await set_up_fake_psp(wired.control, settings, psps) is None
        await body(wired, psps)


def test_the_page_lists_every_seeded_account(
    database_url: str, rng: random.Random
) -> None:
    async def body(wired: Wired, psps: list[PspAccount]) -> None:
        response = await wired.control.get(f"{SELF_URL}/_fake/")
        assert response.status_code == 200
        for account in psps:
            assert account.name in response.text
        assert "sandbox-bank-sgd" in response.text
        assert "No accounts" not in response.text

    asyncio.run(_with_seed(database_url, rng, body))


def test_the_page_of_an_empty_database_says_to_seed_it(
    database_url: str, rng: random.Random
) -> None:
    async def body() -> None:
        wired = wire(database_url, lambda: NOW, lambda: rng)
        async with wired.http, wired.control:
            response = await wired.control.get(f"{SELF_URL}/_fake/")
        assert response.status_code == 200
        assert "No accounts" in response.text

    asyncio.run(body())


def test_a_cross_site_post_is_refused_and_changes_nothing(
    database_url: str, rng: random.Random
) -> None:
    async def body(wired: Wired, psps: list[PspAccount]) -> None:
        form = {"account_id": str(psps[0].id), "fault": "unknown_type"}
        for headers in ({"Origin": "http://evil.example"}, {}):
            response = await wired.control.post(CUT, data=form, headers=headers)
            assert response.status_code == 403
        cuts = "SELECT count(*) FROM fake_vendor.psp_fake_settlement_batch"
        assert await count_rows(database_url, cuts) == 0

    asyncio.run(_with_seed(database_url, rng, body))


def test_a_malformed_form_is_answered_400(
    database_url: str, rng: random.Random
) -> None:
    async def body(wired: Wired, psps: list[PspAccount]) -> None:
        headers = {"Origin": SELF_URL}
        for form in (
            {"account_id": "nope"},
            {"account_id": str(psps[0].id), "fault": "no such fault"},
        ):
            response = await wired.control.post(CUT, data=form, headers=headers)
            assert response.status_code == 400

    asyncio.run(_with_seed(database_url, rng, body))
