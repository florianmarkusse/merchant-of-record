"""A shop whose prices include tax (docs/design-storefront.md §4): what its merchant
answers, and the merchant's price from it; and what else a merchant enters from our app
in its shop (§9)."""

import asyncio
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import timedelta
from fractions import Fraction

import pytest
from postgresql_kit.connection import transaction
from postgresql_kit.rows import one_row

from mor.audit import Actor, ActorKind
from mor.catalog.boxes import boxes_in_force, set_boxes
from mor.catalog.defaults import (
    MakerDetails,
    NoSuchMaker,
    NoSuchProduct,
    OwnFacts,
    add_maker,
    set_own_facts,
    set_shop_defaults,
)
from mor.catalog.entering import (
    LockedEntry,
    ShopLeft,
    lock_entry,
    lock_entry_by_hand,
)
from mor.catalog.needs import customs_facts, merchant_price
from mor.catalog.seller_catalog import SellerCatalog, read_seller_catalog
from mor.catalog.shop_prices import (
    Answered,
    AsListed,
    SettingChanged,
    ShopPrices,
    TaxAnswer,
    TaxTakenOut,
    answer_prices,
    price_without_tax,
)
from mor.db.connect import Connection, connect
from mor.ids import (
    ActorId,
    CountryCode,
    MakerId,
    ProductId,
    ShopConnectionId,
    new_uuid7,
)
from mor.merchants.store import read_merchant
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.shops.comparing import next_night
from tests.catalog.support import MAILER
from tests.helpers import count_rows
from tests.races import second_waits
from tests.shops.catalog import goods, put
from tests.shops.support import (
    Shops,
    ask_redaction,
    compare_now,
    install,
    link,
    new_merchant,
    open_app,
    set_taxes,
    the_connection,
    uninstall,
    with_shops,
    work,
)


ACTOR = Actor(ActorKind.MERCHANT_SHOP, ActorId("linen.example/person-1"))
SHIRT = goods("p-1", "LIN-S")  # VND 890,000
TEN_PERCENT = TaxTakenOut(Fraction(1, 10))
MAKER = MakerDetails(
    name="Weaver Co.",
    line1="1 Loom Street",
    line2=None,
    city="Hue",
    region=None,
    postcode=None,
    country=CountryCode("VN"),
)
ANSWERS = "SELECT count(*) FROM shop_price_answer"


# --- the price, pure -----------------------------------------------------------------


def _read_as(answer: TaxAnswer | None) -> ShopPrices:
    return ShopPrices(include_tax=True, setting_number=1, answer=answer)


@pytest.mark.parametrize(
    ("listed", "rate", "price"),
    [
        (110_000, Fraction(1, 10), 100_000),
        (890_000, Fraction(1, 10), 809_091),  # 809,090.91
        (3, Fraction(1, 5), 3),  # 2.5, rounded half up
        (1, Fraction(8, 100), 1),
        (0, Fraction(7, 100), 0),
    ],
)
def test_the_tax_named_is_taken_out_and_rounded_half_up(
    listed: int, rate: Fraction, price: int
) -> None:
    prices = _read_as(TaxTakenOut(rate))
    assert price_without_tax(Money(listed, Currency.VND), prices) == Money(
        price, Currency.VND
    )


def test_a_price_as_listed_is_paid_in_full_and_without_an_answer_there_is_none() -> (
    None
):
    listed = Money(890_000, Currency.VND)
    assert price_without_tax(listed, _read_as(AsListed())) == listed
    assert price_without_tax(listed, _read_as(None)) is None


@pytest.mark.parametrize("rate", [Fraction(0), Fraction(1), Fraction(-1, 10)])
def test_what_is_no_rate_is_refused(rate: Fraction) -> None:
    with pytest.raises(ValueError, match="no tax rate"):
        TaxTakenOut(rate)


# --- the answer ----------------------------------------------------------------------


def _run(database_url: str, body: Callable[[Shops], Awaitable[None]]) -> None:
    async def connected(shops: Shops) -> None:
        await install(shops)
        await body(shops)

    asyncio.run(with_shops(database_url, "signed", connected))


async def _connect(shops: Shops) -> None:
    await put(shops, SHIRT)
    assert (await open_app(shops)).status_code == 200
    await work(shops)


