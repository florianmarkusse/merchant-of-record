"""The test setup's seed (docs/design-test-setup.md §3), through our app and
the fakes in-process: what it writes, and that a second run changes nothing."""

import asyncio
import random
from datetime import UTC, datetime

from postgresql_kit.connection import transaction
from postgresql_kit.rows import one_value

from mor.audit import Actor, ActorKind
from mor.carriers.accounts import carrier_account
from mor.carriers.records import PriceExpiry
from mor.config import Environment, Settings
from mor.db.connect import connect
from mor.ids import ActorId, CarrierCode
from mor.markets.store import load_market
from mor.merchants.records import KeyEnv, NewKey
from mor.merchants.store import authenticate
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.payouts.records import PayoutCurrency, PayoutMethod
from mor.payouts.settings import payout_currencies, payout_rail, set_payout_currency
from mor.seed import (
    DEFAULT_PSP,
    SANDBOX_SHOP,
    SeedInProd,
    lock_seed,
    seed_bank_accounts,
    seed_carriers,
    seed_merchant,
    seed_payout_currencies,
    seed_psp_accounts,
    seed_shop_apps,
    set_up_fake_bank,
    set_up_fake_psp,
    set_up_fake_rails,
    set_up_fake_shops,
    subscribe_carrier_webhooks,
)
from tests.helpers import ENV, KEYS, count_rows, wire
from tests.quote.fixtures import live_market


NOW = datetime(2026, 11, 17, 9, 30, tzinfo=UTC)
# In-process, the host is ignored: the fakes and our app share one app.
SELF_URL = "http://mor"


def test_the_seed_is_refused_in_prod(database_url: str) -> None:
    async def body() -> None:
        settings = Settings(
            environment=Environment.PROD,
            database_url=database_url,
            self_url=SELF_URL,
            fake_psp_origin="http://psp.mor",
            storefront_origin="http://{slug}.shops.mor",
            secret_keys=KEYS,
        )
        async with await connect(database_url) as conn:
            assert await lock_seed(conn, settings) == SeedInProd()

    asyncio.run(body())


