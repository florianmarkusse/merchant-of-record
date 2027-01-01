"""WooCommerce's module (docs/design-storefront.md §12) on answers cut down from those
of a real 11.4.2 with made-up goods, of 30-Dec-2026."""

import asyncio
import base64
import json
import random
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import httpx2
import pytest
from conventions_core import json_utils
from hypothesis import given, strategies

from mor.config import Environment
from mor.ids import (
    CountryCode,
    HsCode,
    LanguageCode,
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
from mor.provider_accounts import ProviderAccountKind
from mor.shops import extension_copies, registry, woocommerce
from mor.shops.port import (
    AccessRefused,
    CancelCopyResult,
    CatalogPage,
    CopyCancelled,
    CopyLine,
    CopyRefused,
    CopyRequest,
    CreateCopyResult,
    PageResult,
    ProductGone,
    ProductResult,
    ProfileResult,
    RateLimited,
    ShippingAddress,
    ShopOrder,
    ShopPool,
    ShopProduct,
    ShopProfile,
    TooFewLeft,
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
SHOP = ShopDomain("linen.example")
TOKEN = woocommerce.encode_credentials(
    woocommerce.WooCommerceCredentials(
        consumer_key="ck_made-up", consumer_secret="cs_made-up"
    )
)
APP = ShopApp(
    id=ShopAppId(uuid.UUID(int=4)),
    platform=ShopPlatform.WOOCOMMERCE,
    kind=ProviderAccountKind.SANDBOX,
    name="test-woocommerce",
    base_url="",
    timeout=timedelta(seconds=10),
    token_mode=TokenMode.STATIC_CREDENTIAL,
    sync_mode=SyncMode.POLLING,
    client_id=None,
    client_secret=None,
    signing_key=None,
    copies=None,
)
API = "/wp-json/wc/v3"


def system_status(**settings: object) -> dict[str, object]:
    return {
        "environment": {"language": "en_US"},
        "settings": {
            "currency": "SGD",
            "store_base_country": "SG",
            "prices_include_tax": True,
        }
        | settings,
    }


def _simple(key: int, **own: object) -> dict[str, object]:
    return {
        "id": key,
        "type": "simple",
        "name": "Linen scarf &amp; band",
        "status": "publish",
        "catalog_visibility": "visible",
        "post_password": "",
        "virtual": False,
        "description": "<p>Woven.</p>\n",
        "sku": "SCARF",
        "price": "12",
        "weight": "0.2",
        "manage_stock": True,
        "stock_quantity": 5,
        "stock_status": "instock",
        "images": [
            {"src": f"https://{SHOP}/wp-content/uploads/scarf.jpg"},
            {"src": "https://cdn.example/scarf.jpg"},
        ],
        "attributes": [],
        "customs_country_of_origin": "VN",
        "customs_commodity_code": "621410001234",
    } | own


def _attribute(name: str, *options: str, number: int = 0) -> dict[str, object]:
    slug = f"pa_{name.lower()}" if number else name
    return {
        "id": number,
        "name": name,
        "slug": slug,
        "variation": True,
        "options": list(options),
    }


COLOUR = _attribute("Colour", "Red", "Sea &amp; sand", number=1)
SIZE = _attribute("Shirt Size", "S", "M", "L & XL")
CARE = _attribute("Care", "Cold") | {"variation": False}


def _shirt(**own: object) -> dict[str, object]:
    shirt = {
        "type": "variable",
        "name": "Linen shirt",
        "sku": "SHIRT",
        "price": "30",
        "stock_quantity": 7,
        "attributes": [COLOUR, SIZE, CARE],
    }
    return _simple(17, **(shirt | own))


def _variation(key: int, colour: str, size: str, **own: object) -> dict[str, object]:
    """`colour`, `size`: empty for any."""
    chosen: list[dict[str, object]] = []
    if colour:
        chosen.append({"id": 1, "name": "Colour", "slug": "pa_colour"})
        chosen[-1]["option"] = colour
    if size:  # an attribute of the product's own, whose slug reads otherwise here
        chosen.append({"id": 0, "name": "Shirt Size", "slug": "shirt-size"})
        chosen[-1]["option"] = size
    return {
        "id": key,
        "status": "publish",
        "virtual": False,
        "sku": "SHIRT",
        "price": "30",
        "weight": "0.25",
        "manage_stock": "parent",
        "stock_quantity": 7,
        "stock_status": "instock",
        "attributes": chosen,
        "menu_order": 0,
        "customs_country_of_origin": "VN",
        "customs_commodity_code": None,
    } | own


def _reply(data: object, pages: int | None = None) -> httpx2.Response:
    headers = {} if pages is None else {"X-WP-TotalPages": str(pages)}
    return httpx2.Response(200, content=json.dumps(data).encode(), headers=headers)


def _error(status: int, code: str) -> httpx2.Response:
    return httpx2.Response(status, content=json.dumps({"code": code}).encode())


type Answer = Callable[[httpx2.Request], httpx2.Response]


@dataclass(frozen=True, kw_only=True)
class _Fixed:
    """A shop that has these products, and these variations of any variable one."""

    products: Sequence[Mapping[str, object]]
    variations: Sequence[Mapping[str, object]] = ()
    status: Mapping[str, object] | None = None
    unit: str = "kg"


def _shop_with(shop: _Fixed) -> Answer:
    def answer(request: httpx2.Request) -> httpx2.Response:
        assert request.method == "GET"
        assert request.url.host == SHOP and request.url.scheme == "https"
        sent = request.headers["Authorization"].removeprefix("Basic ")
        assert base64.b64decode(sent) == b"ck_made-up:cs_made-up"
        assert "cs_made-up" not in str(request.url)
        path = request.url.path.removeprefix(API)
        if path == "/system_status":
            # Without it, the shop calls other sites to answer.
            assert "_fields" in request.url.params
            return _reply(shop.status or system_status())
        if path == "/settings/products/woocommerce_weight_unit":
            return _reply({"value": shop.unit})
        number = int(request.url.params.get("page", "1"))
        if path == "/products":
            return _reply(shop.products[number - 1 : number], len(shop.products))
        if path.endswith("/variations"):
            size = int(request.url.params["per_page"])
            start = (number - 1) * size
            pages = -(-len(shop.variations) // size)
            return _reply(shop.variations[start : start + size], pages)
        for product in shop.products:
            if path == f"/products/{product['id']}":
                return _reply(product)
        return _error(404, "woocommerce_rest_product_invalid_id")

    return answer


def _read(answer: Answer, rng: random.Random, key: str = "17") -> ProductResult:
    async def run() -> ProductResult:
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(answer)) as http:
            return await registry.read_product(
                http,
                Environment.TEST,
                APP,
                SHOP,
                TOKEN,
                ShopProductId(key),
                NOW,
                rng,
            )

    return asyncio.run(run())


def _read_page(
    answer: Answer, rng: random.Random, page: str | None = None
) -> PageResult:
    async def run() -> PageResult:
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(answer)) as http:
            return await registry.read_page(
                http, Environment.TEST, APP, SHOP, TOKEN, page, NOW, rng
            )

    return asyncio.run(run())


def _read_shop(answer: Answer, rng: random.Random, token: str = TOKEN) -> ProfileResult:
    async def run() -> ProfileResult:
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(answer)) as http:
            return await registry.read_shop(
                http, Environment.TEST, APP, SHOP, token, NOW, rng
            )

    return asyncio.run(run())


