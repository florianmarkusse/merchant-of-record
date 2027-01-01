"""What a product and a cart cost abroad (docs/design-storefront.md §6): the cart as the
quote takes it, the prices on a product's staff page, and asking for what they lack,
against the storefront's own daily limit."""

import asyncio
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest
from postgresql_kit.connection import transaction

from mor.audit import Actor, ActorKind
from mor.carriers.accounts import create_carrier_account
from mor.carriers.records import CarrierProvider, Parcel, PriceExpiry
from mor.catalog.boxes import Box, boxes_in_force, set_boxes
from mor.catalog.entering import lock_entry_by_hand
from mor.catalog.needs import Need, SellerFacts
from mor.catalog.prices import (
    CartLine,
    LineLacks,
    LinesLack,
    NoBoxFits,
    cart_request,
    goods_price,
)
from mor.catalog.records import (
    CatalogDefaults,
    Product,
    StockPool,
    Variant,
    VariantDetails,
)
from mor.catalog.store import create_product
from mor.config import Environment
from mor.db.connect import Connection, connect
from mor.ids import (
    ActorId,
    CarrierCode,
    CountryCode,
    GoodsCategory,
    HsCode,
    MerchantId,
    MerchantSku,
    ProductId,
    StockPoolId,
    VariantId,
    new_uuid7,
)
from mor.markets.records import Category, MarketSet
from mor.markets.store import load_market
from mor.merchants.classifications import classify
from mor.merchants.records import (
    DAILY_STOREFRONT_ASKS,
    DAILY_STOREFRONT_ASKS_UNAPPROVED,
    KybState,
    VendorAskSource,
)
from mor.merchants.ship_from import set_ship_from
from mor.merchants.store import create_merchant, set_kyb_state
from mor.merchants.vendor_asks import take_vendor_asks
from mor.messaging.worker import drain_once
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.provider_accounts import ProviderAccountKind
from mor.public_ids import product_public_id
from mor.quote.build import QuoteLine, QuoteRequest
from mor.quote.refusals import Refusal
from tests.catalog.support import LINEN_DRESS, MAILER, dress_size, handmade
from tests.helpers import ENV, KEYS, VENDOR_TIMEOUT, Wired, count_rows, wire
from tests.payments.support import words
from tests.quote.fixtures import WAREHOUSE, live_market, quote_market
from tests.races import second_waits


NOW = datetime(2026, 11, 18, 9, 30, tzinfo=UTC)
ACTOR = Actor(ActorKind.STAFF, ActorId("test"))
SAME_SITE = {"origin": "http://mor"}
SG = CountryCode("SG")
VN = CountryCode("VN")
CODE = HsCode("620449")
APPAREL = GoodsCategory("apparel")
CARTON = Box(
    name="Carton",
    length_mm=400,
    width_mm=300,
    height_mm=200,
    weight_g=350,
    max_goods_g=5_000,
)
# Priced as in the example worked by hand in tests/quote/test_build_quote.py.
SMALL = replace(dress_size("S"), price=Money(50_000, Currency.SGD))
MEDIUM = replace(dress_size("M"), price=Money(20_000, Currency.SGD), weight_g=600)

# --- the cart, pure ------------------------------------------------------------------

SELLER = SellerFacts(
    # Neither approved nor with a maker: a price needs neither.
    kyb_state=KybState.PENDING,
    ship_from=VN,
    boxes=(CARTON, MAILER),
    defaults=CatalogDefaults(origin_country=None, maker_id=None, type_weights={}),
    codes={MerchantSku("DRESS-S"): CODE, MerchantSku("DRESS-M"): CODE},
    categories=(Category(APPAREL, "Apparel", (HsCode("62"),)),),
    shops={},
    left=frozenset(),
    supplies={},
    shared=frozenset(),
    alike=frozenset(),
)


