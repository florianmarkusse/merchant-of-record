"""Synthetic BigCommerce REST responses through the shop port."""

import asyncio
import json
import random
import uuid
from datetime import UTC, datetime, timedelta

import httpx2
import pytest

from mor.config import Environment
from mor.ids import ShopAppId, ShopDomain, ShopItemId, ShopProductId
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.provider_accounts import ProviderAccountKind
from mor.shops import registry
from mor.shops.port import (
    AccessGranted,
    AccessRefused,
    CatalogPage,
    ProductGone,
    RateLimited,
    ShopPool,
    ShopProduct,
    StaticProbeRequest,
)
from mor.shops.records import ShopApp, ShopPlatform, SyncMode, TokenMode
from mor.vendor_failures import UndecodableBody


NOW = datetime(2027, 1, 1, tzinfo=UTC)
SHOP = ShopDomain("abc123")
APP = ShopApp(
    id=ShopAppId(uuid.UUID(int=3)),
    platform=ShopPlatform.BIGCOMMERCE,
    kind=ProviderAccountKind.SANDBOX,
    name="test-bigcommerce",
    base_url="",
    timeout=timedelta(seconds=10),
    token_mode=TokenMode.STATIC_CREDENTIAL,
    sync_mode=SyncMode.POLLING,
    client_id=None,
    client_secret=None,
    signing_key=None,
    copies=None,
)


def _reply(data: object) -> httpx2.Response:
    return httpx2.Response(200, content=json.dumps(data).encode())


def _store(weight_units: str) -> dict[str, object]:
    return {
        "country_code": "SG",
        "currency": "SGD",
        "weight_units": weight_units,
        "language": "en",
        "name": "Print shop",
    }


def _variant(key: int, label: str) -> dict[str, object]:
    return {
        "id": key,
        "sku": f"test-{key}",
        "calculated_price": 12.34,
        "weight": None,
        "option_values": [{"option_display_name": "Print", "label": label}],
        "inventory_level": key,
    }


@pytest.mark.parametrize("tracking", ["product", "variant", "none"])
def test_store_and_catalog_use_entered_tax_and_tracking_mode(tracking: str) -> None:
    async def run() -> None:
        rng = random.Random(3)

        def answer(request: httpx2.Request) -> httpx2.Response:
            assert request.method == "GET"
            assert request.headers["X-Auth-Token"] == "test-token"
            assert request.url.host == "api.bigcommerce.com"
            path = request.url.path
            if path == "/stores/abc123/v2/store":
                return _reply(_store("KGS"))
            if path == "/stores/abc123/v3/tax/settings":
                return _reply({"data": {"tax_entered_with_prices": True}})
            if path.endswith("/99"):
                return httpx2.Response(404)
            assert request.url.params["include"] == "variants,images"
            raw = {
                "id": 7,
                "name": "Tee",
                "type": "physical",
                "availability": "available",
                "is_visible": True,
                "description": "<p>Tee</p>",
                "price": 20,
                "weight": 0.21,
                "inventory_tracking": tracking,
                "inventory_level": 5,
                "images": [{"url_standard": "https://cdn11.bigcommerce.com/a.jpg"}],
                "variants": [_variant(1, "Star"), _variant(2, "Flower")],
            }
            if path == "/stores/abc123/v3/catalog/products/7":
                return _reply({"data": raw})
            assert path == "/stores/abc123/v3/catalog/products"
            return _reply(
                {
                    "data": [raw],
                    "meta": {"pagination": {"current_page": 1, "total_pages": 2}},
                }
            )

        async with httpx2.AsyncClient(transport=httpx2.MockTransport(answer)) as http:
            grant = await registry.ask_access(
                http,
                Environment.TEST,
                APP,
                SHOP,
                StaticProbeRequest("test-token"),
                NOW,
                rng,
            )
            assert isinstance(grant, AccessGranted) and grant.lasts is None
            page = await registry.read_page(
                http, Environment.TEST, APP, SHOP, grant.token, None, NOW, rng
            )
            assert (
                isinstance(page, CatalogPage)
                and page.prices_include_tax
                and page.next_page == "2"
            )
            item = await registry.read_product(
                http,
                Environment.TEST,
                APP,
                SHOP,
                grant.token,
                ShopProductId("7"),
                NOW,
                rng,
            )
            assert (
                isinstance(item, ShopProduct)
                and item.active
                and item == page.products[0].product
            )
            match tracking:
                case "product":  # whose id a variant of another may have
                    pools = (ShopPool(ShopItemId("product-7"), 5),)
                case "variant":
                    pools = (
                        ShopPool(ShopItemId("1"), 1),
                        ShopPool(ShopItemId("2"), 2),
                    )
                case _:
                    pools = (
                        ShopPool(ShopItemId("1"), None),
                        ShopPool(ShopItemId("2"), None),
                    )
            assert item.pools == pools
            drawn_on = [variant.platform_item_id for variant in item.variants]
            assert drawn_on == [pools[0].platform_item_id, pools[-1].platform_item_id]
            assert item.option_names == ("Print",)
            assert item.image_urls == ("https://cdn11.bigcommerce.com/a.jpg",)
            assert item.variants[0].details.weight_g == 210
            assert item.variants[0].details.price == Money(1234, Currency.SGD)
            assert isinstance(
                await registry.read_product(
                    http,
                    Environment.TEST,
                    APP,
                    SHOP,
                    grant.token,
                    ShopProductId("99"),
                    NOW,
                    rng,
                ),
                ProductGone,
            )

    asyncio.run(run())


def test_unauthorized_throttled_and_unreadable_stores() -> None:
    async def run() -> None:
        replies = iter(
            [
                httpx2.Response(401),
                httpx2.Response(429, headers={"X-Rate-Limit-Time-Reset-Ms": "1201"}),
                _reply({}),
            ]
        )
        async with httpx2.AsyncClient(
            transport=httpx2.MockTransport(lambda _request: next(replies))
        ) as http:

            async def page() -> object:
                return await registry.read_page(
                    http,
                    Environment.TEST,
                    APP,
                    SHOP,
                    "test-token",
                    None,
                    NOW,
                    random.Random(1),
                )

            assert isinstance(await page(), AccessRefused)
            assert await page() == RateLimited(timedelta(seconds=2))
            assert isinstance(await page(), UndecodableBody)

    asyncio.run(run())


@pytest.mark.parametrize("unit", ["LBS", "Ounces", "KGS", "Grams", "Tonnes"])
def test_a_store_connects_with_each_weight_unit_it_can_be_set_to(unit: str) -> None:
    async def run() -> None:
        def answer(request: httpx2.Request) -> httpx2.Response:
            if request.url.path.endswith("/v2/store"):
                return _reply(_store(unit))
            return _reply({"data": {"tax_entered_with_prices": False}})

        async with httpx2.AsyncClient(transport=httpx2.MockTransport(answer)) as http:
            grant = await registry.ask_access(
                http,
                Environment.TEST,
                APP,
                SHOP,
                StaticProbeRequest("test-token"),
                NOW,
                random.Random(1),
            )
        assert isinstance(grant, AccessGranted), grant

    asyncio.run(run())
