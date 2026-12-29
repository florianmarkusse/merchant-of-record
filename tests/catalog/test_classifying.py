"""A product's code on the staff page, applied to its SKUs, with what it was decided
from (docs/design-storefront.md §4), on a real database."""

import asyncio
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlsplit

import httpx2
from postgresql_kit.connection import transaction
from postgresql_kit.rows import fetch_all

from mor.audit import Actor, ActorKind
from mor.catalog.boxes import set_boxes
from mor.catalog.categories import choices_in_force
from mor.catalog.classifying import (
    ChangedSince,
    Classified,
    classify_product,
    product_codes_in_force,
    shown_as,
)
from mor.catalog.defaults import (
    MakerDetails,
    add_maker,
    catalog_defaults,
    remove_type_weight,
    set_shop_defaults,
    set_type_weight,
)
from mor.catalog.entering import lock_entry_by_hand
from mor.catalog.records import CatalogDefaults, Product, VariantDetails
from mor.catalog.store import create_product, lock_product, products_of
from mor.catalog.suggestions import suggest_merchant_code, suggestions_in_force
from mor.db.connect import Connection, connect
from mor.ids import ActorId, CountryCode, HsCode, MerchantId, MerchantSku
from mor.markets.store import load_market
from mor.merchants.classifications import classifications_in_force
from mor.merchants.records import KybState
from mor.merchants.ship_from import set_ship_from
from mor.merchants.store import create_merchant, set_kyb_state
from mor.public_ids import product_public_id
from tests.catalog.support import LINEN_DRESS, MAILER, dress_size, handmade, shown_on
from tests.helpers import Wired, wire
from tests.payments.support import words
from tests.quote.fixtures import WAREHOUSE, quote_market
from tests.races import second_waits


NOW = datetime(2026, 12, 26, 9, 30, tzinfo=UTC)
ACTOR = Actor(ActorKind.STAFF, ActorId("test"))
SAME_SITE = {"origin": "http://mor"}
CODE = HsCode("620449")
OTHER_CODE = HsCode("620444")
SMALL = dress_size("S")
MEDIUM = dress_size("M")
MAKER = MakerDetails(
    name="Example Garments Co.",
    line1="2 Example Street",
    line2=None,
    city="Hanoi",
    region=None,
    postcode=None,
    country=CountryCode("VN"),
)


@dataclass(frozen=True, kw_only=True)
class Catalog:
    url: str
    wired: Wired
    merchant_id: MerchantId
    rng: random.Random


async def _with_catalog(
    url: str, rng: random.Random, body: Callable[[Catalog], Awaitable[None]]
) -> None:
    async with await connect(url) as conn, transaction(conn):
        seller = await create_merchant(
            conn, "Test Shop Co.", "Test Shop", CountryCode("VN"), 100, ACTOR, NOW, rng
        )
        await set_kyb_state(conn, seller.id, KybState.APPROVED, ACTOR, NOW, rng)
        await set_ship_from(conn, seller.id, WAREHOUSE, ACTOR, NOW, rng)
        entry = await lock_entry_by_hand(conn, seller.id)
        await set_boxes(conn, entry, (MAILER,), ACTOR, NOW, rng)
        maker_id = await add_maker(conn, entry, MAKER, ACTOR, NOW, rng)
        await set_shop_defaults(conn, entry, None, maker_id, ACTOR, NOW)
        await load_market(conn, quote_market(), "test", ACTOR, NOW, rng)
    wired = wire(url, lambda: NOW, lambda: rng)
    async with wired.http, wired.control:
        await body(Catalog(url=url, wired=wired, merchant_id=seller.id, rng=rng))


async def _add(catalog: Catalog, *variants: VariantDetails) -> Product:
    async with await connect(catalog.url) as conn, transaction(conn):
        product = await create_product(
            conn,
            catalog.merchant_id,
            LINEN_DRESS,
            handmade(*variants),
            ACTOR,
            NOW,
            catalog.rng,
        )
        await suggest_merchant_code(conn, product, NOW, catalog.rng)
    return product


async def _page(catalog: Catalog, product: Product) -> str:
    answer = await catalog.wired.control.get(
        f"http://mor/staff/products/{product_public_id(product.id)}"
    )
    assert answer.status_code == 200, answer.text
    return answer.text


