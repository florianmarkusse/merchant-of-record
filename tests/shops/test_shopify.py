"""Shopify's module (docs/design-storefront.md §2, §5, §9) on answers written as its
docs of 27-Dec-2026 say, and as a store of our own answered where a test says so."""

import asyncio
import base64
import copy
import hashlib
import hmac
import json
import random
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs

import httpx2
import pytest
from conventions_core import json_utils
from hypothesis import given, strategies
from joserfc import jwt
from joserfc.jwk import OctKey, RSAKey

from mor.catalog.records import VariantDetails
from mor.ids import (
    BrandColor,
    CountryCode,
    HsCode,
    LanguageCode,
    MerchantSku,
    ShopAppId,
    ShopClientId,
    ShopDomain,
    ShopItemId,
    ShopPersonId,
    ShopProductId,
    ShopTopic,
    ShopVariantId,
)
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.provider_accounts import ProviderAccountKind
from mor.shops import reading, registry, shopify
from mor.shops.port import (
    AccessGranted,
    AccessRefused,
    AccessResult,
    BrandResult,
    CatalogPage,
    OtherNotice,
    ProductChanged,
    ProductGone,
    ProductResult,
    RateLimited,
    RedactionAsked,
    RefreshRequest,
    SessionRefused,
    SessionRequest,
    ShopBrand,
    ShopPool,
    ShopProduct,
    ShopProfile,
    ShopVariant,
    StockChanged,
    UndecodableNotice,
    Uninstalled,
)
from mor.shops.records import (
    OpenedShop,
    ShopApp,
    ShopPlatform,
    SyncMode,
    TokenMode,
)
from mor.shops.signing_keys import public_pem
from mor.vendor_failures import OutcomeUnknown, Unavailable, UndecodableBody
from tests.shops.signing_key import made_up_key
from tests.shops.test_reading_properties import JSON


NOW = datetime(2027, 1, 5, 9, 0, tzinfo=UTC)
SHOP = ShopDomain("linen.myshopify.com")
KEY = made_up_key()
SECRET = "client-secret-of-a-test-at-least-32-bytes"
APP = ShopApp(
    id=ShopAppId(uuid.UUID(int=1)),
    platform=ShopPlatform.SHOPIFY,
    kind=ProviderAccountKind.SANDBOX,
    name="test-shopify",
    base_url="https://admin.shopify.com",
    timeout=timedelta(minutes=30),
    token_mode=TokenMode.SIGNED_KEY,
    sync_mode=SyncMode.WEBHOOKS,
    client_id=ShopClientId("client-1"),
    client_secret=SECRET,
    signing_key=KEY,
    copies=None,
)
PRODUCT = ShopProductId("gid://shopify/Product/7")
type Answer = Callable[[httpx2.Request], httpx2.Response]


def _call[Result](
    answer: Answer, call: Callable[[httpx2.AsyncClient], Awaitable[Result]]
) -> Result:
    async def body() -> Result:
        transport = httpx2.MockTransport(answer)
        async with httpx2.AsyncClient(transport=transport) as http:
            return await call(http)

    return asyncio.run(body())


# --- whose session, and tokens -------------------------------------------------------


def _session(changed: dict[str, object], secret: str = SECRET) -> str:
    issued = int(NOW.timestamp())
    claims: dict[str, object] = {
        "iss": f"https://{SHOP}/admin",
        "dest": f"https://{SHOP}",
        "aud": "client-1",
        "sub": "42",
        "exp": issued + 60,
        "nbf": issued,
    }
    return jwt.encode(
        {"alg": "HS256"}, claims | changed, OctKey.import_key(secret), ["HS256"]
    )


def test_a_session_says_which_shop_and_who() -> None:
    opened = shopify.read_session(APP, _session({}), NOW)
    assert opened == OpenedShop(SHOP, ShopPersonId("42"))
    # Our clock may be a little behind Shopify's.
    behind = NOW - timedelta(seconds=5)
    assert shopify.read_session(APP, _session({}), behind) == opened


@pytest.mark.parametrize(
    "changed",
    [
        {"aud": "another-app"},
        {"exp": int(NOW.timestamp()) - 30},
        {"nbf": int(NOW.timestamp()) + 30},
        {"dest": "https://evil.example", "iss": "https://evil.example/admin"},
        {"dest": "https://evil.example/.myshopify.com"},
        {"dest": "linen.myshopify.com"},
        {"iss": "https://other.myshopify.com/admin"},
        {"sub": 42},
    ],
)
def test_a_session_that_is_not_for_us_is_refused(changed: dict[str, object]) -> None:
    assert isinstance(shopify.read_session(APP, _session(changed), NOW), SessionRefused)


