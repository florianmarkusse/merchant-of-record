"""Magento 2 / Adobe Commerce module (docs/design-storefront.md §2, §5, §9, §12) on
answers written as its REST V1 docs of 29-Dec-2026 say."""

import asyncio
import base64
import hashlib
import hmac
import itertools
import json
import random
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from urllib.parse import quote

import httpx2
import pytest
from conventions_core import json_utils
from postgresql_kit.connection import transaction
from postgresql_kit.rows import one_value

from mor.catalog.synced import write_product
from mor.config import Environment, Settings
from mor.db.connect import connect
from mor.ids import (
    CountryCode,
    LanguageCode,
    MerchantSku,
    PublicOrderId,
    ShopAppId,
    ShopDomain,
    ShopOrderId,
    ShopProductId,
    ShopTopic,
    ShopVariantId,
)
from mor.merchants.records import DEFAULT_DAILY_VENDOR_ASKS
from mor.merchants.store import create_merchant
from mor.messaging.guard import DuplicateGuard
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.provider_accounts import ProviderAccountKind
from mor.shops import extension_copies, magento, registry
from mor.shops.__main__ import (
    StaticConnected,
    StaticCredentials,
    add_static_app,
    connect_static_shop,
    told_to_platform,
)
from mor.shops.comparing import POLL_INTERVAL
from mor.shops.port import (
    AccessGranted,
    AccessRefused,
    CancelCopyResult,
    CatalogPage,
    CopyCancelled,
    CopyLine,
    CopyRefused,
    CopyRequest,
    CreateCopyResult,
    OtherNotice,
    ProductGone,
    RateLimited,
    SessionRefused,
    ShippingAddress,
    ShopBrand,
    ShopOrder,
    ShopPool,
    ShopProduct,
    ShopProfile,
    StaticProbeRequest,
    TooFewLeft,
)
from mor.shops.records import (
    ConnectionState,
    CopyStock,
    OrderCopies,
    ShopApp,
    ShopPlatform,
    SyncMode,
    TokenMode,
)
from mor.shops.store import lock_connection, media_origins_of
from mor.shops.syncing import name_product
from mor.shops.woocommerce import WooCommerceCredentials
from mor.vendor_failures import OutcomeUnknown, Unavailable, UndecodableBody
from tests.helpers import KEYS
from tests.shops.support import (
    STAFF,
    Shops,
    connect_static,
    install,
    open_app,
    the_connection,
    uninstall,
    with_shops,
    work,
    work_after,
)
from tests.shops.test_woocommerce import system_status


NOW = datetime(2027, 1, 5, 9, 0, tzinfo=UTC)
SHOP = ShopDomain("store.example.com")
CREDS = magento.MagentoCredentials(
    consumer_key="ck_test_1",
    consumer_secret="cs_test_secret",
    access_token="at_test_1",
    access_token_secret="ats_test_secret",
)
ENCODED = magento.encode_credentials(CREDS)
APP = ShopApp(
    id=ShopAppId(uuid.UUID(int=2)),
    platform=ShopPlatform.MAGENTO,
    kind=ProviderAccountKind.SANDBOX,
    name="test-magento",
    base_url="",
    timeout=timedelta(seconds=10),
    token_mode=TokenMode.STATIC_CREDENTIAL,
    sync_mode=SyncMode.POLLING,
    client_id=None,
    client_secret=None,
    signing_key=None,
    copies=None,
)
type Answer = Callable[[httpx2.Request], httpx2.Response]


def _json_response(body: object, status: int = 200) -> httpx2.Response:
    return httpx2.Response(
        status,
        content=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )


def _store_configs(
    *, weight_unit: str = "kgs", currency: str = "SGD", locale: str = "en_US"
) -> list[dict[str, object]]:
    return [
        {
            "id": 1,
            "code": "default",
            "website_id": 1,
            "locale": locale,
            "base_currency_code": currency,
            "weight_unit": weight_unit,
            "secure_base_url": f"https://{SHOP}/",
            "secure_base_media_url": "https://media.example.com/media/",
        }
    ]