async def _send(
    catalog: Catalog,
    product: Product,
    hs_code: str,
    shown: str,
    origin: str = "http://mor",
) -> httpx2.Response:
    return await catalog.wired.control.post(
        f"http://mor/staff/products/{product_public_id(product.id)}/classify",
        data={"hs_code": hs_code, "shown": shown},
        headers={"origin": origin},
    )


def _note(answer: httpx2.Response) -> str:
    assert answer.status_code == 303, answer.text
    return parse_qs(urlsplit(answer.headers["location"]).query)["note"][0]


async def _codes(catalog: Catalog) -> dict[MerchantSku, HsCode]:
    codes: dict[MerchantSku, HsCode] = {}
    async with await connect(catalog.url) as conn:
        in_force = await classifications_in_force(conn, catalog.merchant_id)
    for sku, classification in in_force.items():
        codes[sku] = classification.hs_code
    return codes


@dataclass(frozen=True, kw_only=True)
class _Example:
    """A decision with a suggestion it was made beside, and a SKU it gave a code."""

    hs_code: HsCode
    title: str
    description: str
    product_type: str
    material: str
    merchant_hs_codes: list[HsCode]
    actor_id: ActorId
    suggested: HsCode
    merchant_sku: MerchantSku


def test_a_products_code_goes_to_each_of_its_skus_with_what_it_was_decided_from(
    database_url: str, rng: random.Random
) -> None:
    async def body(catalog: Catalog) -> None:
        product = await _add(catalog, SMALL, MEDIUM)
        page = await _page(catalog, product)
        assert 'value="620449"' in page  # the merchant's code, to confirm
        assert "our HS code" in words(page)
        corrected = await _send(catalog, product, "6204.44", shown_on(page))
        assert _note(corrected) == "now 620444, for 2 SKUs"
        assert await _codes(catalog) == {"DRESS-S": OTHER_CODE, "DRESS-M": OTHER_CODE}
        async with await connect(catalog.url) as conn:
            examples = await fetch_all(
                conn,
                """
                SELECT c.hs_code, c.title, c.description, c.product_type, c.material,
                       c.merchant_hs_codes, c.actor_id, s.hs_code AS suggested,
                       k.merchant_sku
                FROM product_classification c
                JOIN product_classification_suggestion l
                  ON l.product_classification_id = c.id
                JOIN classification_suggestion s ON s.id = l.suggestion_id
                JOIN sku_classification k ON k.product_classification_id = c.id
                ORDER BY k.merchant_sku, k.id, c.id, s.id
                """,
                {},
                _Example,
            )
        small = _Example(
            hs_code=OTHER_CODE,
            title="Linen dress",
            description="Woven, sleeveless.",
            product_type="Dresses",
            material="100% linen",
            merchant_hs_codes=[CODE],
            actor_id=ActorId("staff-products-page"),
            suggested=CODE,
            merchant_sku=MerchantSku("DRESS-M"),
        )
        assert examples == [small, replace(small, merchant_sku=SMALL.merchant_sku)]
        listed = await catalog.wired.control.get("http://mor/staff/products")
        assert "2 of 2 Nothing: ready to sell" in words(listed.text)

    asyncio.run(_with_catalog(database_url, rng, body))


def test_a_code_is_refused_when_what_the_person_saw_changed(
    database_url: str, rng: random.Random
) -> None:
    async def body(catalog: Catalog) -> None:
        product = await _add(catalog, SMALL)
        before = shown_on(await _page(catalog, product))
        async with await connect(catalog.url) as conn, transaction(conn):
            await conn.execute("UPDATE product SET material = '100% cotton'")
        refused = await _send(catalog, product, CODE, before)
        assert "changed since you opened the page" in _note(refused)
        assert await _codes(catalog) == {}

        again = shown_on(await _page(catalog, product))
        assert _note(await _send(catalog, product, CODE, again)).startswith("now")
        # The same form a second time: a code is in force that it did not show.
        twice = await _send(catalog, product, OTHER_CODE, again)
        assert "changed since you opened the page" in _note(twice)
        assert await _codes(catalog) == {"DRESS-S": CODE}

        async with await connect(catalog.url) as conn, transaction(conn):
            await conn.execute("UPDATE stock_pool SET quantity = 1")
        assert "The product changed since" not in await _page(catalog, product)
        async with await connect(catalog.url) as conn, transaction(conn):
            await conn.execute("UPDATE product_text SET title = 'Cotton dress'")
        assert "The product changed since" in await _page(catalog, product)

    asyncio.run(_with_catalog(database_url, rng, body))