async def _catalog(shops: Shops) -> SellerCatalog:
    merchant_id = (await the_connection(shops)).merchant_id
    async with await connect(shops.url) as conn:
        seller = await read_merchant(conn, merchant_id)
        assert seller is not None
        return await read_seller_catalog(conn, seller, ())


async def _prices(shops: Shops) -> ShopPrices:
    [prices] = (await _catalog(shops)).facts.shops.values()
    return prices


async def _price(shops: Shops) -> int | None:
    """The merchant's, of its only variant."""
    catalog = await _catalog(shops)
    [product] = catalog.products
    price = merchant_price(catalog.facts, product, product.variants[0].details)
    return None if price is None else price.amount_minor


async def _entry(conn: Connection, connection_id: ShopConnectionId) -> LockedEntry:
    entry = await lock_entry(conn, connection_id)
    assert isinstance(entry, LockedEntry)
    return entry


async def _answer(
    shops: Shops, setting_number: int, answer: TaxAnswer
) -> Answered | SettingChanged:
    connection_id = (await the_connection(shops)).id
    async with await connect(shops.url) as conn, transaction(conn):
        entry = await _entry(conn, connection_id)
        return await answer_prices(
            conn, entry, connection_id, setting_number, answer, ACTOR, shops.clock[0]
        )


async def _page(shops: Shops) -> str:
    return (await shops.wired.control.get("http://mor/staff/products")).text