def test_a_session_someone_else_signed_is_refused() -> None:
    forged = _session({}, "another-secret-of-at-least-32-bytes-long")
    assert isinstance(shopify.read_session(APP, forged, NOW), SessionRefused)
    assert isinstance(shopify.read_session(APP, "no.token", NOW), SessionRefused)


def _ask_access(answer: Answer, rng: random.Random) -> AccessResult:
    signed = shopify.sign_request(APP, SHOP, NOW, rng)
    return _call(answer, lambda http: shopify.ask_access(http, APP, SHOP, signed))


def test_a_token_is_asked_for_with_our_own_signature_and_no_secret(
    rng: random.Random,
) -> None:
    asked: list[httpx2.Request] = []

    def answer(request: httpx2.Request) -> httpx2.Response:
        asked.append(request)
        return httpx2.Response(200, json={"access_token": "t-1", "expires_in": 3599})

    granted = AccessGranted(
        token="t-1", lasts=timedelta(seconds=3599), refresh_token=None
    )
    assert _ask_access(answer, rng) == granted
    url = f"https://{SHOP}/admin/oauth/access_token"
    assert (asked[0].method, str(asked[0].url)) == ("POST", url)
    form = parse_qs(asked[0].content.decode())
    assertion = form.pop("client_assertion")[0]
    assert form == {
        "grant_type": ["client_credentials"],
        "client_id": ["client-1"],
        "client_assertion_type": [
            "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"
        ],
    }
    token = jwt.decode(assertion, RSAKey.import_key(public_pem(KEY)), ["RS256"])
    assert token.header["kid"] == KEY.key_id
    claims = token.claims
    assert (claims["iss"], claims["sub"], claims["aud"]) == (
        "client-1",
        "client-1",
        url,
    )
    assert claims["iat"] == int(NOW.timestamp())
    assert 0 < claims["exp"] - claims["iat"] <= 300


@pytest.mark.parametrize("status", [400, 401, 403])
def test_only_a_shop_without_our_app_refuses_a_token(
    status: int, rng: random.Random
) -> None:
    """A wrong key of ours must not disconnect every shop."""

    def answers(error: str) -> Answer:
        return lambda _: httpx2.Response(status, json={"error": error})

    assert isinstance(_ask_access(answers("app_not_installed"), rng), AccessRefused)
    assert isinstance(_ask_access(answers("invalid_client"), rng), UndecodableBody)
    assert isinstance(
        _ask_access(lambda _: httpx2.Response(status, text="<html>"), rng),
        UndecodableBody,
    )


def test_a_shop_that_removed_our_app_is_told_apart(rng: random.Random) -> None:
    """As a real store answers (seen 27-Dec-2026): in HTML unless JSON is asked for."""

    def answers(request: httpx2.Request) -> httpx2.Response:
        if request.headers.get("accept") != "application/json":
            page = "<title>400 - Oauth error app_not_installed</title>"
            return httpx2.Response(400, html=page)
        return httpx2.Response(400, json={"error": "app_not_installed"})

    assert isinstance(_ask_access(answers, rng), AccessRefused)


CUSTOM_APP = ShopApp(
    id=ShopAppId(uuid.UUID(int=2)),
    platform=ShopPlatform.SHOPIFY,
    kind=ProviderAccountKind.SANDBOX,
    name="custom-shopify",
    base_url="https://admin.shopify.com",
    timeout=timedelta(minutes=30),
    token_mode=TokenMode.REFRESH_TOKEN,
    sync_mode=SyncMode.WEBHOOKS,
    client_id=ShopClientId("client-1"),
    client_secret=SECRET,
    signing_key=None,
    copies=None,
)


def _exchange(answer: Answer) -> AccessResult:
    request = SessionRequest("id-token-1")
    return _call(
        answer, lambda http: shopify.ask_access(http, CUSTOM_APP, SHOP, request)
    )


def _refresh(answer: Answer) -> AccessResult:
    request = RefreshRequest("shprt_old")
    return _call(
        answer, lambda http: shopify.ask_access(http, CUSTOM_APP, SHOP, request)
    )


