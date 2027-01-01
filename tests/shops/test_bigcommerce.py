"""Synthetic BigCommerce REST responses through the shop port."""

import asyncio
import json
import random
import uuid
from datetime import UTC, datetime, timedelta

import httpx2
import pytest
from conventions_core import json_utils

from mor.config import Environment
from mor.ids import (
    CountryCode,
    PublicOrderId,
    ShopAppId,
    ShopDomain,
    ShopItemId,
    ShopOrderId,
    ShopProductId,
    ShopVariantId,
)
from mor.messaging.guard import DuplicateGuard
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.order_copies.records import Keeping
from mor.order_copies.settings import keepings_of
from mor.provider_accounts import ProviderAccountKind
from mor.shops import bigcommerce, registry
from mor.shops.port import (
    AccessGranted,
    AccessRefused,
    CatalogPage,
    CopyCancelled,
    CopyLine,
    CopyRefused,
    CopyRequest,
    ProductGone,
    RateLimited,
    ShippingAddress,
    ShopOrder,
    ShopOrders,
    ShopPool,
    ShopProduct,
    StaticProbeRequest,
)
from mor.shops.records import (
    CopyStock,
    OrderCopies,
    ShopApp,
    ShopPlatform,
    SyncMode,
    TokenMode,
)
from mor.vendor_failures import OutcomeUnknown, UndecodableBody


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
def test_store_and_catalog_use_entered_tax_and_tracking_mode(
    tracking: str, rng: random.Random
) -> None:
    async def run() -> None:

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


def _image(key: int, sort_order: int, *, is_thumbnail: bool) -> dict[str, object]:
    return {
        "id": key,
        "sort_order": sort_order,
        "is_thumbnail": is_thumbnail,
        "url_standard": f"https://cdn11.bigcommerce.com/{key}.jpg",
    }


def test_pictures_have_one_order_whichever_call_brought_them(
    rng: random.Random,
) -> None:
    """As on a real store on 01-Jan-2027: the list and a product alone give the same
    pictures in another order, and a product then differed in each comparison."""

    async def run() -> None:
        listed = [
            _image(7, 1, is_thumbnail=False),
            _image(6, 1, is_thumbnail=False),
            _image(5, 0, is_thumbnail=False),
            _image(8, 2, is_thumbnail=True),
        ]
        product: dict[str, object] = {
            "id": 9,
            "name": "Print",
            "description": "",
            "inventory_tracking": "none",
            "is_visible": True,
            "type": "physical",
            "availability": "available",
            "variants": [_variant(11, "Blue")],
        }

        def answer(request: httpx2.Request) -> httpx2.Response:
            path = request.url.path
            if path == "/stores/abc123/v2/store":
                return _reply(_store("KGS"))
            if path == "/stores/abc123/v3/tax/settings":
                return _reply({"data": {"tax_entered_with_prices": True}})
            if path == "/stores/abc123/v3/catalog/products/9":
                alone = [listed[3], listed[2], listed[0], listed[1]]
                return _reply({"data": {**product, "images": alone}})
            assert path == "/stores/abc123/v3/catalog/products"
            return _reply(
                {
                    "data": [{**product, "images": listed}],
                    "meta": {"pagination": {"total_pages": 1, "current_page": 1}},
                }
            )

        async with httpx2.AsyncClient(transport=httpx2.MockTransport(answer)) as http:
            page = await registry.read_page(
                http, Environment.TEST, APP, SHOP, "test-token", None, NOW, rng
            )
            alone = await registry.read_product(
                http,
                Environment.TEST,
                APP,
                SHOP,
                "test-token",
                ShopProductId("9"),
                NOW,
                rng,
            )
        assert isinstance(alone, ShopProduct)
        assert alone.image_urls == (
            "https://cdn11.bigcommerce.com/8.jpg",
            "https://cdn11.bigcommerce.com/5.jpg",
            "https://cdn11.bigcommerce.com/6.jpg",
            "https://cdn11.bigcommerce.com/7.jpg",
        )
        assert isinstance(page, CatalogPage)
        assert [each.product for each in page.products] == [alone]

    asyncio.run(run())


