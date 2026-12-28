"""The merchant API through its edge (docs/design-quote.md §5, 4d-1):
requests in, responses and rows out, on the synthetic quote market.
Every merchant, key and line here is made up."""

import asyncio
import json
import random
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta

import httpx2
import postgresql_kit.connection
import pytest
from conventions_core.json_utils import get_nested_safe, loads
from postgresql_kit.connection import Connect, transaction

from mor.audit import Actor, ActorKind
from mor.carriers.accounts import create_carrier_account
from mor.carriers.records import CarrierProvider, PriceExpiry
from mor.config import Environment, Settings
from mor.db.connect import connect
from mor.ids import (
    ActorId,
    CarrierCode,
    CountryCode,
    GoodsCategory,
    HsCode,
    MerchantSku,
)
from mor.markets.records import Category, MarketSet
from mor.markets.store import load_market
from mor.merchants.classifications import classify
from mor.merchants.records import KeyEnv, Merchant
from mor.merchants.ship_from import set_ship_from
from mor.merchants.store import create_api_key, create_merchant, revoke_api_key
from mor.messaging.worker import drain_once
from mor.provider_accounts import ProviderAccountKind
from mor.public_ids import merchant_public_id
from mor.web.main import make_app
from tests.helpers import ENV, KEYS, NO_HTTP, VENDOR_TIMEOUT, count_rows, wire
from tests.quote.fixtures import SHIPPING, WAREHOUSE, live_market, quote_market
from tests.races import new_race, run_race, turns_from, waited_at_a_lock


NOW = datetime(2026, 11, 18, 9, 30, tzinfo=UTC)
ACTOR = Actor(ActorKind.SYSTEM, ActorId("test"))
PARCEL = {"weight_g": 1000, "length_mm": 200, "width_mm": 150, "height_mm": 100}
LINE = {
    "name": "Linen shirt",
    "quantity": 2,
    "unit_price": {"amount_minor": 2500, "currency": "SGD"},
    "category": "apparel",
    "customs": {
        "description": "Men's linen shirt, woven",
        "origin_country": "VN",
        "weight_g": 300,
        "hs_code": "610910",
    },
    "merchant_sku": "LIN-01",
}
UNCLASSIFIED_LINE = LINE | {"merchant_sku": "NEW-01"}
SESSION = {
    "lines": [LINE],
    "parcel": PARCEL,
    "return_url": "https://shop.example/thanks",
    "cancel_url": "https://shop.example/cart",
    "merchant_reference": "order-1042",
}


# How many orders of five requests at once are tried.
RACES = 5


@dataclass(frozen=True)
class Shop:
    merchant: Merchant
    key: str


async def _shop(
    url: str,
    rng: random.Random,
    market: MarketSet | None = None,
    daily_vendor_asks: int = 100,
    name: str = "Test Shop",
    ships_from: bool = True,
) -> Shop:
    """A merchant with a key; unless told otherwise, its ship-from address
    set and LINE's SKU classified as the merchant's own code says."""
    async with await connect(url) as conn, transaction(conn):
        if market is not None:
            await load_market(conn, market, "test", ACTOR, NOW, rng)
        seller = await create_merchant(
            conn,
            f"{name} Co.",
            name,
            CountryCode("VN"),
            daily_vendor_asks,
            ACTOR,
            NOW,
            rng,
        )
        if ships_from:
            await set_ship_from(conn, seller.id, WAREHOUSE, ACTOR, NOW, rng)
        await classify(
            conn, seller.id, MerchantSku("LIN-01"), HsCode("610910"), ACTOR, NOW, rng
        )
        key = await create_api_key(conn, seller.id, KeyEnv.TEST, NOW, rng)
    return Shop(seller, key.text)


async def _call(
    url: str,
    method: str,
    path: str,
    key: str | None,
    rng: random.Random,
    body: object = None,
    idempotency_key: str | None = None,
    environment: Environment = Environment.TEST,
    now: datetime = NOW,
    open_connection: Connect = postgresql_kit.connection.connect,
) -> httpx2.Response:
    app = make_app(
        Settings(
            environment=environment,
            database_url=url,
            self_url="http://mor",
            fake_psp_origin="http://psp.mor",
            storefront_origin="http://{slug}.shops.mor",
            secret_keys=KEYS,
        ),
        None,
        lambda: now,
        lambda: rng,
        open_connection,
        NO_HTTP,
    )
    headers: dict[str, str] = {}
    if key is not None:
        headers["authorization"] = f"Bearer {key}"
    if idempotency_key is not None:
        headers["idempotency-key"] = idempotency_key
    content = b""
    if isinstance(body, bytes):
        content = body
    elif body is not None:
        content = json.dumps(body).encode()
    transport = httpx2.ASGITransport(app=app)
    async with httpx2.AsyncClient(transport=transport) as client:
        return await client.request(
            method, f"http://mor{path}", headers=headers, content=content
        )