def test_token_exchange_requests_an_expiring_offline_token() -> None:
    asked: list[httpx2.Request] = []

    def answer(request: httpx2.Request) -> httpx2.Response:
        asked.append(request)
        return httpx2.Response(
            200,
            json={
                "access_token": "shpat_1",
                "expires_in": 3600,
                "refresh_token": "shprt_1",
                "refresh_token_expires_in": 7776000,
                "scope": "read_products",
            },
        )

    granted = AccessGranted(
        token="shpat_1", lasts=timedelta(seconds=3600), refresh_token="shprt_1"
    )
    assert _exchange(answer) == granted
    url = f"https://{SHOP}/admin/oauth/access_token"
    assert (asked[0].method, str(asked[0].url)) == ("POST", url)
    assert parse_qs(asked[0].content.decode()) == {
        "grant_type": ["urn:ietf:params:oauth:grant-type:token-exchange"],
        "client_id": ["client-1"],
        "client_secret": [SECRET],
        "subject_token": ["id-token-1"],
        "subject_token_type": ["urn:ietf:params:oauth:token-type:id_token"],
        "requested_token_type": [
            "urn:shopify:params:oauth:token-type:offline-access-token"
        ],
        "expiring": ["1"],
    }


def test_token_exchange_refusals_and_missing_refresh_token() -> None:
    def answers(status: int, body: dict[str, object]) -> Answer:
        return lambda _: httpx2.Response(status, json=body)

    assert isinstance(
        _exchange(answers(400, {"error": "app_not_installed"})), AccessRefused
    )
    assert isinstance(
        _exchange(answers(400, {"error": "invalid_subject_token"})), SessionRefused
    )
    assert isinstance(
        _exchange(answers(401, {"error": "invalid_client"})), UndecodableBody
    )
    assert isinstance(
        _exchange(answers(200, {"access_token": "shpat_1", "expires_in": 3600})),
        UndecodableBody,
    )


def test_refresh_token_renews_an_expiring_offline_token() -> None:
    asked: list[httpx2.Request] = []

    def answer(request: httpx2.Request) -> httpx2.Response:
        asked.append(request)
        return httpx2.Response(
            200,
            json={
                "access_token": "shpat_2",
                "expires_in": 3600,
                "refresh_token": "shprt_2",
                "refresh_token_expires_in": 7776000,
            },
        )

    granted = AccessGranted(
        token="shpat_2", lasts=timedelta(seconds=3600), refresh_token="shprt_2"
    )
    assert _refresh(answer) == granted
    url = f"https://{SHOP}/admin/oauth/access_token"
    assert (asked[0].method, str(asked[0].url)) == ("POST", url)
    assert parse_qs(asked[0].content.decode()) == {
        "grant_type": ["refresh_token"],
        "client_id": ["client-1"],
        "client_secret": [SECRET],
        "refresh_token": ["shprt_old"],
    }


def test_refresh_token_refusals_and_missing_refresh_token() -> None:
    def answers(status: int, body: dict[str, object]) -> Answer:
        return lambda _: httpx2.Response(status, json=body)

    assert isinstance(_refresh(answers(401, {"error": "invalid_grant"})), AccessRefused)
    assert isinstance(
        _refresh(answers(400, {"error": "app_not_installed"})), AccessRefused
    )
    assert isinstance(
        _refresh(answers(401, {"error": "invalid_client"})), UndecodableBody
    )
    assert isinstance(
        _refresh(answers(429, {"error": "too_many_requests"})), UndecodableBody
    )
    assert isinstance(
        _refresh(answers(200, {"access_token": "shpat_2", "expires_in": 3600})),
        UndecodableBody,
    )


# --- how a query ends ----------------------------------------------------------------


def _variant(number: int, **changed: object) -> dict[str, object]:
    return {
        "id": f"gid://shopify/ProductVariant/{number}",
        "sku": f"LIN-{number}",
        "price": "19.90",
        "inventoryQuantity": 5,
        "selectedOptions": [
            {"name": "Colour", "value": "Red"},
            {"name": "Size", "value": "M"},
        ],
        "inventoryItem": {
            "id": f"gid://shopify/InventoryItem/{number}00",
            "tracked": True,
            "countryCodeOfOrigin": "VN",
            "harmonizedSystemCode": "620449",
            "measurement": {"weight": {"value": 0.21, "unit": "KILOGRAMS"}},
        },
    } | changed