def test_unauthorized_throttled_and_unreadable_stores(rng: random.Random) -> None:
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
                    rng,
                )

            assert isinstance(await page(), AccessRefused)
            assert await page() == RateLimited(timedelta(seconds=2))
            assert isinstance(await page(), UndecodableBody)

    asyncio.run(run())


@pytest.mark.parametrize("unit", ["LBS", "Ounces", "KGS", "Grams", "Tonnes"])
def test_a_store_connects_with_each_weight_unit_it_can_be_set_to(
    unit: str, rng: random.Random
) -> None:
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
                rng,
            )
        assert isinstance(grant, AccessGranted), grant

    asyncio.run(run())


def _copy_request() -> CopyRequest:
    return CopyRequest(
        reference="copy-ref-1",
        order_number=PublicOrderId("ord_01test"),
        ships_to=ShippingAddress(
            name="Lan Nguyen",
            line1="12 Orchard Rd",
            line2="Unit 3",
            city="Singapore",
            region=None,
            postcode="238823",
            country=CountryCode("SG"),
        ),
        lines=(
            CopyLine(
                platform_variant_id=ShopVariantId("1"),
                name="Tee (Star)",
                quantity=2,
                unit_price=Money(1234, Currency.SGD),
                takes_stock=False,
            ),
            CopyLine(
                platform_variant_id=ShopVariantId("2"),
                name="Cap",
                quantity=1,
                unit_price=Money(50000, Currency.VND),
                takes_stock=False,
            ),
        ),
    )


def test_bigcommerce_capabilities_and_keepings() -> None:
    assert registry.order_copies(ShopPlatform.BIGCOMMERCE, None) == OrderCopies(
        stock=CopyStock.RECORDS_ONLY, guard=DuplicateGuard.COMPENSABLE
    )
    assert registry.has_extension(ShopPlatform.BIGCOMMERCE) is False
    assert keepings_of(APP) == (Keeping.OURS_ALONE, Keeping.ONCE_CONFIRMED)


def test_create_find_and_cancel_order_copy() -> None:
    async def run() -> None:
        seen_pages: list[str] = []

        def answer(request: httpx2.Request) -> httpx2.Response:
            assert request.headers["X-Auth-Token"] == "write-token"
            assert request.url.host == "api.bigcommerce.com"
            if (
                request.method == "POST"
                and request.url.path == "/stores/abc123/v2/orders"
            ):
                sent = json_utils.object_or_empty(json_utils.loads(request.content))
                assert sent["status_id"] == 11
                assert sent["external_id"] == "copy-ref-1"
                assert sent["external_source"] == "BorderTabby"
                notes = sent["staff_notes"]
                assert isinstance(notes, str) and "ord_01test" in notes
                billing = json_utils.object_or_empty(sent["billing_address"])
                assert billing["first_name"] == "BorderTabby"
                assert billing["email"] == bigcommerce.ORDER_EMAIL
                assert billing["country"] == "Singapore"
                assert billing["country_iso2"] == "SG"
                shipping = sent["shipping_addresses"]
                assert json_utils.is_list(shipping) and len(shipping) == 1
                ship = json_utils.object_or_empty(shipping[0])
                assert ship["first_name"] == "Lan"
                assert ship["last_name"] == "Nguyen"
                assert ship["email"] == bigcommerce.ORDER_EMAIL
                assert "phone" not in ship
                assert sent["products"] == [
                    {
                        "name": "Tee (Star)",
                        "quantity": 2,
                        "price_ex_tax": "12.34",
                        "price_inc_tax": "12.34",
                    },
                    {
                        "name": "Cap",
                        "quantity": 1,
                        "price_ex_tax": "50000",
                        "price_inc_tax": "50000",
                    },
                ]
                return httpx2.Response(201, content=json.dumps({"id": 401}).encode())
            if (
                request.method == "GET"
                and request.url.path == "/stores/abc123/v2/orders"
            ):
                assert request.url.params["email"] == bigcommerce.ORDER_EMAIL
                assert request.url.params["sort"] == "id:asc"
                page = request.url.params["page"]
                seen_pages.append(page)
                if page == "1":
                    filler = [
                        {"id": i, "external_id": "other", "status_id": 11}
                        for i in range(1, 248)
                    ]
                    filler.extend(
                        [
                            {"id": 401, "external_id": "copy-ref-1", "status_id": 11},
                            {"id": 402, "external_id": "copy-ref-1", "status_id": 5},
                            {"id": 403, "external_id": "other", "status_id": 11},
                        ]
                    )
                    return _reply(filler)
                if page == "2":
                    return _reply(
                        [{"id": 405, "external_id": "copy-ref-1", "status_id": 11}]
                    )
                return httpx2.Response(204)
            if (
                request.method == "PUT"
                and request.url.path == "/stores/abc123/v2/orders/405"
            ):
                assert json_utils.loads(request.content) == {"status_id": 5}
                return _reply({"id": 405, "status_id": 5})
            if (
                request.method == "PUT"
                and request.url.path == "/stores/abc123/v2/orders/999"
            ):
                return httpx2.Response(404)
            raise AssertionError(f"unexpected {request.method} {request.url}")

        async with httpx2.AsyncClient(transport=httpx2.MockTransport(answer)) as http:
            created = await registry.create_copy(
                http, Environment.TEST, APP, SHOP, "write-token", _copy_request()
            )
            assert created == ShopOrder(ShopOrderId("401"), took_stock=False)
            found = await registry.find_copies(
                http, Environment.TEST, APP, SHOP, "write-token", "copy-ref-1"
            )
            assert found == ShopOrders(
                (
                    ShopOrder(ShopOrderId("401"), took_stock=False),
                    ShopOrder(ShopOrderId("405"), took_stock=False),
                )
            )
            assert seen_pages == ["1", "2"]
            assert (
                await registry.cancel_copy(
                    http,
                    Environment.TEST,
                    APP,
                    SHOP,
                    "write-token",
                    ShopOrderId("405"),
                    put_back=False,
                )
                == CopyCancelled()
            )
            assert (
                await registry.cancel_copy(
                    http,
                    Environment.TEST,
                    APP,
                    SHOP,
                    "write-token",
                    ShopOrderId("999"),
                    put_back=True,
                )
                == CopyCancelled()
            )

    asyncio.run(run())