def test_a_sku_of_two_products_gets_no_code(
    database_url: str, rng: random.Random
) -> None:
    async def body(catalog: Catalog) -> None:
        product = await _add(catalog, SMALL, MEDIUM)
        await _add(catalog, MEDIUM)
        page = await _page(catalog, product)
        assert "a SKU no other product has" in words(page)
        sent = await _send(catalog, product, CODE, shown_on(page))
        assert _note(sent) == (
            "now 620449, for 1 SKU; not for DRESS-M, which another product has too"
        )
        assert await _codes(catalog) == {"DRESS-S": CODE}

    asyncio.run(_with_catalog(database_url, rng, body))


def test_what_is_no_code_or_comes_from_another_site_is_refused(
    database_url: str, rng: random.Random
) -> None:
    async def body(catalog: Catalog) -> None:
        product = await _add(catalog, SMALL)
        shown = shown_on(await _page(catalog, product))
        assert "6 to 10 digits" in _note(await _send(catalog, product, "62", shown))
        assert (await _send(catalog, product, CODE, "x")).status_code == 400
        crossed = await _send(catalog, product, CODE, shown, "http://evil")
        assert crossed.status_code == 403
        unknown = product_public_id(product.id)[:-4] + "0000"
        for address in (unknown, "prd_x"):
            url = f"http://mor/staff/products/{address}"
            assert (await catalog.wired.control.get(url)).status_code == 404
            posted = await catalog.wired.control.post(
                f"{url}/classify",
                data={"hs_code": CODE, "shown": shown},
                headers=SAME_SITE,
            )
            assert posted.status_code == 404
        assert await _codes(catalog) == {}

    asyncio.run(_with_catalog(database_url, rng, body))


async def _suggested(conn: Connection, product: Product) -> list[HsCode | None]:
    in_force = await suggestions_in_force(conn, product.merchant_id)
    codes: list[HsCode | None] = []
    for suggestion in in_force.get(product.id, []):
        codes.append(suggestion.hs_code)
    return codes


def test_the_merchants_code_is_suggested_while_its_variants_agree_on_one(
    database_url: str, rng: random.Random
) -> None:
    async def body(catalog: Catalog) -> None:
        product = await _add(catalog, SMALL, replace(MEDIUM, merchant_hs_code=None))
        small, medium = product.variants
        differs = replace(
            medium, details=replace(medium.details, merchant_hs_code=OTHER_CODE)
        )
        heading = replace(
            small, details=replace(small.details, merchant_hs_code=HsCode("6204"))
        )
        async with await connect(catalog.url) as conn, transaction(conn):
            assert await _suggested(conn, product) == [CODE]
            disagreeing = replace(product, variants=(small, differs))
            await suggest_merchant_code(conn, disagreeing, NOW, rng)
            assert await _suggested(conn, product) == []
            too_short = replace(product, variants=(heading,))
            await suggest_merchant_code(conn, too_short, NOW, rng)
            assert await _suggested(conn, product) == []
            # Said twice, it is one row; said again after it was gone, a new one.
            await suggest_merchant_code(conn, product, NOW, rng)
            await suggest_merchant_code(conn, product, NOW, rng)
            assert await _suggested(conn, product) == [CODE]
            rows = await fetch_all(
                conn,
                "SELECT number, hs_code FROM classification_suggestion"
                " ORDER BY number, id",
                {},
                _Said,
            )
        assert rows == [_Said(1, CODE), _Said(2, None), _Said(3, CODE)]

    asyncio.run(_with_catalog(database_url, rng, body))


@dataclass(frozen=True)
class _Said:
    number: int
    hs_code: HsCode | None