def _nodes(nodes: list[dict[str, object]], following: str | None) -> dict[str, object]:
    return {
        "pageInfo": {"hasNextPage": following is not None, "endCursor": following},
        "nodes": nodes,
    }


def _product(
    variants: list[dict[str, object]], following: str | None = None, **changed: object
) -> dict[str, object]:
    return {
        "id": PRODUCT,
        "title": "Linen shirt",
        "descriptionHtml": "<p>Woven.</p>",
        "productType": "Shirts",
        "status": "ACTIVE",
        "hasOnlyDefaultVariant": False,
        "options": [
            {"name": "Colour", "position": 2},
            {"name": "Size", "position": 1},
        ],
        "media": {
            "nodes": [
                {"image": {"url": "https://cdn.shopify.example/1.jpg"}},
                {"image": None},
                {},
            ]
        },
        "variants": _nodes(variants, following),
    } | changed


def _data(currency: str = "SGD", locale: str = "en", **held: object) -> httpx2.Response:
    data: dict[str, object] = {
        "shop": {"currencyCode": currency, "taxesIncluded": True},
        "shopLocales": [
            {"locale": "th", "primary": False},
            {"locale": locale, "primary": True},
        ],
    }
    # Not `json=`, which refuses the infinite numbers that Python reads.
    return httpx2.Response(200, text=json.dumps({"data": data | held}))


def _read(answer: Answer) -> ProductResult:
    return _call(
        answer, lambda http: shopify.read_product(http, APP, SHOP, "t-1", PRODUCT)
    )


def _expected(number: int) -> ShopVariant:
    return ShopVariant(
        ShopVariantId(f"gid://shopify/ProductVariant/{number}"),
        ShopItemId(f"gid://shopify/InventoryItem/{number}00"),
        VariantDetails(
            option_values=("M", "Red"),
            merchant_sku=MerchantSku(f"LIN-{number}"),
            price=Money(1990, Currency.SGD),
            weight_g=210,
            origin_country=CountryCode("VN"),
            merchant_hs_code=HsCode("620449"),
        ),
    )


def _pools(*numbers: int) -> tuple[ShopPool, ...]:
    pools: list[ShopPool] = []
    for number in numbers:
        pools.append(ShopPool(_expected(number).platform_item_id, 5))
    return tuple(pools)


def test_a_product_is_read_with_every_page_of_its_variants() -> None:
    asked: list[object] = []

    def answer(request: httpx2.Request) -> httpx2.Response:
        assert str(request.url) == f"https://{SHOP}/admin/api/2026-10/graphql.json"
        assert request.headers["x-shopify-access-token"] == "t-1"
        body = json_utils.object_or_empty(json_utils.loads(request.content))
        variables = json_utils.object_or_empty(body["variables"])
        assert variables["id"] == PRODUCT
        asked.append(variables["after"])
        if variables["after"] is None:
            return _data(product=_product([_variant(1), _variant(2)], "c-1"))
        return _data(product=_product([_variant(3)]))

    assert _read(answer) == ShopProduct(
        platform_product_id=PRODUCT,
        active=True,
        language=LanguageCode("en"),
        title="Linen shirt",
        description_html="<p>Woven.</p>",
        product_type="Shirts",
        option_names=("Size", "Colour"),
        image_urls=("https://cdn.shopify.example/1.jpg",),
        variants=(_expected(1), _expected(2), _expected(3)),
        pools=_pools(1, 2, 3),
    )
    assert asked == [None, "c-1"]


def test_variants_without_an_end_are_given_up() -> None:
    assert isinstance(
        _read(lambda _: _data(product=_product([], "again"))), UndecodableBody
    )


def test_a_deleted_product_is_gone() -> None:
    assert _read(lambda _: _data(product=None)) == ProductGone()


def _throttled(available: float, restored: float) -> httpx2.Response:
    return httpx2.Response(
        200,
        json={
            "errors": [{"message": "Throttled", "extensions": {"code": "THROTTLED"}}],
            "extensions": {
                "cost": {
                    "requestedQueryCost": 452,
                    "throttleStatus": {
                        "maximumAvailable": 2000.0,
                        "currentlyAvailable": available,
                        "restoreRate": restored,
                    },
                }
            },
        },
    )