def _line(details: VariantDetails, quantity: int, rng: random.Random) -> CartLine:
    pool = StockPool(StockPoolId(new_uuid7(NOW, rng)), 0)  # a price needs no stock
    variant = Variant(VariantId(new_uuid7(NOW, rng)), pool.id, details)
    product = Product(
        id=ProductId(new_uuid7(NOW, rng)),
        merchant_id=MerchantId(new_uuid7(NOW, rng)),
        connection_id=None,
        pools=(pool,),
        details=LINEN_DRESS,
        variants=(variant,),
    )
    return CartLine(product=product, variant=variant, chosen=None, quantity=quantity)


def test_a_cart_is_quoted_in_the_smallest_box_that_takes_its_weight(
    rng: random.Random,
) -> None:
    lines = (_line(SMALL, 2, rng), _line(MEDIUM, 1, rng))
    # 2 × 350 g (the product's weight) + 600 g (the variant's own) + a mailer of 50 g.
    assert cart_request(SELLER, lines, SG, NOW) == QuoteRequest(
        origin=VN,
        destination=SG,
        lines=(
            QuoteLine(
                category=APPAREL,
                hs_code=CODE,
                origin=VN,
                quantity=2,
                unit_price=Money(50_000, Currency.SGD),
            ),
            QuoteLine(
                category=APPAREL,
                hs_code=CODE,
                origin=VN,
                quantity=1,
                unit_price=Money(20_000, Currency.SGD),
            ),
        ),
        parcel=Parcel(weight_g=1_350, length_mm=200, width_mm=150, height_mm=100),
        on=NOW.date(),
        now=NOW,
    )
    heavier = cart_request(SELLER, (_line(SMALL, 6, rng),), SG, NOW)  # 2,100 g
    assert isinstance(heavier, QuoteRequest)
    assert heavier.parcel == Parcel(
        weight_g=2_450, length_mm=400, width_mm=300, height_mm=200
    )


def test_a_cart_heavier_than_every_box_takes_fits_none(rng: random.Random) -> None:
    assert cart_request(SELLER, (_line(SMALL, 15, rng),), SG, NOW) == NoBoxFits(5_250)


def test_each_line_without_a_price_says_what_it_lacks(rng: random.Random) -> None:
    priced = _line(SMALL, 1, rng)
    no_code = _line(replace(SMALL, merchant_sku=MerchantSku("NEW")), 1, rng)
    heavy = _line(replace(SMALL, weight_g=5_001), 1, rng)
    assert cart_request(SELLER, (priced, no_code, heavy), SG, NOW) == LinesLack(
        (
            LineLacks(no_code.variant.id, (Need.CLASSIFICATION,)),
            LineLacks(heavy.variant.id, (Need.BOX,)),
        )
    )


def test_a_goods_price_on_a_placeholder_is_refused_in_prod_only(
    rng: random.Random,
) -> None:
    request = cart_request(SELLER, (_line(SMALL, 1, rng),), SG, NOW)
    assert isinstance(request, QuoteRequest)
    market = quote_market()
    # SGD 500.00 with fees of 3% and 5%.
    assert goods_price(market, request, Environment.TEST) == Money(54_000, Currency.SGD)
    refused = goods_price(market, request, Environment.PROD)
    assert isinstance(refused, Refusal) and refused.ours


# --- the staff page ------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class Shop:
    url: str
    wired: Wired
    merchant_id: MerchantId
    product: Product
    rng: random.Random