def _simple_product(
    number: int = 10,
    *,
    sku: str = "TEE-BLK",
    name: str = "Cotton Tee",
    price: float = 25.50,
    weight: float | None = 0.25,
    status: int = 1,
    visibility: int = 4,
    manage_stock: bool = True,
    is_in_stock: bool = True,
    qty: int = 8,
    origin: str | None = "VN",
) -> dict[str, object]:
    custom: list[dict[str, object]] = [
        {"attribute_code": "description", "value": "<p>Soft cotton</p>"}
    ]
    if origin is not None:
        custom.append({"attribute_code": "country_of_manufacture", "value": origin})
    return {
        "id": number,
        "sku": sku,
        "name": name,
        "type_id": "simple",
        "price": price,
        "weight": weight,
        "status": status,
        "visibility": visibility,
        "media_gallery_entries": [
            {"media_type": "image", "disabled": False, "file": "/t/e/tee.jpg"},
            {"media_type": "image", "disabled": True, "file": "/t/e/hidden.jpg"},
        ],
        "extension_attributes": {
            "stock_item": {
                "manage_stock": manage_stock,
                "is_in_stock": is_in_stock,
                "qty": qty,
            }
        },
        "custom_attributes": custom,
    }


def _client(handler: Answer) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(transport=httpx2.MockTransport(handler))


def test_oauth_1a_signature_matches_rfc_5849() -> None:
    rng = random.Random(42)
    url = f"https://{SHOP}/rest/V1/products"
    params = (magento.QueryParam("searchCriteria[pageSize]", "50"),)
    header = magento.oauth_header("GET", url, params, CREDS, NOW, rng)
    assert header.startswith("OAuth ")
    assert 'oauth_signature_method="HMAC-SHA256"' in header
    assert f'oauth_timestamp="{int(NOW.timestamp())}"' in header
    assert f'oauth_consumer_key="{CREDS.consumer_key}"' in header
    assert f'oauth_token="{CREDS.access_token}"' in header
    # Recompute the expected signature independently using the same nonce.
    nonce = random.Random(42).randbytes(16).hex()
    pairs = sorted(
        (
            (quote(k, safe="-._~"), quote(v, safe="-._~"))
            for k, v in (
                ("searchCriteria[pageSize]", "50"),
                ("oauth_consumer_key", CREDS.consumer_key),
                ("oauth_nonce", nonce),
                ("oauth_signature_method", "HMAC-SHA256"),
                ("oauth_timestamp", str(int(NOW.timestamp()))),
                ("oauth_token", CREDS.access_token),
                ("oauth_version", "1.0"),
            )
        )
    )
    param_str = "&".join(f"{k}={v}" for k, v in pairs)
    base = f"GET&{quote(url, safe='-._~')}&{quote(param_str, safe='-._~')}"
    key = (
        f"{quote(CREDS.consumer_secret, safe='-._~')}&"
        f"{quote(CREDS.access_token_secret, safe='-._~')}"
    )
    expected_sig = base64.b64encode(
        hmac.new(key.encode(), base.encode(), hashlib.sha256).digest()
    ).decode()
    assert f'oauth_signature="{quote(expected_sig, safe="-._~")}"' in header


def test_credentials_round_trip_and_rejects_bad_input() -> None:
    assert magento.decode_credentials(ENCODED) == CREDS
    assert magento.decode_credentials("not-json") is None
    assert magento.decode_credentials('{"consumer_key": ""}') is None


def test_pure_helpers() -> None:
    assert registry.admin_frame(APP, str(SHOP)) is None
    assert isinstance(registry.read_session(APP, "tok", NOW), SessionRefused)
    assert registry.verify_webhook(APP, b"{}", "sig") is False
    assert isinstance(
        registry.read_notice(APP.platform, ShopTopic("any"), b"{}"), OtherNotice
    )
    assert (
        magento.product_address(SHOP, ShopProductId("42"))
        == "https://store.example.com/admin/catalog/product/edit/id/42/"
    )


