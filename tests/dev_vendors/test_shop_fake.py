"""The fake shop platform (docs/design-storefront.md §10): how each flavour gives and
ends its tokens, and what it tells of products and stock."""

import asyncio
import random

import httpx2
import pytest

from mor.dev_vendors.shop import Flavour
from mor.shops import dev_client
from tests.helpers import count_rows
from tests.shops.support import (
    NOW,
    SHOP,
    Shops,
    ask_redaction,
    at_the_platform,
    fault,
    install,
    open_app,
    release_webhooks,
    session_token,
    tell_of_a_customer,
    the_connection,
    uninstall,
    with_shops,
)


SHIRT_SIZE = {
    "variant": "v-1",
    "option_values": ["M"],
    "sku": "LIN-M",
    "price_minor": 890_000,
    "currency": "VND",
    "weight_g": 210,
    "item": "i-1",
}
SHIRT = {
    "product": "p-1",
    "title": "Linen shirt",
    "description": "<p>Woven.</p>",
    "product_type": "Shirts",
    "active": True,
    "variants": [SHIRT_SIZE],
    "pools": [{"item": "i-1", "stock": 5}],
}


async def _ask(shops: Shops, form: dict[str, str]) -> httpx2.Response:
    return await shops.wired.control.post(
        f"{shops.app.base_url}/{SHOP}/token",
        data={
            "client_id": shops.app.client_id,
            "client_secret": shops.app.client_secret,
            **form,
        },
    )


async def _refresh(shops: Shops, token: str) -> httpx2.Response:
    return await _ask(shops, {"grant_type": "refresh_token", "refresh_token": token})


async def _first(shops: Shops) -> str:
    """The refresh token given for the merchant's session."""
    await install(shops)
    given = await _ask(
        shops,
        {
            "grant_type": "token_exchange",
            "subject_token": await session_token(shops),
        },
    )
    assert given.status_code == 200, given.text
    return given.json()["refresh_token"]