def _error(response: httpx2.Response) -> dict[str, str | None]:
    body = response.json()
    assert set(body) == {"error"}, body
    error = body["error"]
    assert set(error) == {"type", "code", "message", "param"}, error
    return error


@dataclass(frozen=True)
class _Answer:
    status: int
    content: bytes


def test_every_failed_authentication_gets_the_same_answer(
    database_url: str, rng: random.Random
) -> None:
    async def body() -> None:
        shop = await _shop(database_url, rng, quote_market())
        async with await connect(database_url) as conn, transaction(conn):
            live = await create_api_key(conn, shop.merchant.id, KeyEnv.LIVE, NOW, rng)
            revoked = await create_api_key(
                conn, shop.merchant.id, KeyEnv.TEST, NOW, rng
            )
            await revoke_api_key(conn, revoked.id, NOW)
        parts = shop.key.split("_")
        wrong_secret = "_".join(parts[:3] + ["a" * len(parts[3])])
        unknown_id = "_".join(parts[:2] + ["aaaaaaaaaaaaa", parts[3]])
        answers: list[_Answer] = []
        for key in (
            None,
            "nonsense",
            wrong_secret,
            unknown_id,
            live.text,
            revoked.text,
        ):
            response = await _call(
                database_url, "GET", f"/v1/checkout_sessions/cs_{'0' * 32}", key, rng
            )
            answers.append(_Answer(response.status_code, response.content))
        assert len(set(answers)) == 1, answers
        assert answers[0].status == 401
        error_code = get_nested_safe(loads(answers[0].content), ["error", "code"])
        assert error_code == "authentication_failed"

    asyncio.run(body())


def test_a_session_is_stored_as_sent_and_read_back(
    database_url: str, rng: random.Random
) -> None:
    async def body() -> None:
        shop = await _shop(database_url, rng, quote_market())
        created = await _call(
            database_url, "POST", "/v1/checkout_sessions", shop.key, rng, SESSION, "k-1"
        )
        assert created.status_code == 201, created.text
        session = created.json()
        assert session["id"].startswith("cs_")
        assert session["state"] == "open"
        assert session["url"] == f"http://mor/c/{session['id']}"
        assert session["merchant"] == f"mer_{shop.merchant.id.hex}"
        assert session["created_at"] == "2026-11-18T09:30:00Z"
        assert session["expires_at"] == "2026-11-19T09:30:00Z"
        assert session["lines"] == [LINE | {"classification": {"hs_code": "610910"}}]
        assert session["parcel"] == PARCEL
        assert session["merchant_reference"] == "order-1042"

        read = await _call(
            database_url, "GET", f"/v1/checkout_sessions/{session['id']}", shop.key, rng
        )
        assert read.status_code == 200
        assert read.json() == session
        assert (
            await count_rows(database_url, "SELECT count(*) FROM checkout_session") == 1
        )
        facts = await count_rows(
            database_url,
            "SELECT count(*) FROM outbox"
            " WHERE message_type = 'checkout_session_created'",
        )
        assert facts == 1

    asyncio.run(body())


def test_another_merchants_session_does_not_exist_for_you(
    database_url: str, rng: random.Random
) -> None:
    async def body() -> None:
        shop = await _shop(database_url, rng, quote_market())
        other = await _shop(database_url, rng, name="Other Shop")
        created = await _call(
            database_url, "POST", "/v1/checkout_sessions", shop.key, rng, SESSION, "k-1"
        )
        session_id = created.json()["id"]
        for key, path in (
            (other.key, f"/v1/checkout_sessions/{session_id}"),
            (shop.key, f"/v1/checkout_sessions/cs_{uuid.UUID(int=1).hex}"),
            (shop.key, "/v1/checkout_sessions/not-an-id"),
        ):
            response = await _call(database_url, "GET", path, key, rng)
            assert response.status_code == 404
            assert _error(response)["code"] == "not_found"

    asyncio.run(body())