def test_order_copy_errors_and_empty_find() -> None:
    async def run() -> None:
        replies = iter(
            [
                httpx2.Response(
                    400,
                    content=json.dumps(
                        [{"status": 400, "message": "bad zip"}]
                    ).encode(),
                ),
                httpx2.Response(403),
                httpx2.Response(429, headers={"X-Rate-Limit-Time-Reset-Ms": "2500"}),
                httpx2.Response(500),
                httpx2.Response(204),
                httpx2.Response(
                    422,
                    content=json.dumps({"title": "cannot cancel"}).encode(),
                ),
            ]
        )
        async with httpx2.AsyncClient(
            transport=httpx2.MockTransport(lambda _request: next(replies))
        ) as http:
            req = _copy_request()
            assert await registry.create_copy(
                http, Environment.TEST, APP, SHOP, "write-token", req
            ) == CopyRefused("bad zip")
            assert isinstance(
                await registry.create_copy(
                    http, Environment.TEST, APP, SHOP, "write-token", req
                ),
                AccessRefused,
            )
            assert await registry.create_copy(
                http, Environment.TEST, APP, SHOP, "write-token", req
            ) == RateLimited(timedelta(seconds=3))
            assert isinstance(
                await registry.create_copy(
                    http, Environment.TEST, APP, SHOP, "write-token", req
                ),
                OutcomeUnknown,
            )
            assert await registry.find_copies(
                http, Environment.TEST, APP, SHOP, "write-token", "copy-ref-1"
            ) == ShopOrders(())
            assert await registry.cancel_copy(
                http,
                Environment.TEST,
                APP,
                SHOP,
                "write-token",
                ShopOrderId("405"),
                put_back=False,
            ) == CopyRefused("cannot cancel")
            assert isinstance(
                await registry.cancel_copy(
                    http,
                    Environment.TEST,
                    APP,
                    SHOP,
                    "write-token",
                    ShopOrderId("not-a-number"),
                    put_back=False,
                ),
                UndecodableBody,
            )

    asyncio.run(run())