def test_probe_and_read_shop() -> None:
    async def run() -> None:
        def ok(request: httpx2.Request) -> httpx2.Response:
            assert request.headers["authorization"].startswith("OAuth ")
            assert request.url.path == "/rest/V1/store/storeConfigs"
            return _json_response(_store_configs())

        async with _client(ok) as http:
            probed = await registry.ask_access(
                http,
                Environment.TEST,
                APP,
                SHOP,
                StaticProbeRequest(ENCODED),
                NOW,
                random.Random(1),
            )
            assert probed == AccessGranted(
                token=ENCODED, lasts=None, refresh_token=None
            )
            profile = await magento.read_shop(
                http, APP, SHOP, ENCODED, NOW, random.Random(2)
            )
            assert profile == ShopProfile(
                name=str(SHOP),
                country=CountryCode("SG"),
                prices_include_tax=True,
                media_origin="https://media.example.com",
            )
            brand = await registry.read_brand(
                http, Environment.TEST, APP, SHOP, ENCODED, NOW, random.Random(3)
            )
            assert brand == ShopBrand(logo_url=None, brand_color=None)

        async with _client(lambda _r: httpx2.Response(401)) as http:
            refused = await registry.ask_access(
                http,
                Environment.TEST,
                APP,
                SHOP,
                StaticProbeRequest(ENCODED),
                NOW,
                random.Random(1),
            )
            assert isinstance(refused, AccessRefused)

        async with _client(
            lambda _r: httpx2.Response(429, headers={"Retry-After": "12"})
        ) as http:
            limited = await registry.ask_access(
                http,
                Environment.TEST,
                APP,
                SHOP,
                StaticProbeRequest(ENCODED),
                NOW,
                random.Random(1),
            )
            assert isinstance(limited, Unavailable)

        async with _client(lambda _r: httpx2.Response(500)) as http:
            failed = await registry.ask_access(
                http,
                Environment.TEST,
                APP,
                SHOP,
                StaticProbeRequest(ENCODED),
                NOW,
                random.Random(1),
            )
            assert isinstance(failed, OutcomeUnknown)

        async with _client(lambda _r: httpx2.Response(400)) as http:
            bad = await registry.ask_access(
                http,
                Environment.TEST,
                APP,
                SHOP,
                StaticProbeRequest(ENCODED),
                NOW,
                random.Random(1),
            )
            assert isinstance(bad, UndecodableBody)

    asyncio.run(run())


def test_read_simple_product_with_msi_and_weight_units() -> None:
    async def run() -> None:
        def handler(request: httpx2.Request) -> httpx2.Response:
            path = request.url.path
            if path == "/rest/V1/store/storeConfigs":
                return _json_response(_store_configs(weight_unit="lbs"))
            if path == "/rest/V1/products":
                return _json_response(
                    {"items": [_simple_product(weight=1.0, qty=99)], "total_count": 1}
                )
            if path == "/rest/V1/store/websites":
                return _json_response([{"id": 1, "code": "base"}])
            if path == "/rest/V1/inventory/stock-resolver/website/base":
                return _json_response({"stock_id": 2, "name": "Default Stock"})
            if path == "/rest/V1/inventory/get-product-salable-quantity/TEE-BLK/2":
                return _json_response(5)
            return httpx2.Response(404)

        async with _client(handler) as http:
            found = await magento.read_product(
                http, APP, SHOP, ENCODED, ShopProductId("10"), NOW, random.Random(1)
            )
        assert isinstance(found, ShopProduct), found
        assert found.platform_product_id == ShopProductId("10")
        assert found.active is True
        assert found.language == LanguageCode("en")
        assert found.title == "Cotton Tee"
        assert found.description_html == "<p>Soft cotton</p>"
        assert found.image_urls == (
            "https://media.example.com/media/catalog/product/t/e/tee.jpg",
        )
        assert len(found.variants) == 1
        v = found.variants[0]
        assert v.platform_variant_id == ShopVariantId("10")
        assert v.details.merchant_sku == MerchantSku("TEE-BLK")
        assert v.details.price == Money(2550, Currency.SGD)
        # 1 lb = 453.59237 g -> ceil = 454 g
        assert v.details.weight_g == 454
        assert v.details.origin_country == CountryCode("VN")
        # MSI salable quantity (5) takes precedence over legacy stock_item.qty (99).
        assert found.pools == (ShopPool(v.platform_item_id, 5),)

    asyncio.run(run())