def test_the_same_key_and_request_replays_the_first_answer(
    database_url: str, rng: random.Random
) -> None:
    async def body() -> None:
        shop = await _shop(database_url, rng, quote_market())
        first = await _call(
            database_url, "POST", "/v1/checkout_sessions", shop.key, rng, SESSION, "k-1"
        )
        # The same request in other whitespace and key order.
        reordered = json.dumps(dict(reversed(list(SESSION.items()))), indent=2)
        again = await _call(
            database_url,
            "POST",
            "/v1/checkout_sessions",
            shop.key,
            rng,
            reordered.encode(),
            "k-1",
            now=NOW + timedelta(days=400),
        )
        assert again.status_code == 201
        assert again.content == first.content
        assert (
            await count_rows(database_url, "SELECT count(*) FROM checkout_session") == 1
        )

    asyncio.run(body())


def test_the_same_key_for_another_request_is_refused(
    database_url: str, rng: random.Random
) -> None:
    async def body() -> None:
        shop = await _shop(database_url, rng, quote_market())
        await _call(
            database_url, "POST", "/v1/checkout_sessions", shop.key, rng, SESSION, "k-1"
        )
        changed = SESSION | {"merchant_reference": "order-1043"}
        response = await _call(
            database_url, "POST", "/v1/checkout_sessions", shop.key, rng, changed, "k-1"
        )
        assert response.status_code == 409
        assert _error(response)["code"] == "idempotency_key_reused"
        # Keys are per merchant: another merchant may use the same one.
        other = await _shop(database_url, rng, name="Other Shop")
        theirs = await _call(
            database_url,
            "POST",
            "/v1/checkout_sessions",
            other.key,
            rng,
            changed,
            "k-1",
        )
        assert theirs.status_code == 201
        assert (
            await count_rows(database_url, "SELECT count(*) FROM checkout_session") == 2
        )

    asyncio.run(body())


def test_a_refused_request_leaves_its_key_free(
    database_url: str, rng: random.Random
) -> None:
    async def body() -> None:
        shop = await _shop(database_url, rng, quote_market())
        wrong = SESSION | {"lines": [LINE | {"category": "spaceships"}]}
        refused = await _call(
            database_url, "POST", "/v1/checkout_sessions", shop.key, rng, wrong, "k-1"
        )
        assert refused.status_code == 400
        error = _error(refused)
        assert error["code"] == "unknown_category"
        assert error["param"] == "lines[0].category"
        fixed = await _call(
            database_url, "POST", "/v1/checkout_sessions", shop.key, rng, SESSION, "k-1"
        )
        assert fixed.status_code == 201

    asyncio.run(body())


def test_a_request_we_were_not_ready_for_leaves_its_key_free(
    database_url: str,
    rng: random.Random,
) -> None:
    async def post(key: str) -> httpx2.Response:
        return await _call(
            database_url, "POST", "/v1/checkout_sessions", key, rng, SESSION, "k-1"
        )

    async def body() -> None:
        shop = await _shop(database_url, rng, ships_from=False)
        no_market = await post(shop.key)
        assert _error(no_market)["code"] == "no_market_data"
        async with await connect(database_url) as conn, transaction(conn):
            await load_market(conn, quote_market(), "test", ACTOR, NOW, rng)
        no_address = await post(shop.key)
        assert _error(no_address)["code"] == "ship_from_missing"
        async with await connect(database_url) as conn, transaction(conn):
            await set_ship_from(conn, shop.merchant.id, WAREHOUSE, ACTOR, NOW, rng)
        assert (await post(shop.key)).status_code == 201

    asyncio.run(body())


@dataclass(frozen=True, kw_only=True)
class _BadRequest:
    sent: object
    key: str | None
    code: str
    param: str | None