async def _with_shop(
    url: str,
    rng: random.Random,
    market: MarketSet,
    body: Callable[[Shop], Awaitable[None]],
) -> None:
    async with await connect(url) as conn, transaction(conn):
        await load_market(conn, market, "test", ACTOR, NOW, rng)
        # Its own estimates may ask nothing: the storefront's limit is another.
        seller = await create_merchant(
            conn, "Test Shop Co.", "Test Shop", VN, 0, ACTOR, NOW, rng
        )
        await set_ship_from(conn, seller.id, WAREHOUSE, ACTOR, NOW, rng)
        entry = await lock_entry_by_hand(conn, seller.id)
        await set_boxes(conn, entry, (MAILER,), ACTOR, NOW, rng)
        await classify(conn, seller.id, MerchantSku("DRESS-S"), CODE, ACTOR, NOW, rng)
        product = await create_product(
            conn, seller.id, LINEN_DRESS, handmade(SMALL), ACTOR, NOW, rng
        )
    wired = wire(url, lambda: NOW, lambda: rng)
    async with wired.http, wired.control:
        await body(
            Shop(
                url=url,
                wired=wired,
                merchant_id=seller.id,
                product=product,
                rng=rng,
            )
        )


async def _carrier(shop: Shop) -> None:
    async with await connect(shop.url) as conn, transaction(conn):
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
            shop.rng,
        )


def _address(shop: Shop) -> str:
    return f"http://mor/staff/products/{product_public_id(shop.product.id)}"


async def _page(shop: Shop) -> str:
    answer = await shop.wired.control.get(_address(shop))
    assert answer.status_code == 200, answer.text
    return answer.text


async def _ask(
    shop: Shop,
    country: str = "SG",
    variant: str | None = None,
    origin: str = "http://mor",
) -> httpx2.Response:
    if variant is None:
        variant = str(shop.product.variants[0].id)
    return await shop.wired.control.post(
        f"{_address(shop)}/ask",
        data={"variant": variant, "country": country},
        headers={"origin": origin},
    )


def _note(answer: httpx2.Response) -> str:
    assert answer.status_code == 303, answer.text
    return parse_qs(urlsplit(answer.headers["location"]).query)["note"][0]


API_ASKS = (
    "SELECT coalesce(sum(asks), 0) FROM merchant_vendor_asks WHERE source = 'api'"
)
STOREFRONT_ASKS = (
    "SELECT coalesce(sum(asks), 0) FROM merchant_vendor_asks"
    " WHERE source = 'storefront'"
)


def test_the_page_shows_the_price_abroad_before_the_merchant_may_sell(
    database_url: str, rng: random.Random
) -> None:
    async def body(shop: Shop) -> None:
        shown = words(await _page(shop))
        # The goods and the total of the example worked by hand.
        assert "Singapore 540.00 SGD 649.28 SGD Express" in shown
        assert "Mailer 200 × 150 × 100 50 2000" in shown

    asyncio.run(_with_shop(database_url, rng, quote_market(), body))


def test_a_missing_price_is_asked_once_and_counted_for_the_storefront(
    database_url: str, rng: random.Random
) -> None:
    async def body(shop: Shop) -> None:
        await _carrier(shop)
        before = await _page(shop)
        assert "540.00 SGD" in before  # the goods need no carrier
        assert "Ask for Singapore" in before
        # Looking asks nobody.
        lookups = "SELECT count(*) FROM shipping_price_lookup"
        assert await count_rows(shop.url, lookups) == 0
        for _ in range(2):
            assert _note(await _ask(shop)).startswith("asked for SG")
        assert await count_rows(shop.url, lookups) == 1
        assert await count_rows(shop.url, STOREFRONT_ASKS) == 1
        assert await count_rows(shop.url, API_ASKS) == 0
        assert "prices are being fetched" in await _page(shop)
        async with await connect(shop.url) as worker:
            await drain_once(worker, shop.wired.http, ENV, KEYS, NOW, shop.rng)
        after = await _page(shop)
        assert "Ask for Singapore" not in after and "being fetched" not in after
        assert _note(await _ask(shop)) == "nothing to ask for SG"

    asyncio.run(_with_shop(database_url, rng, live_market(), body))