def test_read_configurable_product_and_legacy_stock_fallback() -> None:
    async def run() -> None:
        configurable = {
            "id": 20,
            "sku": "DRESS",
            "name": "Linen Dress",
            "type_id": "configurable",
            "status": 1,
            "visibility": 4,
            "weight": 0.4,
            "media_gallery_entries": [],
            "extension_attributes": {
                "configurable_product_options": [
                    {"attribute_id": "141", "label": "Size", "position": 0}
                ]
            },
            "custom_attributes": [
                {"attribute_code": "country_of_manufacture", "value": "VN"}
            ],
        }
        child_s = {
            "id": 21,
            "sku": "DRESS-S",
            "name": "Linen Dress S",
            "type_id": "simple",
            "price": 80,
            "weight": None,
            "status": 1,
            "visibility": 1,
            "extension_attributes": {
                "stock_item": {"manage_stock": True, "is_in_stock": True, "qty": 3}
            },
            "custom_attributes": [{"attribute_code": "size", "value": "9"}],
        }
        child_m = {
            "id": 22,
            "sku": "DRESS-M",
            "name": "Linen Dress M",
            "type_id": "simple",
            "price": 80,
            "weight": 0.45,
            "status": 1,
            "visibility": 1,
            "extension_attributes": {
                "stock_item": {"manage_stock": False, "is_in_stock": True, "qty": 0}
            },
            "custom_attributes": [{"attribute_code": "size", "value": "10"}],
        }

        def handler(request: httpx2.Request) -> httpx2.Response:
            path = request.url.path
            if path == "/rest/V1/store/storeConfigs":
                return _json_response(_store_configs())
            if path == "/rest/V1/products":
                return _json_response({"items": [configurable], "total_count": 1})
            if path == "/rest/V1/store/websites":
                return _json_response([{"id": 1, "code": "base"}])
            if path == "/rest/V1/inventory/stock-resolver/website/base":
                # Simulate MSI disabled -> fallback to legacy stock_item
                return httpx2.Response(404)
            if path == "/rest/V1/products/attributes/141":
                return _json_response(
                    {
                        "attribute_code": "size",
                        "options": [
                            {"value": "9", "label": "Small"},
                            {"value": "10", "label": "Medium"},
                        ],
                    }
                )
            if path == "/rest/V1/configurable-products/DRESS/children":
                return _json_response([child_s, child_m])
            return httpx2.Response(404)

        async with _client(handler) as http:
            found = await magento.read_product(
                http, APP, SHOP, ENCODED, ShopProductId("20"), NOW, random.Random(1)
            )
        assert isinstance(found, ShopProduct), found
        assert found.option_names == ("Size",)
        assert len(found.variants) == 2
        assert found.variants[0].details.option_values == ("Small",)
        assert found.variants[0].details.weight_g == 400  # inherited from parent
        assert found.variants[0].details.origin_country == CountryCode("VN")
        assert found.variants[1].details.option_values == ("Medium",)
        assert found.variants[1].details.weight_g == 450
        small, medium = found.variants
        assert found.pools == (
            ShopPool(small.platform_item_id, 3),
            ShopPool(medium.platform_item_id, None),  # manage_stock=False
        )

    asyncio.run(run())


def _configurable(number: int, sku: str) -> dict[str, object]:
    return {
        "id": number,
        "sku": sku,
        "name": f"Tee {sku}",
        "type_id": "configurable",
        "status": 1,
        "visibility": 4,
        "weight": 0.4,
        "media_gallery_entries": [],
        "extension_attributes": {
            "configurable_product_options": [
                {"attribute_id": "141", "label": "Size", "position": 0}
            ]
        },
        "custom_attributes": [],
    }