def test_a_code_waits_for_whoever_changes_the_product_and_is_then_refused(
    database_url: str, rng: random.Random
) -> None:
    async def body(catalog: Catalog) -> None:
        product = await _add(catalog, SMALL)
        async with await connect(catalog.url) as conn:
            suggestions = await suggestions_in_force(conn, catalog.merchant_id)
        shown = shown_as(product, suggestions[product.id], None)
        outcomes: list[Classified | ChangedSince] = []

        async def change(conn: Connection) -> None:
            assert await lock_product(conn, product.id)
            await conn.execute("UPDATE product_text SET title = 'Cotton dress'")

        async def decide(conn: Connection) -> None:
            outcomes.append(
                await classify_product(
                    conn, catalog.merchant_id, product.id, CODE, shown, ACTOR, NOW, rng
                )
            )

        await second_waits(catalog.url, change, decide)
        assert outcomes == [ChangedSince()]
        async with await connect(catalog.url) as conn:
            assert await product_codes_in_force(conn, catalog.merchant_id) == {}

    asyncio.run(_with_catalog(database_url, rng, body))


def test_a_product_and_the_shops_defaults_read_back_as_stored(
    database_url: str, rng: random.Random
) -> None:
    async def body(catalog: Catalog) -> None:
        product = await _add(catalog, SMALL, MEDIUM)
        async with await connect(catalog.url) as conn, transaction(conn):
            assert await products_of(conn, catalog.merchant_id) == [product]
            entry = await lock_entry_by_hand(conn, catalog.merchant_id)
            await set_type_weight(conn, entry, "Shoes", 900, ACTOR, NOW)
            await remove_type_weight(conn, entry, "Shoes")
            for weight_g in (400, 420):
                await set_type_weight(conn, entry, "Dresses", weight_g, ACTOR, NOW)
            await set_shop_defaults(conn, entry, CountryCode("CN"), None, ACTOR, NOW)
            assert await catalog_defaults(conn, catalog.merchant_id) == (
                CatalogDefaults(
                    origin_country=CountryCode("CN"),
                    maker_id=None,
                    type_weights={"Dresses": 420},
                )
            )

    asyncio.run(_with_catalog(database_url, rng, body))


async def _choose(
    catalog: Catalog,
    product: Product,
    raw_category: str,
    seen: int,
    origin: str = "http://mor",
) -> httpx2.Response:
    return await catalog.wired.control.post(
        f"http://mor/staff/products/{product_public_id(product.id)}/category",
        data={"category": raw_category, "seen": str(seen)},
        headers={"origin": origin},
    )


def test_a_category_follows_from_the_code_until_a_person_chooses_one(
    database_url: str, rng: random.Random
) -> None:
    async def body(catalog: Catalog) -> None:
        product = await _add(catalog, SMALL)
        page = await _page(catalog, product)
        assert "nothing before the code is set" in words(page)
        assert "a category" not in words(page)
        # A code of no category we know: a person has to say.
        await _send(catalog, product, "8473.30", shown_on(page))
        page = await _page(catalog, product)
        assert "a category, as its HS code gives none" in words(page)
        assert _note(await _choose(catalog, product, "apparel", 0)) == (
            "the category is now apparel"
        )
        page = await _page(catalog, product)
        assert "Chosen: apparel" in words(page)
        assert "Nothing: ready to sell" in words(page)
        # The same form again, and back to the code, which now gives one.
        again = await _choose(catalog, product, "", 0)
        assert "changed since you opened the page" in _note(again)
        await _send(catalog, product, CODE, shown_on(page))
        assert "what the HS code gives" in _note(await _choose(catalog, product, "", 1))
        page = await _page(catalog, product)
        assert "Chosen:" not in words(page)
        assert "As the HS code gives: apparel" in words(page)
        assert "Nothing: ready to sell" in words(page)

    asyncio.run(_with_catalog(database_url, rng, body))


def test_a_category_that_is_none_of_ours_or_from_another_site_is_refused(
    database_url: str, rng: random.Random
) -> None:
    async def body(catalog: Catalog) -> None:
        product = await _add(catalog, SMALL)
        assert (await _choose(catalog, product, "boats", 0)).status_code == 400
        crossed = await _choose(catalog, product, "apparel", 0, "http://evil")
        assert crossed.status_code == 403
        async with await connect(catalog.url) as conn:
            assert await choices_in_force(conn, catalog.merchant_id) == {}

    asyncio.run(_with_catalog(database_url, rng, body))