def test_each_routed_carrier_gets_one_account_at_the_fake(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body() -> None:
        settings = Settings(
            environment=ENV,
            database_url=database_url,
            self_url=SELF_URL,
            fake_psp_origin="http://psp.mor",
            storefront_origin="http://{slug}.shops.mor",
            secret_keys=KEYS,
        )
        async with await connect(database_url) as conn, transaction(conn):
            await load_market(
                conn,
                live_market(),
                "live",
                Actor(ActorKind.SYSTEM, ActorId("t")),
                NOW,
                rng,
            )
            first = await seed_carriers(conn, settings, NOW, rng)
            again = await seed_carriers(conn, settings, NOW, rng)
            account = await carrier_account(conn, CarrierCode("carrier"))
        assert not isinstance(first, SeedInProd)
        assert not isinstance(again, SeedInProd)
        assert [seeded.created for seeded in first] == [True]
        assert [seeded.created for seeded in again] == [False]
        assert account is not None
        assert account.base_url == "http://mor/_fake/carrier/keyed/sandbox-carrier"
        assert account.price_expiry == PriceExpiry.CARRIER_FIRST
        # It pushes, so the fake is told where; again only replaces it.
        wired = wire(database_url, lambda: NOW, lambda: rng)
        async with wired.http, wired.control:
            for seeded in (first, again):
                subscribed = await subscribe_carrier_webhooks(
                    wired.control, settings, seeded
                )
                assert subscribed is None
        webhooks = "SELECT count(*) FROM fake_vendor.carrier_webhook"
        assert await count_rows(database_url, webhooks) == 1

    asyncio.run(body())


def test_the_sandbox_merchant_gets_one_key_shown_once(
    database_url: str, rng: random.Random
) -> None:
    async def body() -> None:
        settings = Settings(
            environment=ENV,
            database_url=database_url,
            self_url=SELF_URL,
            fake_psp_origin="http://psp.mor",
            storefront_origin="http://{slug}.shops.mor",
            secret_keys=KEYS,
        )
        async with await connect(database_url) as conn, transaction(conn):
            first = await seed_merchant(conn, settings, NOW, rng)
            again = await seed_merchant(conn, settings, NOW, rng)
            assert isinstance(first, NewKey) and again is None
            found = await authenticate(conn, f"Bearer {first.text}", KeyEnv.TEST)
            refused = await seed_merchant(
                conn,
                Settings(
                    environment=Environment.PROD,
                    database_url=database_url,
                    self_url=SELF_URL,
                    fake_psp_origin="http://psp.mor",
                    storefront_origin="http://{slug}.shops.mor",
                    secret_keys=KEYS,
                ),
                NOW,
                rng,
            )
        assert found is not None and found.merchant.display_name == "Sandbox Shop"
        assert isinstance(refused, SeedInProd)
        assert await count_rows(database_url, "SELECT count(*) FROM merchant") == 1
        assert await count_rows(database_url, "SELECT count(*) FROM product") == 2
        assert await count_rows(database_url, "SELECT count(*) FROM merchant_box") == 2

    asyncio.run(body())


def test_psp_accounts_are_seeded_once_per_wiring_with_one_default_route(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body() -> None:
        wired = wire(database_url, lambda: NOW, lambda: rng)
        settings = Settings(
            environment=ENV,
            database_url=database_url,
            self_url=SELF_URL,
            fake_psp_origin="http://psp.mor",
            storefront_origin="http://{slug}.shops.mor",
            secret_keys=KEYS,
        )
        try:
            names: set[str] = set()
            for _ in range(2):
                async with await connect(database_url) as conn, transaction(conn):
                    accounts = await seed_psp_accounts(conn, settings, NOW, rng)
                    assert not isinstance(accounts, SeedInProd)
                assert await set_up_fake_psp(wired.control, settings, accounts) is None
                names = {account.name for account in accounts}
            assert len(names) == 12
            async with await connect(database_url) as conn:
                routed = await one_value(
                    conn,
                    "SELECT a.name FROM psp_route r"
                    " JOIN psp_account a ON a.id = r.psp_account_id",
                    {},
                    str,
                )
                assert routed == DEFAULT_PSP
            # Both ways a refund can go: at once, or when the sandbox page says so.
            waiting = await count_rows(
                database_url,
                "SELECT count(*) FROM fake_vendor.psp_fake_account"
                " WHERE refunds = 'pending'",
            )
            assert waiting == len(names) // 2
            cur_count = await wired.control.get(
                f"{SELF_URL}/_fake/psp/{DEFAULT_PSP}/payments?reference=none"
            )
            assert cur_count.json() == {"payments": []}
        finally:
            await wired.http.aclose()
            await wired.control.aclose()

    asyncio.run(body())


def test_a_bank_account_per_currency_is_seeded_once_with_every_psp_paying_in(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body() -> None:
        wired = wire(database_url, lambda: NOW, lambda: rng)
        settings = Settings(
            environment=ENV,
            database_url=database_url,
            self_url=SELF_URL,
            fake_psp_origin="http://psp.mor",
            storefront_origin="http://{slug}.shops.mor",
            secret_keys=KEYS,
        )
        try:
            psp_count = 0
            bank_count = 0
            for _ in range(2):
                async with await connect(database_url) as conn, transaction(conn):
                    psps = await seed_psp_accounts(conn, settings, NOW, rng)
                    assert not isinstance(psps, SeedInProd)
                    banks = await seed_bank_accounts(conn, settings, psps, [], NOW, rng)
                    assert not isinstance(banks, SeedInProd)
                assert await set_up_fake_psp(wired.control, settings, psps) is None
                assert await set_up_fake_bank(wired.control, banks, psps) is None
                psp_count = len(psps)
                bank_count = len(banks)
            assert bank_count == len(Currency)
            assert await count_rows(
                database_url, "SELECT count(*) FROM bank_account"
            ) == len(Currency)
            assert (
                await count_rows(
                    database_url, "SELECT count(*) FROM psp_payout_destination"
                )
                == len(Currency) * psp_count
            )
            assert (
                await count_rows(
                    database_url,
                    "SELECT count(*) FROM fake_vendor.bank_fake_destination",
                )
                == len(Currency) * psp_count
            )
            assert await count_rows(
                database_url, "SELECT count(*) FROM bank_cursor"
            ) == len(Currency)
        finally:
            await wired.http.aclose()
            await wired.control.aclose()

    asyncio.run(body())


def test_the_psp_seed_is_refused_in_prod(database_url: str, rng: random.Random) -> None:
    async def body() -> None:
        async with await connect(database_url) as conn:
            result = await seed_psp_accounts(
                conn,
                Settings(
                    environment=Environment.PROD,
                    database_url=database_url,
                    self_url=SELF_URL,
                    fake_psp_origin="http://psp.mor",
                    storefront_origin="http://{slug}.shops.mor",
                    secret_keys=KEYS,
                ),
                NOW,
                rng,
            )
        assert isinstance(result, SeedInProd)

    asyncio.run(body())


def test_our_app_is_seeded_once_per_way_to_get_tokens_and_opens_as_the_sandbox_shop(
    database_url: str, rng: random.Random
) -> None:
    async def body() -> None:
        wired = wire(database_url, lambda: NOW, lambda: rng)
        settings = Settings(
            environment=ENV,
            database_url=database_url,
            self_url=SELF_URL,
            fake_psp_origin="http://psp.mor",
            storefront_origin="http://{slug}.shops.mor",
            secret_keys=KEYS,
        )
        async with wired.http, wired.control:
            opened: list[str] = []
            for _ in range(2):
                async with await connect(database_url) as conn, transaction(conn):
                    await seed_merchant(conn, settings, NOW, rng)
                    apps = await seed_shop_apps(conn, settings, NOW, rng)
                    assert not isinstance(apps, SeedInProd)
                assert await set_up_fake_shops(wired.control, settings, apps) is None
                for app in apps:
                    session = await wired.control.post(
                        f"{app.base_url}/{SANDBOX_SHOP}/open", json={"person": "p"}
                    )
                    answer = await wired.control.post(
                        f"{SELF_URL}/shops/{app.id}/open",
                        headers={
                            "authorization": f"Bearer {session.json()['session_token']}"
                        },
                    )
                    assert answer.status_code == 200, answer.text
                    opened.append(answer.json()["merchant"])
        assert len(opened) == 6
        assert len(set(opened)) == 1
        assert await count_rows(database_url, "SELECT count(*) FROM merchant") == 1
        assert await count_rows(database_url, "SELECT count(*) FROM shop_app") == 3

    asyncio.run(body())


def test_each_payout_currency_gets_a_rail_even_one_from_before_there_were_any(
    database_url: str, rng: random.Random
) -> None:
    async def body() -> None:
        settings = Settings(
            environment=ENV,
            database_url=database_url,
            self_url=SELF_URL,
            fake_psp_origin="http://psp.mor",
            storefront_origin="http://{slug}.shops.mor",
            secret_keys=KEYS,
        )
        old = PayoutCurrency(
            PayoutMethod.LOCAL_TRANSFER,
            minimum=Money(2_000_000, Currency.VND),
            transfer_fee=Money(5_000, Currency.VND),
        )
        async with await connect(database_url) as conn, transaction(conn):
            actor = Actor(ActorKind.SYSTEM, ActorId("t"))
            await set_payout_currency(conn, old, None, actor, NOW)
            first = await seed_payout_currencies(conn, settings, NOW, rng)
            rails = await seed_payout_currencies(conn, settings, NOW, rng)
            assert not isinstance(rails, SeedInProd)
            assert rails == first
            assert len(rails) == 2
            # The old row's terms stay.
            assert (await payout_currencies(conn))[Currency.VND] == old
            rail = await payout_rail(conn, Currency.VND)
            assert rail is not None
            assert rail.most_per_transfer == Money(499_999_999, Currency.VND)
            assert await payout_rail(conn, Currency.USD) is not None
            banks = await seed_bank_accounts(conn, settings, [], rails, NOW, rng)
            assert not isinstance(banks, SeedInProd)
        rows = "SELECT count(*) FROM payout_currency"
        assert await count_rows(database_url, rows) == 3
        wired = wire(database_url, lambda: NOW, lambda: rng)
        async with wired.http, wired.control:
            assert await set_up_fake_bank(wired.control, banks, []) is None
            assert (
                await set_up_fake_rails(wired.control, settings, rails, banks) is None
            )
        accounts = "SELECT count(*) FROM fake_vendor.rail_fake_account"
        assert await count_rows(database_url, accounts) == 2
        shown = "SELECT count(*) FROM rail_bank_account"
        assert await count_rows(database_url, shown) == 2 * len(Currency)
        theirs = "SELECT count(*) FROM fake_vendor.rail_fake_bank"
        assert await count_rows(database_url, theirs) == 2 * len(Currency)

    asyncio.run(body())