@pytest.mark.parametrize("order", list(itertools.permutations(("10", "20", "30"))))
def test_a_simple_product_alone_and_in_two_configurables_is_one_good_in_three_listings(
    database_url: str, order: tuple[str, ...]
) -> None:
    """Read in any order, each is written, and all draw on the one pool."""
    tee = _simple_product(10, qty=8)
    by_id = {
        "10": tee,
        "20": _configurable(20, "SET-A"),
        "30": _configurable(30, "SET-B"),
    }

    def handler(request: httpx2.Request) -> httpx2.Response:
        path = request.url.path
        if path == "/rest/V1/store/storeConfigs":
            return _json_response(_store_configs())
        if path == "/rest/V1/products":
            value = "searchCriteria[filter_groups][0][filters][0][value]"
            item = by_id[request.url.params[value]]
            return _json_response({"items": [item], "total_count": 1})
        if path == "/rest/V1/products/attributes/141":
            return _json_response({"attribute_code": "size", "options": []})
        if path.endswith("/children"):
            return _json_response([tee])
        return httpx2.Response(404)

    async def body(shops: Shops) -> None:
        await install(shops)
        assert (await open_app(shops)).status_code == 200
        connection = await the_connection(shops)
        rng = shops.rng
        async with _client(handler) as http, await connect(shops.url) as conn:
            for number in order:
                platform = ShopProductId(number)
                found = await magento.read_product(
                    http, APP, SHOP, ENCODED, platform, NOW, rng
                )
                assert isinstance(found, ShopProduct), found
                async with transaction(conn):
                    await write_product(
                        conn,
                        connection.merchant_id,
                        connection.id,
                        await name_product(conn, connection.id, platform, NOW, rng),
                        found,
                        connection.copy_number,
                        STAFF,
                        NOW,
                        rng,
                    )
            listings = await one_value(
                conn,
                """
                SELECT string_agg(
                         concat(v.platform_variant_id, ' of ', s.platform_item_id, ': ',
                                s.quantity),
                         ', ' ORDER BY v.platform_variant_id, v.id)
                       AS listings
                FROM variant v JOIN stock_pool s ON s.id = v.stock_pool_id
                """,
                {},
                str,
            )
        assert listings == "10 of 10: 8, 20-10 of 10: 8, 30-10 of 10: 8"

    asyncio.run(with_shops(database_url, "signed", body))


def test_read_page_skips_hidden_children_and_paginates() -> None:
    async def run() -> None:
        hidden_child = _simple_product(11, sku="CHILD-1", visibility=1)
        visible = _simple_product(10, sku="TEE-1", visibility=4)
        virtual = {
            "id": 12,
            "sku": "GIFT-CARD",
            "name": "Gift Card",
            "type_id": "virtual",
            "status": 1,
            "visibility": 4,
        }

        def handler(request: httpx2.Request) -> httpx2.Response:
            path = request.url.path
            if path == "/rest/V1/store/storeConfigs":
                return _json_response(_store_configs())
            if path == "/rest/V1/store/websites":
                return httpx2.Response(404)
            if path == "/rest/V1/products":
                page = request.url.params.get("searchCriteria[currentPage]")
                if page == "1":
                    return _json_response(
                        {"items": [visible, hidden_child, virtual], "total_count": 60}
                    )
                return _json_response({"items": [], "total_count": 60})
            return httpx2.Response(404)

        async with _client(handler) as http:
            first = await magento.read_page(
                http, APP, SHOP, ENCODED, None, NOW, random.Random(1)
            )
            assert isinstance(first, CatalogPage), first
            assert len(first.products) == 1
            assert first.products[0].platform_product_id == ShopProductId("10")
            assert first.next_page == "2"
            assert first.prices_include_tax is True
            assert first.media_origin == "https://media.example.com"

            second = await magento.read_page(
                http, APP, SHOP, ENCODED, "2", NOW, random.Random(2)
            )
            assert isinstance(second, CatalogPage), second
            assert second.next_page is None

        async with _client(
            lambda _r: httpx2.Response(429, headers={"Retry-After": "15"})
        ) as http:
            limited = await magento.read_page(
                http, APP, SHOP, ENCODED, None, NOW, random.Random(3)
            )
            assert limited == RateLimited(timedelta(seconds=15))

        async with _client(
            lambda r: (
                _json_response(_store_configs())
                if r.url.path == "/rest/V1/store/storeConfigs"
                else _json_response({"items": [], "total_count": 0})
            )
        ) as http:
            gone = await magento.read_product(
                http, APP, SHOP, ENCODED, ShopProductId("999"), NOW, random.Random(4)
            )
            assert isinstance(gone, ProductGone)

    asyncio.run(run())