@pytest.mark.parametrize(
    ("available", "restored", "seconds"),
    [(2, 100.0, 5), (451.5, 100.0, 1), (1000, 100.0, 1), (0, 1e-300, 3600), (0, 0, 1)],
)
def test_a_throttled_query_is_asked_again_once_its_points_are_back(
    available: float, restored: float, seconds: int
) -> None:
    ended = _read(lambda _: _throttled(available, restored))
    assert ended == RateLimited(timedelta(seconds=seconds))


@pytest.mark.parametrize("status", [402, 403, 404, 423])
def test_a_shop_that_is_closed_to_us_has_not_removed_our_app(status: int) -> None:
    assert isinstance(_read(lambda _: httpx2.Response(status)), UndecodableBody)


def test_a_query_ends_as_the_platform_says() -> None:
    def failed(code: str) -> httpx2.Response:
        errors = [{"message": "no", "extensions": {"code": code}}]
        return httpx2.Response(200, json={"data": None, "errors": errors})

    def refuse(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("refused", request=request)

    assert isinstance(_read(lambda _: httpx2.Response(401)), AccessRefused)
    assert isinstance(_read(lambda _: httpx2.Response(502)), OutcomeUnknown)
    assert isinstance(_read(lambda _: failed("INTERNAL_SERVER_ERROR")), OutcomeUnknown)
    assert isinstance(_read(lambda _: failed("ACCESS_DENIED")), UndecodableBody)
    assert isinstance(_read(lambda _: httpx2.Response(200, text="<")), UndecodableBody)
    assert isinstance(_read(refuse), Unavailable)
    limited = httpx2.Response(429, headers={"retry-after": "30"})
    assert _read(lambda _: limited) == RateLimited(timedelta(seconds=30))


# --- what a product says -------------------------------------------------------------


def _details(currency: str = "SGD", **changed: object) -> VariantDetails | str:
    """Of a product's only variant; why, when it cannot be read."""
    read = _read(lambda _: _data(currency, product=_product([_variant(1, **changed)])))
    if isinstance(read, UndecodableBody):
        return read.detail
    assert isinstance(read, ShopProduct)
    return read.variants[0].details


@pytest.mark.parametrize(
    ("currency", "price", "minor"),
    [
        ("SGD", "19.9", 1990),
        ("SGD", "19.9000", 1990),
        ("SGD", "0.00", 0),
        ("VND", "890000.00", 890_000),
        ("VND", "890000", 890_000),
        ("SGD", "19.905", None),
        ("IDR", "1234.56", None),
        ("SGD", "-1.00", None),
        ("SGD", "", None),
        ("SGD", None, None),
    ],
)
def test_a_price_is_the_one_the_merchant_named_or_none(
    currency: str, price: str | None, minor: int | None
) -> None:
    details = _details(currency, price=price)
    if minor is None:
        assert isinstance(details, str)
        assert details.startswith("price")
    else:
        assert isinstance(details, VariantDetails)
        assert details.price == Money(minor, Currency(currency))


def _item(**changed: object) -> dict[str, object]:
    return json_utils.object_or_empty(_variant(1)["inventoryItem"]) | changed


def test_stock_the_shop_does_not_count_is_none() -> None:
    item = _expected(1).platform_item_id
    uncounted = {"inventoryQuantity": 0, "inventoryItem": _item(tracked=False)}
    for changed, quantity in ((uncounted, None), ({"inventoryQuantity": -2}, -2)):
        answer = _product([_variant(1) | changed])
        read = _read(lambda _, answer=answer: _data(product=answer))
        assert isinstance(read, ShopProduct)
        assert read.pools == (ShopPool(item, quantity),)
    assert isinstance(_details(inventoryQuantity=None), str)
    assert isinstance(_details(inventoryItem=_item(tracked=None)), str)


@pytest.mark.parametrize(
    ("value", "unit", "grams"),
    [
        (210, "GRAMS", 210),
        (0.29, "KILOGRAMS", 290),
        (1, "POUNDS", 454),
        (3.5, "OUNCES", 100),
        (0.0, "GRAMS", None),
        (1e300, "KILOGRAMS", None),
        (1, "STONES", None),
        ("1", "GRAMS", None),
    ],
)
def test_a_weight_is_in_grams_rounded_up(
    value: object, unit: str, grams: int | None
) -> None:
    measurement = {"weight": {"value": value, "unit": unit}}
    details = _details(inventoryItem=_item(measurement=measurement))
    assert isinstance(details, VariantDetails)
    assert details.weight_g == grams


def test_a_product_with_one_variant_only_has_no_options() -> None:
    """Shopify makes up the option `Title` with the value `Default Title`."""
    made_up = [{"name": "Title", "value": "Default Title"}]
    only = _product(
        [_variant(1, selectedOptions=made_up)],
        hasOnlyDefaultVariant=True,
        options=[{"name": "Title", "position": 1}],
    )
    read = _read(lambda _: _data(product=only))
    assert isinstance(read, ShopProduct)
    assert (read.option_names, read.variants[0].details.option_values) == ((), ())


@pytest.mark.parametrize("status", ["DRAFT", "ARCHIVED", "UNLISTED"])
def test_a_product_not_offered_to_all_is_inactive(status: str) -> None:
    read = _read(lambda _: _data(product=_product([_variant(1)], status=status)))
    assert isinstance(read, ShopProduct)
    assert not read.active


@pytest.mark.parametrize(
    ("locale", "expected"),
    [("vi", "vi"), ("pt-BR", "pt"), ("zh-TW", "zh"), ("fil", "tl"), ("ckb", None)],
)
def test_the_texts_are_in_the_shops_main_language(
    locale: str, expected: str | None
) -> None:
    read = _read(lambda _: _data(locale=locale, product=_product([_variant(1)])))
    if expected is None:
        assert isinstance(read, UndecodableBody)
    else:
        assert isinstance(read, ShopProduct)
        assert read.language == expected


def test_a_page_lists_what_it_cannot_read_whole_by_its_id() -> None:
    other = "gid://shopify/Product/8"
    third = "gid://shopify/Product/9"
    listed = [
        _product([_variant(1)]),
        _product([_variant(2)], "more", id=other),
        _product([_variant(3, price="?")], id=third),
    ]
    asked: list[object] = []

    def answer(request: httpx2.Request) -> httpx2.Response:
        body = json_utils.object_or_empty(json_utils.loads(request.content))
        asked.append(json_utils.object_or_empty(body["variables"])["page"])
        return _data(products=_nodes(listed, "p-2"))

    page = _call(answer, lambda http: shopify.read_page(http, APP, SHOP, "t", "p-1"))
    assert isinstance(page, CatalogPage)
    assert (page.next_page, asked) == ("p-2", ["p-1"])
    assert page.prices_include_tax
    assert [each.platform_product_id for each in page.products] == [
        PRODUCT,
        other,
        third,
    ]
    # The same whichever call brought it, or each night would read it again.
    alone = _read(lambda _: _data(product=_product([_variant(1)])))
    assert page.products[0].product == alone
    assert (page.products[1].product, page.products[2].product) == (None, None)


def test_a_shop_is_called_by_its_name_and_country() -> None:
    shop: dict[str, object] = {
        "name": " Linen & Co ",
        "taxesIncluded": True,
        "shopAddress": {"countryCodeV2": "VN"},
    }

    def read(answer: httpx2.Response) -> object:
        return _call(
            lambda _: answer, lambda http: shopify.read_shop(http, APP, SHOP, "t")
        )

    named = httpx2.Response(200, json={"data": {"shop": shop}})
    assert read(named) == ShopProfile(
        name="Linen & Co", country=CountryCode("VN"), prices_include_tax=True
    )
    unsaid = httpx2.Response(200, json={"data": {"shop": shop | {"taxesIncluded": 1}}})
    assert isinstance(read(unsaid), UndecodableBody)
    assert isinstance(read(_throttled(0, 100)), OutcomeUnknown)


def _brand(answer: Answer) -> BrandResult:
    return _call(answer, lambda http: shopify.read_brand(http, APP, SHOP, "t"))


def _look(brand: object) -> httpx2.Response:
    return httpx2.Response(200, json={"data": {"shop": {"brand": brand}}})


def test_a_shops_logo_and_main_color_are_read_with_the_admin_token() -> None:
    logo = "https://cdn.shopify.com/s/files/1/logo.png?width=720"
    asked: list[httpx2.Request] = []

    def answer(request: httpx2.Request) -> httpx2.Response:
        asked.append(request)
        colors = {"primary": [{"background": "#1D5FD1"}, {"background": "#000000"}]}
        return _look({"logo": {"image": {"url": logo}}, "colors": colors})

    assert _brand(answer) == ShopBrand(logo, BrandColor("#1d5fd1"))
    assert str(asked[0].url) == f"https://{SHOP}/api/2026-10/graphql.json"
    assert asked[0].headers["Shopify-Storefront-Private-Token"] == "t"


@pytest.mark.parametrize(
    "brand",
    [
        None,
        {"logo": None, "colors": {"primary": []}},
        {"logo": {"image": None}, "colors": {"primary": [{"background": None}]}},
        {
            "logo": {"image": {"url": "http://cdn.shopify.com/logo.png"}},
            "colors": {"primary": [{"background": "red; } body { display: none"}]},
        },
    ],
)
def test_a_shop_without_a_brand_we_can_use_has_none(brand: object) -> None:
    assert _brand(lambda _: _look(brand)) == ShopBrand(None, None)


def _denied(status: int) -> httpx2.Response:
    """As a store answered on 28-Dec-2026, with 403, to a token without the permission
    and to one it does not know."""
    errors = [{"message": "", "extensions": {"code": "ACCESS_DENIED"}}]
    return httpx2.Response(status, json={"errors": errors})


def _may(*scopes: str) -> httpx2.Response:
    handles = [{"handle": scope} for scope in scopes]
    installation = {"accessScopes": handles}
    return httpx2.Response(200, json={"data": {"currentAppInstallation": installation}})


def _refused_brand(refusal: httpx2.Response, admin: httpx2.Response) -> BrandResult:
    def answer(request: httpx2.Request) -> httpx2.Response:
        if not request.url.path.startswith("/admin/"):
            return refusal
        assert request.headers["X-Shopify-Access-Token"] == "t"
        return admin

    return _brand(answer)


@pytest.mark.parametrize("status", [200, 403])
def test_a_shop_that_did_not_let_us_read_its_brand_has_none(status: int) -> None:
    ended = _refused_brand(_denied(status), _may("read_products", "read_locales"))
    assert ended == ShopBrand(None, None)


@pytest.mark.parametrize("status", [200, 403])
def test_a_token_no_longer_good_does_not_say_that_a_shop_has_no_brand(
    status: int,
) -> None:
    ended = _refused_brand(_denied(status), httpx2.Response(401))
    assert isinstance(ended, AccessRefused)


def test_a_brand_refused_for_no_reason_we_know_is_asked_again() -> None:
    allowed = _may("read_products", "unauthenticated_read_product_listings")
    assert isinstance(_refused_brand(_denied(403), allowed), UndecodableBody)
    unsaid = httpx2.Response(200, json={"data": {"currentAppInstallation": None}})
    assert isinstance(_refused_brand(_denied(403), unsaid), UndecodableBody)
    limited = _refused_brand(_denied(403), httpx2.Response(429))
    assert isinstance(limited, RateLimited)
    assert isinstance(
        _refused_brand(_denied(403), httpx2.Response(502)), OutcomeUnknown
    )


def test_a_brand_query_ends_as_the_platform_says() -> None:
    assert isinstance(_brand(lambda _: httpx2.Response(401)), AccessRefused)
    assert isinstance(_brand(lambda _: httpx2.Response(429)), RateLimited)
    assert isinstance(_brand(lambda _: httpx2.Response(500)), OutcomeUnknown)
    assert isinstance(_brand(lambda _: _throttled(0, 100)), RateLimited)
    nothing = httpx2.Response(200, json={"data": {}})
    assert isinstance(_brand(lambda _: nothing), UndecodableBody)


# Where one value of the answer is another: the path to it.
PLACES: tuple[tuple[str | int, ...], ...] = (
    ("title",),
    ("descriptionHtml",),
    ("productType",),
    ("status",),
    ("hasOnlyDefaultVariant",),
    ("options",),
    ("options", 0),
    ("options", 0, "name"),
    ("options", 0, "position"),
    ("media",),
    ("media", "nodes", 0),
    ("media", "nodes", 0, "image", "url"),
    ("variants",),
    ("variants", "pageInfo"),
    ("variants", "nodes", 0),
    ("variants", "nodes", 0, "id"),
    ("variants", "nodes", 0, "price"),
    ("variants", "nodes", 0, "inventoryQuantity"),
    ("variants", "nodes", 0, "selectedOptions"),
    ("variants", "nodes", 0, "selectedOptions", 0, "value"),
    ("variants", "nodes", 0, "inventoryItem"),
    ("variants", "nodes", 0, "inventoryItem", "id"),
    ("variants", "nodes", 0, "inventoryItem", "tracked"),
    ("variants", "nodes", 0, "inventoryItem", "measurement", "weight"),
    ("variants", "nodes", 0, "inventoryItem", "measurement", "weight", "value"),
)


def _put(answer: object, place: tuple[str | int, ...], value: object) -> None:
    match place[0]:
        case str() as key:
            assert json_utils.is_object(answer)
            if len(place) == 1:
                answer[key] = value
            else:
                _put(answer[key], place[1:], value)
        case int() as number:
            assert json_utils.is_list(answer)
            if len(place) == 1:
                answer[number] = value
            else:
                _put(answer[number], place[1:], value)


@given(place=strategies.sampled_from(PLACES), value=JSON)
def test_any_answer_is_a_product_or_undecodable(
    place: tuple[str | int, ...], value: object
) -> None:
    answer = copy.deepcopy(_product([_variant(1)]))
    _put(answer, place, value)
    read = _read(lambda _: _data(product=answer))
    assert isinstance(read, ShopProduct | UndecodableBody)
    if isinstance(read, ShopProduct):
        assert read.title.strip() != ""
        for variant in read.variants:
            details = variant.details
            assert len(details.option_values) == len(read.option_names)
            assert details.price.amount_minor >= 0
            assert details.weight_g is None or details.weight_g > 0
        for pool in read.pools:
            assert pool.quantity is None or reading.is_count(pool.quantity)


# --- webhooks ------------------------------------------------------------------------


def test_a_webhook_is_signed_in_base64() -> None:
    body = b'{"id": 7}'
    mac = hmac.new(SECRET.encode(), body, hashlib.sha256)
    signature = base64.b64encode(mac.digest()).decode()
    assert shopify.verify_webhook(APP, body, signature)
    assert not shopify.verify_webhook(APP, body + b" ", signature)
    assert not shopify.verify_webhook(APP, body, mac.hexdigest())
    assert not shopify.verify_webhook(APP, body, "é")
    assert not shopify.verify_webhook(APP, body, None)


def test_a_webhook_names_a_product_or_an_item() -> None:
    def notice(about: str, body: object) -> object:
        return shopify.read_notice(ShopTopic(about), json.dumps(body).encode())

    item = StockChanged(ShopItemId("gid://shopify/InventoryItem/100"))
    for topic in ("products/create", "products/update", "products/delete"):
        assert notice(topic, {"id": 7}) == ProductChanged(PRODUCT)
    level = {"inventory_item_id": 100, "location_id": 5, "available": 3}
    assert notice("inventory_levels/update", level) == item
    assert notice("inventory_items/update", {"id": 100, "tracked": False}) == item
    assert notice("app/uninstalled", {"id": 1}) == Uninstalled()
    assert notice("orders/create", {"id": 1}) == OtherNotice()


def test_the_privacy_webhooks_ask_for_a_deletion_or_are_about_a_customer() -> None:
    body = b'{"shop_id": 1, "shop_domain": "silk.myshopify.com"}'
    assert shopify.read_notice(ShopTopic("shop/redact"), body) == RedactionAsked()
    assert not registry.is_about_customers(APP, ShopTopic("shop/redact"))
    for topic in ("customers/data_request", "customers/redact"):
        assert registry.is_about_customers(APP, ShopTopic(topic))
        assert shopify.read_notice(ShopTopic(topic), None) == OtherNotice()


@pytest.mark.parametrize("about", ["products/update", "inventory_levels/update"])
def test_a_webhook_whose_body_we_deleted_tells_nothing(about: str) -> None:
    assert shopify.read_notice(ShopTopic(about), None) == OtherNotice()


@given(body=strategies.one_of(strategies.binary(max_size=60), JSON.map(json.dumps)))
def test_any_webhook_is_a_notice(body: bytes | str) -> None:
    raw = body if isinstance(body, bytes) else body.encode()
    for topic in ("products/update", "inventory_levels/update"):
        assert isinstance(
            shopify.read_notice(ShopTopic(topic), raw),
            ProductChanged | StockChanged | UndecodableNotice,
        )