def _found(answer: Answer, rng: random.Random, key: str = "17") -> ShopProduct:
    product = _read(answer, rng, key)
    assert isinstance(product, ShopProduct), product
    return product


# --- the shop, and how a call ends ---------------------------------------------------


def test_a_shop_says_where_it_is_and_whether_its_prices_include_tax(
    rng: random.Random,
) -> None:
    assert _read_shop(_shop_with(_Fixed(products=())), rng) == ShopProfile(
        name=SHOP,
        country=CountryCode("SG"),
        prices_include_tax=True,
        media_origin=f"https://{SHOP}",
    )


def test_only_woocommerces_own_refusal_says_that_our_key_is_no_good(
    rng: random.Random,
) -> None:
    """A firewall's would else close the storefront."""
    for status in (401, 403):
        refused = _error(status, "woocommerce_rest_cannot_view")
        assert _read_shop(lambda _, refused=refused: refused, rng) == AccessRefused(
            "woocommerce_rest_cannot_view"
        )
        for blocked in (
            httpx2.Response(status, content=b"<h1>Blocked</h1>"),
            _error(status, "rest_forbidden"),
        ):
            assert _read_shop(
                lambda _, blocked=blocked: blocked, rng
            ) == UndecodableBody(f"status {status}")
    assert isinstance(
        _read_shop(_shop_with(_Fixed(products=())), rng, "no key"), AccessRefused
    )