@pytest.mark.parametrize(
    "platform",
    [ShopPlatform.MAGENTO, ShopPlatform.BIGCOMMERCE, ShopPlatform.WOOCOMMERCE],
)
def test_add_and_connect_static_shop_cli_functions(
    database_url: str, platform: ShopPlatform
) -> None:
    async def run() -> None:
        settings = Settings(
            environment=Environment.TEST,
            database_url=database_url,
            self_url="http://127.0.0.1:8741",
            storefront_origin="http://{slug}.localhost:8741",
            secret_keys=KEYS,
            egress_ips=("203.0.113.10",),
            fake_psp_origin="",
        )
        rng = random.Random(7)
        async with await connect(database_url) as conn:
            async with transaction(conn):
                app = await add_static_app(
                    conn, settings, platform, "static-test", NOW, rng
                )
                assert isinstance(app, ShopApp)
                assert app.platform == platform
                assert app.token_mode == TokenMode.STATIC_CREDENTIAL
                assert app.sync_mode == SyncMode.POLLING
                assert app.client_id is None
                assert app.client_secret is None
                shown = told_to_platform(app, settings.egress_ips)
                assert "static_credential" in shown
                assert "polling" in shown
                assert "203.0.113.10" in shown

        async with await connect(database_url) as conn:
            async with transaction(conn):
                seller = await create_merchant(
                    conn,
                    "Linen Co",
                    "Linen Co",
                    CountryCode("SG"),
                    DEFAULT_DAILY_VENDOR_ASKS,
                    STAFF,
                    NOW,
                    rng,
                )

            def answer(request: httpx2.Request) -> httpx2.Response:
                if platform == ShopPlatform.MAGENTO:
                    return _json_response(_store_configs())
                if request.url.path.endswith("/system_status"):
                    return _json_response(system_status())
                if request.url.path.endswith("/woocommerce_weight_unit"):
                    return _json_response({"value": "kg"})
                if request.url.path.endswith("/store"):
                    return _json_response(
                        {
                            "name": "Print shop",
                            "country_code": "SG",
                            "language": "en",
                            "currency": "SGD",
                            "weight_units": "Grams",
                        }
                    )
                return _json_response({"data": {"tax_entered_with_prices": False}})

            domain, expected = SHOP, ("https://media.example.com",)
            credential: StaticCredentials = CREDS
            if platform == ShopPlatform.BIGCOMMERCE:
                domain, expected = ShopDomain("abc123"), ()
                credential = "test-token"
            if platform == ShopPlatform.WOOCOMMERCE:
                expected = (f"https://{SHOP}",)
                credential = WooCommerceCredentials(
                    consumer_key="ck_made-up", consumer_secret="cs_made-up"
                )
            async with _client(answer) as http:
                outcome = await connect_static_shop(
                    conn, http, settings, app, seller.id, domain, credential, NOW, rng
                )
                assert isinstance(outcome, StaticConnected), outcome
                async with transaction(conn):
                    locked = await lock_connection(conn, KEYS, outcome.connection_id)
                    assert locked.state == ConnectionState.CONNECTED
                    assert locked.access is not None
                    assert locked.access.ends_at is None
                    assert locked.access.refresh_token is None
                    assert await media_origins_of(conn, seller.id) == expected

    asyncio.run(run())


def test_static_flavour_connect_revoke_and_polling_in_fake(database_url: str) -> None:
    fake_domain = ShopDomain("linen.example")

    async def body(shops: Shops) -> None:
        # Webhooks are refused on a polling-only app.
        hook = await shops.wired.control.post(
            f"http://mor/webhooks/shop/{shops.app.id}", content=b"{}"
        )
        assert hook.status_code == 404

        token = await install(
            shops, fake_domain, media_origin="https://media.linen.example"
        )
        assert token is not None
        assert await connect_static(shops, fake_domain, token) == 200
        await work(shops)
        conn_row = await the_connection(shops)
        assert conn_row.state == ConnectionState.CONNECTED
        assert conn_row.access is not None
        assert conn_row.access.ends_at is None

        # Revoking the static token (uninstall) sends no webhook; next hourly poll
        # sees 401 -> doubts -> probes -> moves to uninstalled.
        await uninstall(shops, shop=fake_domain)
        await work_after(shops, POLL_INTERVAL)
        ended = await the_connection(shops)
        assert ended.state == ConnectionState.UNINSTALLED

    asyncio.run(with_shops(database_url, "static", body))


# --- order copies & extension capabilities -------------------------------------------