def test_bad_requests_name_what_is_wrong(database_url: str, rng: random.Random) -> None:
    async def body() -> None:
        shop = await _shop(database_url, rng, quote_market())
        cases = [
            _BadRequest(
                sent=SESSION, key=None, code="idempotency_key_missing", param=None
            ),
            _BadRequest(sent=b"{not json", key="k", code="invalid_body", param=None),
            _BadRequest(
                sent=SESSION | {"lines": [LINE | {"quantity": 0}]},
                key="k",
                code="invalid_field",
                param="lines[0].quantity",
            ),
            _BadRequest(
                sent=SESSION | {"lines": [LINE | {"tax_behavior": "inclusive"}]},
                key="k",
                code="invalid_field",
                param="lines[0]",
            ),
            _BadRequest(
                sent=SESSION
                | {
                    "lines": [
                        LINE | {"unit_price": {"amount_minor": 1, "currency": "XYZ"}}
                    ]
                },
                key="k",
                code="currency_not_supported",
                param="lines[0].unit_price",
            ),
            _BadRequest(
                sent=SESSION | {"lines": [LINE | {"name": "Linen\x00shirt"}]},
                key="k",
                code="invalid_field",
                param="lines[0].name",
            ),
            _BadRequest(
                sent=SESSION | {"lines": [LINE | {"merchant_sku": "LIN\x0001"}]},
                key="k",
                code="invalid_field",
                param="lines[0].merchant_sku",
            ),
            _BadRequest(
                sent=SESSION | {"merchant_reference": "\x00"},
                key="k",
                code="invalid_field",
                param="merchant_reference",
            ),
            _BadRequest(
                sent=SESSION | {"return_url": "https://shop.example/\x00"},
                key="k",
                code="invalid_field",
                param="return_url",
            ),
            _BadRequest(
                sent=SESSION | {"lines": []},
                key="k",
                code="invalid_field",
                param="lines",
            ),
        ]
        for case in cases:
            response = await _call(
                database_url,
                "POST",
                "/v1/checkout_sessions",
                shop.key,
                rng,
                case.sent,
                case.key,
            )
            assert response.status_code == 400, (case.code, response.text)
            error = _error(response)
            assert error["type"] == "invalid_request"
            assert (error["code"], error["param"]) == (case.code, case.param), error
        assert (
            await count_rows(database_url, "SELECT count(*) FROM checkout_session") == 0
        )
        assert (
            await count_rows(database_url, "SELECT count(*) FROM api_idempotency") == 0
        )

    asyncio.run(body())