def test_a_product_is_gone_only_where_the_shop_says_so(rng: random.Random) -> None:
    assert _read(_shop_with(_Fixed(products=(_shirt(),))), rng, "99") == ProductGone()

    def lost(request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith("/17"):
            return _error(404, "rest_no_route")
        return _shop_with(_Fixed(products=()))(request)

    assert _read(lost, rng) == UndecodableBody("status 404")


def test_a_busy_or_broken_shop_is_asked_again(rng: random.Random) -> None:
    def answer_with(last: httpx2.Response) -> Answer:
        def answer(request: httpx2.Request) -> httpx2.Response:
            if request.url.path.endswith("/variations"):
                return last
            return _shop_with(_Fixed(products=(_shirt(),)))(request)

        return answer

    busy = httpx2.Response(429, headers={"Retry-After": "7"})
    for result in (_read(answer_with(busy), rng), _read_page(answer_with(busy), rng)):
        assert result == RateLimited(timedelta(seconds=7))
    broken = httpx2.Response(502)
    assert isinstance(_read_page(answer_with(broken), rng), OutcomeUnknown)


def test_a_page_lists_what_we_cannot_read_and_leaves_out_what_is_no_goods(
    rng: random.Random,
) -> None:
    answer = _shop_with(
        _Fixed(
            products=(
                _simple(10),
                _simple(11, price="a lot"),
                _simple(16, type="grouped"),
            ),
        )
    )
    first, second = _read_page(answer, rng), _read_page(answer, rng, "2")
    assert isinstance(first, CatalogPage) and isinstance(second, CatalogPage)
    assert first.next_page == "2" and first.prices_include_tax
    assert first.media_origin == f"https://{SHOP}"
    assert first.products[0].product == _found(answer, rng, "10")
    assert second.products[0].platform_product_id == "11"
    assert second.products[0].product is None
    last = _read_page(answer, rng, "3")
    assert isinstance(last, CatalogPage)
    assert last.products == () and last.next_page is None
    assert _read(answer, rng, "16") == ProductGone()


# --- one product ---------------------------------------------------------------------


def test_a_simple_product_is_read_whole(rng: random.Random) -> None:
    found = _found(_shop_with(_Fixed(products=(_simple(10),))), rng, "10")
    assert found.active
    assert found.language == LanguageCode("en")
    assert found.title == "Linen scarf & band"
    assert found.option_names == ()
    # The other is on a host that our pages' policy does not name.
    assert found.image_urls == (f"https://{SHOP}/wp-content/uploads/scarf.jpg",)
    assert found.pools == (ShopPool(ShopItemId("10"), 5),)
    [variant] = found.variants
    assert variant.platform_variant_id == "10"
    details = variant.details
    assert details.merchant_sku == "SCARF"
    assert details.price == Money(1200, Currency.SGD)
    assert details.weight_g == 200
    assert details.origin_country == CountryCode("VN")
    assert details.merchant_hs_code == HsCode("6214100012")  # of its 12 digits


@pytest.mark.parametrize(
    ("unit", "grams"), [("kg", 2000), ("g", 2), ("lbs", 908), ("oz", 57)]
)
def test_a_weight_is_in_the_shops_unit(
    unit: str, grams: int, rng: random.Random
) -> None:
    answer = _shop_with(_Fixed(products=(_simple(10, weight="2"),), unit=unit))
    assert _found(answer, rng, "10").variants[0].details.weight_g == grams


@pytest.mark.parametrize(
    "own",
    [
        {"status": "draft"},
        {"catalog_visibility": "hidden"},
        {"post_password": "x"},
        {"virtual": True},
    ],
)
def test_what_a_visitor_of_the_shop_does_not_find_is_inactive(
    own: dict[str, object], rng: random.Random
) -> None:
    assert not _found(
        _shop_with(_Fixed(products=(_simple(10, **own),))), rng, "10"
    ).active


def test_a_product_without_a_price_has_no_variant(rng: random.Random) -> None:
    found = _found(_shop_with(_Fixed(products=(_simple(10, price=""),))), rng, "10")
    assert found.variants == () and found.pools == ()


@pytest.mark.parametrize(
    ("own", "count"),
    [
        ({"manage_stock": False, "stock_quantity": None}, None),
        ({"manage_stock": False, "stock_status": "outofstock"}, 0),
        ({"manage_stock": False, "stock_status": "onbackorder"}, 0),
        ({"stock_quantity": 3, "stock_status": "outofstock"}, 0),
        ({"stock_quantity": -2, "stock_status": "onbackorder"}, 0),
        ({"stock_quantity": 2.5}, 2),
        ({"stock_quantity": None}, 0),
    ],
)
def test_stock_is_what_the_shop_would_send_now(
    own: dict[str, object], count: int | None, rng: random.Random
) -> None:
    found = _found(_shop_with(_Fixed(products=(_simple(10, **own),))), rng, "10")
    assert found.pools == (ShopPool(ShopItemId("10"), count),)


# --- variations ----------------------------------------------------------------------


def test_an_open_variation_becomes_each_choice_on_its_one_pool(
    rng: random.Random,
) -> None:
    answer = _shop_with(
        _Fixed(
            products=(_shirt(),),
            variations=(
                _variation(
                    18, "Red", "M", manage_stock=True, stock_quantity=2, menu_order=1
                ),
                _variation(19, "Red", "", menu_order=2),
                _variation(20, "Sea &amp; sand", "L & XL"),
                _variation(21, "Red", "XS"),  # a size it has no more
                _variation(22, "Red", "S", status="private"),
                _variation(23, "Red", "S", price=""),
                _variation(24, "Red", "S", virtual=True),
            ),
        )
    )
    found = _found(answer, rng)
    assert found.option_names == ("Colour", "Shirt Size")
    read: list[tuple[str, ...]] = []
    for variant in found.variants:
        named = (variant.platform_variant_id, variant.platform_item_id)
        read.append((*named, *variant.details.option_values))
    assert read == [
        ("20", "17", "Sea & sand", "L & XL"),
        ("18", "18", "Red", "M"),
        ("19&Shirt%20Size=S", "17", "Red", "S"),
        ("19&Shirt%20Size=M", "17", "Red", "M"),  # as 18: both are kept
        ("19&Shirt%20Size=L%20%26%20XL", "17", "Red", "L & XL"),
    ]
    assert found.pools == (ShopPool(ShopItemId("18"), 2), ShopPool(ShopItemId("17"), 7))
    page = _read_page(answer, rng)
    assert isinstance(page, CatalogPage) and page.products[0].product == found


def test_a_shared_stock_that_the_product_no_longer_counts_is_read_again(
    rng: random.Random,
) -> None:
    """It changed between the two calls."""
    shirt = _shirt(manage_stock=False, stock_quantity=None)
    answer = _shop_with(
        _Fixed(products=(shirt,), variations=(_variation(19, "Red", "S"),))
    )
    assert isinstance(_read(answer, rng), UndecodableBody)


def test_every_variation_of_a_long_list_is_read(rng: random.Random) -> None:
    sizes = [str(number) for number in range(150)]
    shirt = _shirt(attributes=[_attribute("Shirt Size", *sizes)])
    listed = [_variation(100 + number, "", size) for number, size in enumerate(sizes)]
    found = _found(_shop_with(_Fixed(products=(shirt,), variations=listed)), rng)
    assert [each.details.option_values for each in found.variants] == [
        (size,) for size in sizes
    ]


def test_more_choices_than_we_hold_are_refused_before_they_are_made(
    rng: random.Random,
) -> None:
    options = [str(number) for number in range(100)]
    axes = [_attribute(name, *options) for name in ("A", "B", "C", "D", "E", "F")]
    answer = _shop_with(
        _Fixed(
            products=(_shirt(attributes=axes),), variations=(_variation(19, "", ""),)
        )
    )
    assert isinstance(_read(answer, rng), UndecodableBody)


OPTIONS = ("S", "M", "L & XL", "a/b=c&d", "vừa")


@strategies.composite
def _axes(draw: strategies.DrawFn) -> Sequence[Sequence[str]]:
    one = strategies.lists(strategies.sampled_from(OPTIONS), unique=True, max_size=4)
    return draw(strategies.lists(one, min_size=1, max_size=3))


@given(
    axes=_axes(),
    data=strategies.data(),
    rng=strategies.randoms(use_true_random=True),
)
def test_a_variation_stands_for_just_the_choices_it_leaves_open(
    axes: Sequence[Sequence[str]], data: strategies.DataObject, rng: random.Random
) -> None:
    """Whatever it says, each choice of the product that agrees with it, once."""
    attributes = [
        _attribute(f"Axis {number}", *options) for number, options in enumerate(axes)
    ]
    says = data.draw(
        strategies.tuples(
            *(strategies.sampled_from((None, *OPTIONS)) for _ in axes),
        )
    )
    chosen: list[dict[str, object]] = []
    for number, option in enumerate(says):
        if option is not None:
            chosen.append({"id": 0, "name": f"Axis {number}", "option": option})
    answer = _shop_with(
        _Fixed(
            products=(_shirt(attributes=attributes),),
            variations=(_variation(19, "", "", attributes=chosen),),
        )
    )
    found = _found(answer, rng)
    ids = {variant.platform_variant_id for variant in found.variants}
    assert len(ids) == len(found.variants)
    expected: list[tuple[str, ...]] = [()]
    for option, options in zip(says, axes, strict=True):
        longer: list[tuple[str, ...]] = []
        for start in expected:
            for each in options:
                if option in (None, each):
                    longer.append((*start, each))
        expected = longer
    assert [each.details.option_values for each in found.variants] == expected
    assert len(found.pools) == (1 if expected else 0)


# --- order copies & extension capabilities -------------------------------------------


COPY_REQUEST = CopyRequest(
    reference="copy-ref-1",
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
            platform_variant_id=ShopVariantId("19&Size=M"),
            name="Linen shirt",
            quantity=2,
            unit_price=Money(2500, Currency.SGD),
            takes_stock=True,
        ),
    ),
)