COPY_REQUEST = CopyRequest(
    reference="copy-ref-magento-1",
    order_number=PublicOrderId("ord_019b8a1c7e5d7c3f8a2b4d6e8f0a1b2c"),
    ships_to=ShippingAddress(
        name="A Buyer",
        line1="1 Orchard Rd",
        line2=None,
        city="Singapore",
        region=None,
        postcode="238823",
        country=CountryCode("SG"),
    ),
    lines=(
        CopyLine(
            platform_variant_id=ShopVariantId("20-21"),
            name="Cotton Tee",
            quantity=2,
            unit_price=Money(2550, Currency.SGD),
            takes_stock=True,
        ),
    ),
)


def _create_copy(
    handler: Answer,
    write_key: str = "wk-secret",
) -> CreateCopyResult:
    async def run() -> CreateCopyResult:
        async with _client(handler) as http:
            return await registry.create_copy(
                http, Environment.TEST, APP, SHOP, write_key, COPY_REQUEST
            )

    return asyncio.run(run())


def _cancel_copy(
    handler: Answer,
    *,
    put_back: bool = True,
    write_key: str = "wk-secret",
) -> CancelCopyResult:
    async def run() -> CancelCopyResult:
        async with _client(handler) as http:
            return await registry.cancel_copy(
                http,
                Environment.TEST,
                APP,
                SHOP,
                write_key,
                ShopOrderId("100"),
                put_back=put_back,
            )

    return asyncio.run(run())


def test_magento_advertises_extension_and_stock_taking_copies() -> None:
    assert registry.has_extension(ShopPlatform.MAGENTO) is True
    assert registry.order_copies(ShopPlatform.MAGENTO, None) == OrderCopies(
        stock=CopyStock.TAKES_STOCK,
        guard=DuplicateGuard.VENDOR_CONSTRAINT,
    )


def test_create_copy_sends_write_key_and_parses_order() -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(200, json={"order": "100", "took_stock": True})

    result = _create_copy(handler)
    assert result == ShopOrder(ShopOrderId("100"), took_stock=True)
    assert len(seen) == 1
    req = seen[0]
    assert req.method == "POST"
    assert str(req.url) == f"https://{SHOP}/bordertabby/v1/orders"
    assert req.headers[extension_copies.WRITE_KEY_HEADER] == "wk-secret"
    sent = json_utils.object_or_empty(json_utils.loads(req.content))
    assert sent["reference"] == "copy-ref-magento-1"
    assert sent["order_number"] == "ord_019b8a1c7e5d7c3f8a2b4d6e8f0a1b2c"
    lines = json_utils.list_or_empty(sent["lines"])
    first_line = json_utils.object_or_empty(lines[0])
    assert first_line["variant"] == "20-21"
    assert first_line["price_minor"] == 2550
    assert first_line["currency"] == "SGD"
    assert first_line["takes_stock"] is True


def test_create_copy_maps_errors() -> None:
    assert (
        _create_copy(lambda _: httpx2.Response(409, json={"error": "too_few_left"}))
        == TooFewLeft()
    )
    assert isinstance(
        _create_copy(
            lambda _: httpx2.Response(
                401, json={"code": "bordertabby_rest_unauthorized"}
            )
        ),
        AccessRefused,
    )
    # A firewall's 403 without our error code must not revoke a good key.
    assert isinstance(
        _create_copy(lambda _: httpx2.Response(403, text="Forbidden")),
        UndecodableBody,
    )
    assert _create_copy(
        lambda _: httpx2.Response(422, json={"error": "unknown product"})
    ) == CopyRefused("unknown product")
    assert isinstance(
        _create_copy(lambda _: httpx2.Response(429, headers={"Retry-After": "12"})),
        RateLimited,
    )
    assert isinstance(
        _create_copy(lambda _: httpx2.Response(200, json={"order": ""})),
        UndecodableBody,
    )


def test_cancel_copy_sends_put_back_and_handles_204_and_404() -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(204)

    assert _cancel_copy(handler, put_back=False) == CopyCancelled()
    assert str(seen[0].url) == f"https://{SHOP}/bordertabby/v1/orders/100/cancel"
    assert json_utils.loads(seen[0].content) == {"put_back": False}
    assert _cancel_copy(lambda _: httpx2.Response(404)) == CopyCancelled()
    assert isinstance(
        _cancel_copy(
            lambda _: httpx2.Response(
                401, json={"code": "bordertabby_rest_unauthorized"}
            )
        ),
        AccessRefused,
    )