def test_a_rotating_refresh_token_works_until_its_successor_is_used(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        first = await _first(shops)
        lost = await _refresh(shops, first)
        assert lost.status_code == 200
        second = (await _refresh(shops, first)).json()["refresh_token"]
        assert (await _refresh(shops, second)).status_code == 200
        assert (await _refresh(shops, first)).status_code == 401

    asyncio.run(with_shops(database_url, "rotating", body, rng))


def test_only_the_last_strict_refresh_token_works(
    database_url: str, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        first = await _first(shops)
        second = (await _refresh(shops, first)).json()["refresh_token"]
        assert (await _refresh(shops, first)).status_code == 401
        third = await _first(shops)
        assert (await _refresh(shops, second)).status_code == 401
        assert (await _refresh(shops, third)).status_code == 200

    asyncio.run(with_shops(database_url, "strict", body, rng))


@pytest.mark.parametrize("flavour", ["rotating", "strict"])
def test_a_refresh_token_ends_with_the_install_it_was_given_for(
    database_url: str, flavour: Flavour, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        first = await _first(shops)
        await uninstall(shops, "held")
        assert (await _refresh(shops, first)).status_code == 401
        await install(shops)
        assert (await _refresh(shops, first)).status_code == 401

    asyncio.run(with_shops(database_url, flavour, body, rng))


def test_a_signed_request_is_taken_once(database_url: str, rng: random.Random) -> None:
    async def body(shops: Shops) -> None:
        await install(shops)
        signed = dev_client.sign_request(shops.app, SHOP, NOW, shops.rng)
        form = {
            "grant_type": "client_credentials",
            "client_assertion": signed.assertion,
        }
        assert (await _ask(shops, form)).status_code == 200
        assert (await _ask(shops, form)).status_code == 401

    asyncio.run(with_shops(database_url, "signed", body, rng))


def test_products_and_stock_are_read_as_they_are_now_and_told_of(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        await install(shops)
        await open_app(shops)
        access = (await the_connection(shops)).access
        assert access is not None
        base = f"{shops.app.base_url}/{SHOP}"
        headers = {"Shop-Access-Token": access.token}
        await at_the_platform(shops, f"{base}/products", SHIRT)
        await at_the_platform(
            shops, f"{base}/products", {**SHIRT, "title": "Shirt", "push": "held"}
        )
        await at_the_platform(shops, f"{base}/stock", {"variant": "v-1", "stock": 3})
        read = await shops.wired.control.get(f"{base}/products/p-1", headers=headers)
        assert (read.json()["title"], read.json()["version"]) == ("Shirt", 2)
        assert read.json()["pools"] == [{"item": "i-1", "stock": 3}]
        listed = await shops.wired.control.get(f"{base}/products", headers=headers)
        assert listed.json() == {
            "products": [read.json()],
            "next": None,
            "taxes_included": False,
        }
        await at_the_platform(shops, f"{base}/taxes", {"included": True})
        for of_the_shop in ("shop", "products"):
            told = await shops.wired.control.get(
                f"{base}/{of_the_shop}", headers=headers
            )
            assert told.json()["taxes_included"] is True
        # Another product with a variant of the same pool counts it anew.
        beside = {
            **SHIRT,
            "product": "p-0",
            "pools": [{"item": "i-1", "stock": 4}],
            "variants": [{**SHIRT_SIZE, "variant": "v-0"}],
        }
        await at_the_platform(shops, f"{base}/products", beside)
        read = await shops.wired.control.get(f"{base}/products/p-1", headers=headers)
        assert read.json()["pools"] == [{"item": "i-1", "stock": 4}]
        await at_the_platform(shops, f"{base}/products/p-0/delete", {"push": "held"})
        read = await shops.wired.control.get(f"{base}/products/p-1", headers=headers)
        assert read.json()["pools"] == [{"item": "i-1", "stock": 4}]
        unknown = {**SHIRT, "pools": []}
        refused = await shops.wired.control.post(f"{base}/products", json=unknown)
        assert (refused.status_code, refused.json()["error"]) == (400, "unknown_item")
        for number in ("p-2", "p-3"):
            await at_the_platform(
                shops,
                f"{base}/products",
                {**SHIRT, "product": number, "pools": [], "variants": []}
                | {"push": "held"},
            )
        listed = await shops.wired.control.get(f"{base}/products", headers=headers)
        assert (len(listed.json()["products"]), listed.json()["next"]) == (2, "p-2")
        rest = await shops.wired.control.get(
            f"{base}/products?after=p-2", headers=headers
        )
        assert rest.json()["products"][0]["product"] == "p-3"
        assert rest.json()["next"] is None
        for number in ("p-2", "p-3"):
            await at_the_platform(
                shops, f"{base}/products/{number}/delete", {"push": "bad_signature"}
            )
        missing = await shops.wired.control.get(f"{base}/products/p-2", headers=headers)
        assert missing.status_code == 404
        refused = await shops.wired.control.get(f"{base}/products")
        assert refused.status_code == 401
        await fault(shops, "products", "fail_500")
        failed = await shops.wired.control.get(f"{base}/products", headers=headers)
        assert failed.status_code == 500
        await fault(shops, "products", "rate_limited")
        limited = await shops.wired.control.get(f"{base}/products", headers=headers)
        assert (limited.status_code, limited.headers["retry-after"]) == (429, "30")
        stored = "SELECT count(*) FROM shop_inbox WHERE topic = "
        assert await count_rows(shops.url, stored + "'products/create'") == 2
        assert await count_rows(shops.url, stored + "'products/delete'") == 0
        assert await count_rows(shops.url, stored + "'products/update'") == 0
        assert await release_webhooks(shops) == 6
        assert await count_rows(shops.url, stored + "'products/update'") == 1
        assert await count_rows(shops.url, stored + "'inventory/update'") == 2

    asyncio.run(with_shops(database_url, "signed", body, rng))


def test_a_shop_asks_for_its_deletion_only_without_our_app(
    database_url: str, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        url = f"{shops.app.base_url}/{SHOP}"
        about = {"about": "customers/redact", "email": "a@b.example", "phone": "+65"}
        await install(shops)
        refused = await shops.wired.control.post(f"{url}/redact", json={})
        assert refused.status_code == 409
        await tell_of_a_customer(shops, "customers/redact")
        await uninstall(shops)
        await ask_redaction(shops, "twice")
        refused = await shops.wired.control.post(f"{url}/customers", json=about)
        assert refused.status_code == 409
        told = "SELECT count(*) FROM shop_inbox WHERE topic = 'shop/redact'"
        assert await count_rows(shops.url, told) == 1
        assert await count_rows(shops.url, "SELECT count(*) FROM shop_inbox") == 3

    asyncio.run(with_shops(database_url, "signed", body, rng))