def _create_copy(
    handler: Callable[[httpx2.Request], httpx2.Response],
    write_key: str = "wk-secret",
) -> CreateCopyResult:
    async def run() -> CreateCopyResult:
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as http:
            return await registry.create_copy(
                http, Environment.TEST, APP, SHOP, write_key, COPY_REQUEST
            )

    return asyncio.run(run())


def _cancel_copy(
    handler: Callable[[httpx2.Request], httpx2.Response],
    *,
    put_back: bool = True,
    write_key: str = "wk-secret",
) -> CancelCopyResult:
    async def run() -> CancelCopyResult:
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as http:
            return await registry.cancel_copy(
                http,
                Environment.TEST,
                APP,
                SHOP,
                write_key,
                ShopOrderId("77"),
                put_back=put_back,
            )

    return asyncio.run(run())


def test_woocommerce_advertises_extension_and_stock_taking_copies() -> None:
    assert registry.has_extension(ShopPlatform.WOOCOMMERCE) is True
    assert registry.order_copies(ShopPlatform.WOOCOMMERCE, None) == OrderCopies(
        stock=CopyStock.TAKES_STOCK,
        guard=DuplicateGuard.VENDOR_CONSTRAINT,
    )


def test_create_copy_sends_write_key_and_parses_order() -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(200, json={"order": "77", "took_stock": True})

    result = _create_copy(handler)
    assert result == ShopOrder(ShopOrderId("77"), took_stock=True)
    assert len(seen) == 1
    req = seen[0]
    assert req.method == "POST"
    assert str(req.url) == f"https://{SHOP}/wp-json/bordertabby/v1/orders"
    assert req.headers[extension_copies.WRITE_KEY_HEADER] == "wk-secret"
    sent = json_utils.object_or_empty(json_utils.loads(req.content))
    assert sent["reference"] == "copy-ref-1"
    assert sent["order_number"] == "ord_019b8a1c7e5d7c3f8a2b4d6e8f0a1b2c"
    lines = json_utils.list_or_empty(sent["lines"])
    first_line = json_utils.object_or_empty(lines[0])
    assert first_line["variant"] == "19&Size=M"
    assert first_line["price_minor"] == 2500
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
    assert str(seen[0].url) == f"https://{SHOP}/wp-json/bordertabby/v1/orders/77/cancel"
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