def test_read_product_fetches_stock_item_when_omitted_from_product() -> None:
    """Real Magento `/V1/products` omits `extension_attributes.stock_item`; we read
    `/V1/stockItems/{sku}` so `manage_stock = false` is untracked and `is_in_stock =
    false` is 0 even when MSI salable quantity is positive."""

    async def run() -> None:
        item = _simple_product(10, sku="TOTE")
        item["extension_attributes"] = {"website_ids": [1]}

        def handler(manage_stock: bool, is_in_stock: bool, msi_qty: int) -> Answer:
            def respond(request: httpx2.Request) -> httpx2.Response:
                path = request.url.path
                if path == "/rest/V1/store/storeConfigs":
                    return _json_response(_store_configs())
                if path == "/rest/V1/products":
                    return _json_response({"items": [item], "total_count": 1})
                if path == "/rest/V1/store/websites":
                    return _json_response([{"id": 1, "code": "base"}])
                if path == "/rest/V1/inventory/stock-resolver/website/base":
                    return _json_response({"stock_id": 1, "name": "Default Stock"})
                if path == "/rest/V1/stockItems/TOTE":
                    return _json_response(
                        {
                            "manage_stock": manage_stock,
                            "is_in_stock": is_in_stock,
                            "qty": 60,
                        }
                    )
                if path == "/rest/V1/inventory/get-product-salable-quantity/TOTE/1":
                    return _json_response(msi_qty)
                return httpx2.Response(404)

            return respond

        async with _client(handler(False, True, 60)) as http:
            untracked = await magento.read_product(
                http, APP, SHOP, ENCODED, ShopProductId("10"), NOW, random.Random(1)
            )
        assert isinstance(untracked, ShopProduct), untracked
        assert untracked.pools[0].quantity is None

        async with _client(handler(True, False, 60)) as http:
            out = await magento.read_product(
                http, APP, SHOP, ENCODED, ShopProductId("10"), NOW, random.Random(2)
            )
        assert isinstance(out, ShopProduct), out
        assert out.pools[0].quantity == 0

        async with _client(handler(True, True, 55)) as http:
            tracked = await magento.read_product(
                http, APP, SHOP, ENCODED, ShopProductId("10"), NOW, random.Random(3)
            )
        assert isinstance(tracked, ShopProduct), tracked
        assert tracked.pools[0].quantity == 55

    asyncio.run(run())


def test_read_configurable_skips_disabled_children() -> None:
    """`/V1/configurable-products/{sku}/children` includes disabled children (`status`
    2); we skip them so buyers never see disabled options."""

    async def run() -> None:
        configurable = _configurable(20, "TEE")
        enabled = _simple_product(21, sku="TEE-S", status=1, visibility=1, qty=5)
        enabled["custom_attributes"] = [{"attribute_code": "size", "value": "9"}]
        disabled = _simple_product(22, sku="TEE-M", status=2, visibility=1, qty=5)
        disabled["custom_attributes"] = [{"attribute_code": "size", "value": "10"}]

        def handler(request: httpx2.Request) -> httpx2.Response:
            path = request.url.path
            if path == "/rest/V1/store/storeConfigs":
                return _json_response(_store_configs())
            if path == "/rest/V1/products":
                return _json_response({"items": [configurable], "total_count": 1})
            if path == "/rest/V1/store/websites":
                return httpx2.Response(404)
            if path == "/rest/V1/products/attributes/141":
                return _json_response(
                    {
                        "attribute_code": "size",
                        "options": [
                            {"value": "9", "label": "S"},
                            {"value": "10", "label": "M"},
                        ],
                    }
                )
            if path == "/rest/V1/configurable-products/TEE/children":
                return _json_response([enabled, disabled])
            return httpx2.Response(404)

        async with _client(handler) as http:
            found = await magento.read_product(
                http, APP, SHOP, ENCODED, ShopProductId("20"), NOW, random.Random(1)
            )
        assert isinstance(found, ShopProduct), found
        assert [v.details.merchant_sku for v in found.variants] == [
            MerchantSku("TEE-S")
        ]

    asyncio.run(run())