def test_a_shop_with_tax_in_its_prices_has_none_of_ours_until_its_merchant_answers(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        await set_taxes(shops, included=True)
        await _connect(shops)
        assert await _price(shops) is None
        assert "how to read its price" in await _page(shops)
        shown = (await _prices(shops)).setting_number
        assert await _answer(shops, shown, TEN_PERCENT) == Answered()
        assert await _price(shops) == 809_091
        assert "with tax, 10% taken out" in await _page(shops)
        assert await _answer(shops, shown, AsListed()) == Answered()
        assert await _price(shops) == 890_000
        assert "taken as listed" in await _page(shops)
        assert await count_rows(shops.url, ANSWERS) == 2

    _run(database_url, body)


def test_a_shop_without_tax_in_its_prices_has_nothing_to_answer(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        await _connect(shops)
        assert await _price(shops) == 890_000
        shown = (await _prices(shops)).setting_number
        assert await _answer(shops, shown, TEN_PERCENT) == SettingChanged()
        assert await count_rows(shops.url, ANSWERS) == 0

    _run(database_url, body)


def test_a_changed_setting_is_found_at_night_and_an_answer_holds_for_one_setting(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        await _connect(shops)
        await set_taxes(shops, included=True)
        shops.clock[0] = next_night(shops.clock[0])
        await work(shops)
        assert await _price(shops) is None
        shown = (await _prices(shops)).setting_number
        await _answer(shops, shown, TEN_PERCENT)
        shops.clock[0] += timedelta(minutes=5)
        await compare_now(shops)  # it says the same again
        assert await _price(shops) == 809_091
        await set_taxes(shops, included=False)
        await compare_now(shops)
        assert await _price(shops) == 890_000
        await set_taxes(shops, included=True)
        await compare_now(shops)
        assert await _price(shops) is None, "asked anew"
        assert await _answer(shops, shown, TEN_PERCENT) == SettingChanged()

    _run(database_url, body)


def test_the_setting_of_a_shop_staff_linked_is_read_with_its_products(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        await set_taxes(shops, included=True)
        await link(shops, await new_merchant(shops))
        await put(shops, SHIRT)
        assert (await open_app(shops)).status_code == 200
        assert (await _prices(shops)).include_tax is None
        assert "not read yet" in await _page(shops)
        await work(shops)
        assert (await _prices(shops)).include_tax is True

    _run(database_url, body)


def test_the_answer_goes_with_the_shop_and_is_asked_anew_if_it_returns(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        await set_taxes(shops, included=True)
        await _connect(shops)
        await _answer(shops, (await _prices(shops)).setting_number, TEN_PERCENT)
        await uninstall(shops)
        await ask_redaction(shops)
        await work(shops)
        assert await count_rows(shops.url, ANSWERS) == 0
        assert (await _prices(shops)).include_tax is None
        await install(shops)
        assert (await open_app(shops)).status_code == 200
        await work(shops)
        assert await _price(shops) is None

    _run(database_url, body)


# --- what else a merchant enters -----------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class _Own:
    own_actor_id: ActorId | None
    changed: bool


def test_a_products_own_values_go_before_the_shops_and_outlive_a_read(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        bare = replace(SHIRT, sizes=(replace(SHIRT.sizes[0], stock=1),))
        await _connect(shops)
        connection = await the_connection(shops)
        now = shops.clock[0]
        [product] = (await _catalog(shops)).products
        async with await connect(shops.url) as conn, transaction(conn):
            entry = await _entry(conn, connection.id)
            maker_id = await add_maker(conn, entry, MAKER, ACTOR, now, shops.rng)
            own = OwnFacts(CountryCode("TH"), 300, maker_id)
            assert await set_own_facts(conn, entry, product.id, own, ACTOR, now) is None
        await put(shops, bare)
        await work(shops)
        [read] = (await _catalog(shops)).products
        details = read.details
        assert OwnFacts(details.origin_country, details.weight_g, details.maker_id) == (
            own
        )
        async with await connect(shops.url) as conn, transaction(conn):
            stored = await one_row(
                conn,
                "SELECT own_actor_id, own_changed_at IS NOT NULL AS changed"
                " FROM product ORDER BY id",
                {},
                _Own,
            )
            assert stored == _Own(own_actor_id=ACTOR.id, changed=True)
            entry = await _entry(conn, connection.id)
            empty = OwnFacts(None, None, None)
            assert (
                await set_own_facts(conn, entry, product.id, empty, ACTOR, now) is None
            )
        catalog = await _catalog(shops)
        [read] = catalog.products
        facts = customs_facts(
            catalog.facts.defaults, read.details, read.variants[0].details
        )
        assert facts.maker_id is None

    _run(database_url, body)


def test_a_maker_or_product_of_another_merchant_is_refused(
    database_url: str, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        await _connect(shops)
        connection_id = (await the_connection(shops)).id
        [product] = (await _catalog(shops)).products
        stranger = await new_merchant(shops)
        now = shops.clock[0]
        async with await connect(shops.url) as conn, transaction(conn):
            others = await lock_entry_by_hand(conn, stranger)
            maker_id = await add_maker(conn, others, MAKER, ACTOR, now, rng)
            nothing = OwnFacts(None, None, None)
            assert await set_own_facts(
                conn, others, product.id, nothing, ACTOR, now
            ) == (NoSuchProduct())
        gone = MakerId(new_uuid7(now, rng))
        async with await connect(shops.url) as conn, transaction(conn):
            entry = await _entry(conn, connection_id)
            for each in (maker_id, gone):
                assert await set_shop_defaults(conn, entry, None, each, ACTOR, now) == (
                    NoSuchMaker()
                )
                own = OwnFacts(None, None, each)
                assert await set_own_facts(
                    conn, entry, product.id, own, ACTOR, now
                ) == (NoSuchMaker())
            unknown = ProductId(new_uuid7(now, rng))
            assert await set_own_facts(conn, entry, unknown, nothing, ACTOR, now) == (
                NoSuchProduct()
            )

    _run(database_url, body)


def test_nothing_is_entered_from_a_shop_that_removed_our_app(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        await _connect(shops)
        connection_id = (await the_connection(shops)).id
        await uninstall(shops)
        await work(shops)
        async with await connect(shops.url) as conn, transaction(conn):
            assert await lock_entry(conn, connection_id) == ShopLeft()

    _run(database_url, body)


def test_two_people_who_set_the_boxes_at_once_are_numbered(database_url: str) -> None:
    async def body(shops: Shops) -> None:
        await _connect(shops)
        connection = await the_connection(shops)

        async def set_one(conn: Connection) -> None:
            entry = await _entry(conn, connection.id)
            box = replace(MAILER, name=f"Box {shops.rng.random()}")
            now = shops.clock[0]
            await set_boxes(conn, entry, (box,), ACTOR, now, shops.rng)

        await second_waits(shops.url, set_one, set_one)
        async with await connect(shops.url) as conn:
            assert len(await boxes_in_force(conn, connection.merchant_id)) == 1
        sets = "SELECT count(*) FROM merchant_box_set"
        assert await count_rows(shops.url, sets) == 2

    _run(database_url, body)