def test_requests_at_once_with_one_key_make_one_session(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body() -> None:
        shop = await _shop(database_url, rng, quote_market())
        waited = 0
        for number in range(1, RACES + 1):
            race = new_race(turns_from(rng))
            responses: list[httpx2.Response] = []

            async def ask(
                key: str = f"k-{number}",
                open_connection: Connect = race.open_connection,
                answers: list[httpx2.Response] = responses,
            ) -> None:
                answers.append(
                    await _call(
                        database_url,
                        "POST",
                        "/v1/checkout_sessions",
                        shop.key,
                        rng,
                        SESSION,
                        key,
                        open_connection=open_connection,
                    )
                )

            await run_race(database_url, race, [ask() for _ in range(5)])
            assert [response.status_code for response in responses] == [201] * 5
            assert len({response.content for response in responses}) == 1
            made = "SELECT count(*) FROM checkout_session"
            assert await count_rows(database_url, made) == number
            if waited_at_a_lock(race):
                waited += 1
        assert waited > 0, "no request waited for another"

    asyncio.run(body())


def _estimate(
    country: CountryCode, line: Mapping[str, object] = LINE
) -> dict[str, object]:
    return {"lines": [line], "parcel": PARCEL, "country": country}


def test_an_estimate_lists_each_option_with_parts_that_sum_to_its_total(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body() -> None:
        shop = await _shop(database_url, rng, quote_market())
        response = await _call(
            database_url,
            "POST",
            "/v1/estimates",
            shop.key,
            rng,
            _estimate(CountryCode("SG")),
        )
        assert response.status_code == 200, response.text
        estimate = response.json()
        assert estimate["currency"] == "SGD"
        assert len(estimate["options"]) == 2
        for option in estimate["options"]:
            total = 0
            groups: set[str] = set()
            for part in option["parts"]:
                assert part["amount"]["currency"] == "SGD"
                total += part["amount"]["amount_minor"]
                groups.add(part["group"])
            assert total == option["total"]["amount_minor"]
            assert {"goods", "fees", "shipping"} <= groups
        # Outside prod the placeholder fee rules are answered and named.
        assert estimate["placeholders"]
        assert (
            await count_rows(database_url, "SELECT count(*) FROM checkout_session") == 0
        )

    asyncio.run(body())


def test_prod_does_not_estimate_on_a_placeholder_fee(
    database_url: str, rng: random.Random
) -> None:
    async def body() -> None:
        shop = await _shop(database_url, rng, quote_market())
        async with await connect(database_url) as conn, transaction(conn):
            live = await create_api_key(conn, shop.merchant.id, KeyEnv.LIVE, NOW, rng)
        response = await _call(
            database_url,
            "POST",
            "/v1/estimates",
            live.text,
            rng,
            _estimate(CountryCode("SG")),
            environment=Environment.PROD,
        )
        assert response.status_code == 503
        assert _error(response)["code"] == "pricing_unavailable"

    asyncio.run(body())


@pytest.mark.parametrize(
    ("standing", "status"), [("placeholder", 503), ("agreed", 200)]
)
def test_prod_estimates_only_on_an_agreed_return_window(
    database_url: str, rng: random.Random, standing: str, status: int
) -> None:
    async def body() -> None:
        market = quote_market(
            {
                "fees": SHIPPING["fees"].replace("placeholder", "agreed"),
                "return_windows": f",14,2026-01-01,{standing},made up,\n",
            }
        )
        shop = await _shop(database_url, rng, market)
        async with await connect(database_url) as conn, transaction(conn):
            live = await create_api_key(conn, shop.merchant.id, KeyEnv.LIVE, NOW, rng)
        response = await _call(
            database_url,
            "POST",
            "/v1/estimates",
            live.text,
            rng,
            _estimate(CountryCode("SG")),
            environment=Environment.PROD,
        )
        assert response.status_code == status, response.text

    asyncio.run(body())


def test_an_estimate_is_refused_with_the_reason(
    database_url: str, rng: random.Random
) -> None:
    async def body() -> None:
        market = quote_market(duty_sources="TH,vendor,acme,\n")
        shop = await _shop(database_url, rng, market)
        cases = (
            (_estimate(CountryCode("ZZ")), 422, "country_not_supported", "country"),
            (
                _estimate(CountryCode("TH"), UNCLASSIFIED_LINE),
                422,
                "classification_needed",
                "lines[0].merchant_sku",
            ),
        )
        for request, status, code, param in cases:
            response = await _call(
                database_url, "POST", "/v1/estimates", shop.key, rng, request
            )
            assert response.status_code == status, response.text
            error = _error(response)
            assert error["code"] == code
            assert error["param"] == param
        assert await count_rows(database_url, "SELECT count(*) FROM duty_lookup") == 0

    asyncio.run(body())


def test_a_live_price_is_fetched_once_while_the_merchant_waits(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body() -> None:
        shop = await _shop(database_url, rng, live_market())
        wired = wire(database_url, lambda: NOW, lambda: rng)
        async with await connect(database_url) as conn, transaction(conn):
            await create_carrier_account(
                conn,
                CarrierCode("carrier"),
                CarrierProvider.FAKE,
                ProviderAccountKind.FAKE,
                "http://mor/_fake/carrier/keyed/acct",
                VENDOR_TIMEOUT,
                timedelta(hours=24),
                PriceExpiry.CARRIER_FIRST,
                NOW,
                rng,
            )
        try:
            for _ in range(2):
                pending = await _call(
                    database_url,
                    "POST",
                    "/v1/estimates",
                    shop.key,
                    rng,
                    _estimate(CountryCode("SG")),
                )
                assert pending.status_code == 503, pending.text
                assert pending.headers["retry-after"] == "2"
                assert _error(pending)["code"] == "estimate_pending"
            # Asked once, counted once.
            lookups = "SELECT count(*) FROM shipping_price_lookup"
            assert await count_rows(database_url, lookups) == 1
            asks = "SELECT coalesce(sum(asks), 0) FROM merchant_vendor_asks"
            assert await count_rows(database_url, asks) == 1
            async with await connect(database_url) as worker:
                await drain_once(worker, wired.http, ENV, KEYS, NOW, rng)
            ready = await _call(
                database_url,
                "POST",
                "/v1/estimates",
                shop.key,
                rng,
                _estimate(CountryCode("SG")),
            )
            assert ready.status_code == 200, ready.text
            keys = [option["key"] for option in ready.json()["options"]]
            assert "live:exp" in keys
        finally:
            await wired.http.aclose()
            await wired.control.aclose()

    asyncio.run(body())


def test_new_lookups_over_the_daily_limit_are_not_asked(
    database_url: str, rng: random.Random
) -> None:
    async def body() -> None:
        shop = await _shop(database_url, rng, live_market(), daily_vendor_asks=0)
        async with await connect(database_url) as conn, transaction(conn):
            await create_carrier_account(
                conn,
                CarrierCode("carrier"),
                CarrierProvider.FAKE,
                ProviderAccountKind.FAKE,
                "http://mor/_fake/carrier/keyed/acct",
                VENDOR_TIMEOUT,
                timedelta(hours=24),
                PriceExpiry.CARRIER_FIRST,
                NOW,
                rng,
            )
        response = await _call(
            database_url,
            "POST",
            "/v1/estimates",
            shop.key,
            rng,
            _estimate(CountryCode("SG")),
        )
        assert response.status_code == 429
        assert _error(response)["code"] == "rate_limited"
        # Until the next UTC midnight: 14 h 30 min after 09:30.
        assert response.headers["retry-after"] == str(14 * 3600 + 30 * 60)
        lookups = "SELECT count(*) FROM shipping_price_lookup"
        assert await count_rows(database_url, lookups) == 0
        counted = "SELECT count(*) FROM merchant_vendor_asks"
        assert await count_rows(database_url, counted) == 0

    asyncio.run(body())


def test_an_ask_without_a_vendor_account_is_not_counted(
    database_url: str, rng: random.Random
) -> None:
    async def body() -> None:
        shop = await _shop(database_url, rng, live_market())  # no carrier account
        response = await _call(
            database_url,
            "POST",
            "/v1/estimates",
            shop.key,
            rng,
            _estimate(CountryCode("SG")),
        )
        assert response.status_code == 503
        assert _error(response)["code"] == "pricing_unavailable"
        counted = "SELECT count(*) FROM merchant_vendor_asks"
        assert await count_rows(database_url, counted) == 0

    asyncio.run(body())


def test_a_merchant_without_a_ship_from_address_cannot_sell(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body() -> None:
        shop = await _shop(database_url, rng, quote_market(), ships_from=False)
        session = await _call(
            database_url, "POST", "/v1/checkout_sessions", shop.key, rng, SESSION, "k-1"
        )
        assert session.status_code == 422, session.text
        assert _error(session)["code"] == "ship_from_missing"
        estimate = await _call(
            database_url,
            "POST",
            "/v1/estimates",
            shop.key,
            rng,
            _estimate(CountryCode("SG")),
        )
        assert estimate.status_code == 422, estimate.text
        assert _error(estimate)["code"] == "ship_from_missing"
        assert (
            await count_rows(database_url, "SELECT count(*) FROM checkout_session") == 0
        )

    asyncio.run(body())


def test_a_category_we_do_not_sell_yet_is_refused(
    database_url: str, rng: random.Random
) -> None:
    async def body() -> None:
        market = replace(
            quote_market(),
            categories=(
                Category(GoodsCategory("apparel"), "Apparel", (HsCode("61"),)),
                Category(GoodsCategory("ceramics"), "Ceramics", ()),
            ),
        )
        shop = await _shop(database_url, rng, market)
        ceramics = SESSION | {"lines": [LINE | {"category": "ceramics"}]}
        refused = await _call(
            database_url,
            "POST",
            "/v1/checkout_sessions",
            shop.key,
            rng,
            ceramics,
            "k-1",
        )
        assert refused.status_code == 422, refused.text
        error = _error(refused)
        assert error["code"] == "category_not_offered"
        assert error["param"] == "lines[0].category"

    asyncio.run(body())


def test_a_sku_we_have_not_classified_is_refused_until_staff_classify_it(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body() -> None:
        shop = await _shop(database_url, rng, quote_market())
        new = SESSION | {"lines": [UNCLASSIFIED_LINE]}
        refused = await _call(
            database_url, "POST", "/v1/checkout_sessions", shop.key, rng, new, "k-1"
        )
        assert refused.status_code == 422, refused.text
        error = _error(refused)
        assert error["code"] == "classification_needed"
        assert error["param"] == "lines[0].merchant_sku"

        # The merchant said 610910; we decide a woven shirt is 620520.
        classified = await _staff_classify(
            database_url, shop.merchant, "NEW-01", "6205.20", rng
        )
        assert classified.status_code == 303
        page = await _call(database_url, "GET", "/staff/classifications", None, rng)
        assert "NEW-01" in page.text and "620520" in page.text

        sold = await _call(
            database_url, "POST", "/v1/checkout_sessions", shop.key, rng, new, "k-1"
        )
        assert sold.status_code == 201, sold.text
        [line] = sold.json()["lines"]
        assert line["customs"]["hs_code"] == "610910"
        assert line["classification"] == {"hs_code": "620520"}

    asyncio.run(body())


def test_a_new_code_leaves_lines_already_sold_as_they_were(
    database_url: str, rng: random.Random
) -> None:
    async def body() -> None:
        shop = await _shop(database_url, rng, quote_market())
        first = await _call(
            database_url, "POST", "/v1/checkout_sessions", shop.key, rng, SESSION, "k-1"
        )
        assert first.status_code == 201, first.text
        await _staff_classify(database_url, shop.merchant, "LIN-01", "620520", rng)
        second = await _call(
            database_url, "POST", "/v1/checkout_sessions", shop.key, rng, SESSION, "k-2"
        )
        assert second.status_code == 201, second.text
        read = await _call(
            database_url,
            "GET",
            f"/v1/checkout_sessions/{first.json()['id']}",
            shop.key,
            rng,
        )
        assert read.json()["lines"][0]["classification"] == {"hs_code": "610910"}
        assert second.json()["lines"][0]["classification"] == {"hs_code": "620520"}

    asyncio.run(body())


def test_staff_refuse_a_code_that_is_not_one(
    database_url: str, rng: random.Random
) -> None:
    async def body() -> None:
        shop = await _shop(database_url, rng, quote_market())
        response = await _staff_classify(
            database_url, shop.merchant, "NEW-01", "61", rng
        )
        assert response.status_code == 303
        assert "not+classified" in response.headers["location"]
        cross_site = await _staff_classify(
            database_url, shop.merchant, "NEW-01", "610910", rng, "https://evil.example"
        )
        assert cross_site.status_code == 403
        assert (
            await count_rows(
                database_url,
                "SELECT count(*) FROM sku_classification WHERE merchant_sku = 'NEW-01'",
            )
            == 0
        )

    asyncio.run(body())


async def _staff_classify(
    url: str,
    seller: Merchant,
    sku: str,
    hs_code: str,
    rng: random.Random,
    origin: str = "http://mor",
) -> httpx2.Response:
    app = make_app(
        Settings(
            environment=Environment.TEST,
            database_url=url,
            self_url="http://mor",
            fake_psp_origin="http://psp.mor",
            storefront_origin="http://{slug}.shops.mor",
            secret_keys=KEYS,
        ),
        None,
        lambda: NOW,
        lambda: rng,
        postgresql_kit.connection.connect,
        NO_HTTP,
    )
    transport = httpx2.ASGITransport(app=app)
    async with httpx2.AsyncClient(transport=transport) as client:
        return await client.post(
            "http://mor/staff/classifications",
            data={
                "merchant": merchant_public_id(seller.id),
                "sku": sku,
                "hs_code": hs_code,
            },
            headers={"origin": origin},
        )


# --- returns (docs/design-refunds.md §8) --------------------------------------

RETURNS = "/v1/merchant/returns"
KEEP_IT = {"type": "keep_it"}
VN_ADDRESS: dict[str, object] = {
    "name": "Test Shop returns",
    "email": "returns@shop.example",
    "phone": "0901 234 567",
    "line1": "1 Example Street",
    "city": "Da Nang",
    "region": "Da Nang",
    "country": "VN",
}
VN_ADDRESS_STORED = VN_ADDRESS | {
    "phone": "901234567",
    "phone_dial_code": "+84",
    "line2": None,
    "postcode": None,
}


def _return_to(address: dict[str, object]) -> dict[str, object]:
    return {"type": "return_to", "address": address}


VN_HUB = _return_to(VN_ADDRESS)


@dataclass(frozen=True)
class _Applies:
    country: str
    type: str
    why: str


def _applies(answer: httpx2.Response) -> list[_Applies]:
    assert answer.status_code == 200, answer.text
    found: list[_Applies] = []
    for row in answer.json()["applies"]:
        found.append(_Applies(row["country"], row["choice"]["type"], row["why"]))
    return found


def test_a_merchant_who_set_nothing_has_its_buyers_keep_the_goods(
    database_url: str, rng: random.Random
) -> None:
    async def body() -> None:
        shop = await _shop(database_url, rng, quote_market())
        answer = await _call(database_url, "GET", RETURNS, shop.key, rng)
        assert _applies(answer) == [
            _Applies("SG", "keep_it", "not_set"),
            _Applies("TH", "keep_it", "not_set"),
        ]
        assert answer.json()["default"] is None
        assert answer.json()["set_at"] is None

    asyncio.run(body())


def test_a_return_address_applies_where_a_service_carries_it_there(
    database_url: str, rng: random.Random
) -> None:
    """The set has a service from Singapore to Vietnam, and none from Thailand."""

    async def body() -> None:
        shop = await _shop(database_url, rng, quote_market())
        sent = {"default": VN_HUB, "countries": {}}
        answer = await _call(database_url, "POST", RETURNS, shop.key, rng, sent)
        assert _applies(answer) == [
            _Applies("SG", "return_to", "default"),
            _Applies("TH", "keep_it", "no_service"),
        ]
        assert answer.json()["default"]["address"] == VN_ADDRESS_STORED
        assert answer.json()["applies"][0]["choice"]["address"] == VN_ADDRESS_STORED
        read = await _call(database_url, "GET", RETURNS, shop.key, rng)
        assert read.json() == answer.json()

        # Each post is the settings whole: what a country had goes with it.
        chosen = {"default": VN_HUB, "countries": {"SG": KEEP_IT}}
        answer = await _call(database_url, "POST", RETURNS, shop.key, rng, chosen)
        assert _applies(answer)[0] == _Applies("SG", "keep_it", "chosen")
        assert answer.json()["countries"] == {"SG": KEEP_IT}
        answer = await _call(database_url, "POST", RETURNS, shop.key, rng, sent)
        assert _applies(answer)[0] == _Applies("SG", "return_to", "default")
        assert answer.json()["countries"] == {}

    asyncio.run(body())


def test_the_same_return_settings_again_write_nothing(
    database_url: str, rng: random.Random
) -> None:
    async def body() -> None:
        shop = await _shop(database_url, rng, quote_market())
        sent: dict[str, object] = {
            "default": KEEP_IT,
            "countries": {"SG": VN_HUB, "TH": KEEP_IT},
        }
        for _ in range(2):
            answer = await _call(database_url, "POST", RETURNS, shop.key, rng, sent)
            assert answer.status_code == 200, answer.text
        assert await _versions(database_url) == 1
        sent["default"] = VN_HUB
        await _call(database_url, "POST", RETURNS, shop.key, rng, sent)
        assert await _versions(database_url) == 2

    asyncio.run(body())


async def _versions(url: str) -> int:
    return await count_rows(url, "SELECT count(*) FROM merchant_return_settings")


@pytest.mark.parametrize(
    ("sent", "code", "param"),
    [
        ({"default": KEEP_IT}, "invalid_field", None),
        ({"countries": {}}, "invalid_field", None),
        (
            {"default": {"type": "burn"}, "countries": {}},
            "invalid_field",
            "default.type",
        ),
        (
            {"default": {"type": "return_to"}, "countries": {}},
            "invalid_field",
            "default",
        ),
        (
            {"default": KEEP_IT, "countries": {"FR": KEEP_IT}},
            "country_not_supported",
            "countries.FR",
        ),
        (
            {
                "default": KEEP_IT,
                "countries": {"SG": _return_to(VN_ADDRESS | {"country": "DE"})},
            },
            "invalid_field",
            "countries.SG.address.country",
        ),
        (
            {
                "default": _return_to(VN_ADDRESS | {"postcode": "12"}),
                "countries": {},
            },
            "invalid_field",
            "default.address.postcode",
        ),
        (
            {
                "default": _return_to(VN_ADDRESS | {"name": "A\x00B"}),
                "countries": {},
            },
            "invalid_field",
            "default.address.name",
        ),
    ],
)
def test_return_settings_we_cannot_use_are_refused_whole(
    database_url: str,
    rng: random.Random,
    sent: dict[str, object],
    code: str,
    param: str | None,
) -> None:
    async def body() -> None:
        shop = await _shop(database_url, rng, quote_market())
        answer = await _call(database_url, "POST", RETURNS, shop.key, rng, sent)
        assert answer.status_code == 400, answer.text
        assert answer.json()["error"]["code"] == code
        assert answer.json()["error"]["param"] == param
        assert await _versions(database_url) == 0

    asyncio.run(body())


def test_return_settings_need_a_key_and_a_market(
    database_url: str, rng: random.Random
) -> None:
    async def body() -> None:
        shop = await _shop(database_url, rng)
        sent = {"default": KEEP_IT, "countries": {}}
        for method, sends in (("GET", None), ("POST", sent)):
            answer = await _call(database_url, method, RETURNS, None, rng, sends)
            assert answer.status_code == 401
            answer = await _call(database_url, method, RETURNS, shop.key, rng, sends)
            assert answer.json()["error"]["code"] == "no_market_data"
        assert await _versions(database_url) == 0

    asyncio.run(body())