@pytest.mark.parametrize(
    ("state", "limit"),
    [
        (KybState.PENDING, DAILY_STOREFRONT_ASKS_UNAPPROVED),
        (KybState.SUSPENDED, DAILY_STOREFRONT_ASKS_UNAPPROVED),
        (KybState.APPROVED, DAILY_STOREFRONT_ASKS),
    ],
)
def test_over_the_storefronts_limit_nothing_is_asked(
    database_url: str, rng: random.Random, state: KybState, limit: int
) -> None:
    async def body(shop: Shop) -> None:
        await _carrier(shop)
        async with await connect(shop.url) as conn, transaction(conn):
            assert await take_vendor_asks(
                conn,
                shop.merchant_id,
                VendorAskSource.STOREFRONT,
                NOW.date(),
                limit - 1,
                limit,
            )
            await set_kyb_state(conn, shop.merchant_id, state, ACTOR, NOW, shop.rng)
        assert _note(await _ask(shop)).startswith("asked for SG")  # the day's last
        async with await connect(shop.url) as conn, transaction(conn):
            entry = await lock_entry_by_hand(conn, shop.merchant_id)
            await set_boxes(conn, entry, (CARTON,), ACTOR, NOW, shop.rng)
        assert "today's limit" in _note(await _ask(shop))
        lookups = "SELECT count(*) FROM shipping_price_lookup"
        assert await count_rows(shop.url, lookups) == 1
        assert await count_rows(shop.url, STOREFRONT_ASKS) == limit

    asyncio.run(_with_shop(database_url, rng, live_market(), body))


def test_an_ask_that_cannot_be_made_is_refused_and_not_counted(
    database_url: str, rng: random.Random
) -> None:
    async def body(shop: Shop) -> None:  # no carrier account
        assert (await _ask(shop, origin="http://evil.example")).status_code == 403
        assert (await _ask(shop, country="DE")).status_code == 400
        stranger = str(new_uuid7(NOW, shop.rng))
        assert (await _ask(shop, variant=stranger)).status_code == 400
        assert _note(await _ask(shop)) == (
            "not asked: pricing through carrier is not set up here"
        )
        async with await connect(shop.url) as conn, transaction(conn):
            entry = await lock_entry_by_hand(conn, shop.merchant_id)
            await set_boxes(conn, entry, (), ACTOR, NOW, shop.rng)
        assert "lacks what a price needs" in _note(await _ask(shop))
        page = await _page(shop)
        assert "a box that takes one" in page
        assert "No price yet" in page
        assert await count_rows(shop.url, STOREFRONT_ASKS) == 0

    asyncio.run(_with_shop(database_url, rng, live_market(), body))


def test_two_asks_at_once_share_one_days_limit(
    database_url: str, rng: random.Random
) -> None:
    async def body(shop: Shop) -> None:
        taken: list[bool] = []

        async def take(conn: Connection) -> None:
            taken.append(
                await take_vendor_asks(
                    conn,
                    shop.merchant_id,
                    VendorAskSource.STOREFRONT,
                    NOW.date(),
                    2,
                    3,
                )
            )

        await second_waits(shop.url, take, take)
        assert taken == [True, False]
        assert await count_rows(shop.url, STOREFRONT_ASKS) == 2

    asyncio.run(_with_shop(database_url, rng, quote_market(), body))


def test_the_newest_boxes_are_in_force_and_the_same_again_write_nothing(
    database_url: str, rng: random.Random
) -> None:
    async def body(shop: Shop) -> None:
        for _ in range(2):
            async with await connect(shop.url) as conn, transaction(conn):
                entry = await lock_entry_by_hand(conn, shop.merchant_id)
                await set_boxes(conn, entry, (CARTON, MAILER), ACTOR, NOW, shop.rng)
        async with await connect(shop.url) as conn:
            assert await boxes_in_force(conn, shop.merchant_id) == (CARTON, MAILER)
        sets = "SELECT count(*) FROM merchant_box_set"
        assert await count_rows(shop.url, sets) == 2

    asyncio.run(_with_shop(database_url, rng, quote_market(), body))
