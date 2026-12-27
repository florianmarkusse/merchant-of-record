"""Who sets a merchant's name and its storefront's address, and when: the merchant in
our app in its shop, and staff as they approve it (docs/design-storefront.md §6, §8)."""

import asyncio
from dataclasses import dataclass

import httpx2
import postgresql_kit.connection
import pytest
from postgresql_kit.connection import transaction

import mor.web.main
from mor.catalog.store import products_of
from mor.config import Environment, Settings
from mor.db.connect import Connection, connect
from mor.ids import CountryCode, MerchantId, ShopDomain, StorefrontSlug
from mor.merchants.records import KybState, Merchant
from mor.merchants.store import create_merchant, read_merchant, set_kyb_state
from mor.public_ids import merchant_public_id, product_public_id
from mor.storefront.approving import (
    AddressTaken,
    ChangedSince,
    Names,
    Naming,
    Settled,
    settle_merchant,
)
from mor.storefront.records import Storefront, StorefrontState
from mor.storefront.store import shop_came
from tests.flow.catalog_actions import STAFF
from tests.flow.entering_actions import MERCHANT
from tests.helpers import KEYS, count_rows, empty_tables
from tests.races import new_race, run_race, second_stops_at, second_waits
from tests.shops.catalog import goods
from tests.shops.pages import enter, fetch, send
from tests.shops.support import Shops, session_token
from tests.storefront.support import (
    host_of,
    live_shop,
    load_a_market,
    open_shop,
    run_shops,
    storefront,
    visitor_at,
)


SHIRT = goods("p-1", "LIN-S")
SAME_SITE = {"origin": "http://mor"}


@dataclass(frozen=True)
class _Now:
    seller: Merchant
    where: Storefront


async def _now(shops: Shops, merchant_id: MerchantId) -> _Now:
    async with await connect(shops.url) as conn:
        seller = await read_merchant(conn, merchant_id)
        assert seller is not None
        return _Now(seller, await storefront(conn, merchant_id))


async def _set_kyb(shops: Shops, merchant_id: MerchantId, state: KybState) -> None:
    async with await connect(shops.url) as conn, transaction(conn):
        await set_kyb_state(conn, merchant_id, state, STAFF, shops.clock[0], shops.rng)


async def _staff_form(shops: Shops, merchant_id: MerchantId) -> dict[str, str]:
    """As the page is opened now, to be saved unchanged."""
    now = await _now(shops, merchant_id)
    seller, where = now.seller, now.where
    return {
        "legal_name": seller.legal_name,
        "display_name": seller.display_name,
        "slug": where.slug,
        "seen_legal_name": seller.legal_name,
        "seen_display_name": seller.display_name,
        "seen_slug": where.slug,
        "decide": "save",
    }


async def _post_staff(
    shops: Shops, merchant_id: MerchantId, form: dict[str, str]
) -> httpx2.Response:
    url = f"http://mor/staff/merchants/{merchant_public_id(merchant_id)}"
    return await shops.wired.control.post(url, data=form, headers=SAME_SITE)


# --- the merchant --------------------------------------------------------------------


def test_a_merchant_names_its_storefront_until_we_approve_it_once(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await open_shop(shops)
        said = await enter(shops, "storefront/name", {"name": " Linen House "})
        assert "Saved." in said
        assert (await _now(shops, merchant_id)).seller.display_name == "Linen House"
        await _set_kyb(shops, merchant_id, KybState.APPROVED)
        for state in (KybState.APPROVED, KybState.SUSPENDED, KybState.PENDING):
            await _set_kyb(shops, merchant_id, state)
            page = await fetch(shops, "storefront")
            assert "storefront/name" not in page.text, "no form for it"
            said = await enter(shops, "storefront/name", {"name": "A Famous Brand"})
            assert "only we can change it" in said, state
            assert (await _now(shops, merchant_id)).seller.display_name == "Linen House"

    run_shops(database_url, body)


@pytest.mark.parametrize(
    ("path", "form"),
    [
        ("name", {"name": "  "}),
        ("name", {"name": ""}),
        ("name", {"name": "Linen\nHouse"}),
        ("name", {"name": "x" * 201}),
        ("email", {"email": "no address"}),
        ("email", {"email": "a@b\x00"}),
        ("state", {"move": "closed"}),
        ("marketplace", {"listed": "maybe"}),
    ],
)
def test_a_setting_we_cannot_read_is_refused(
    database_url: str, path: str, form: dict[str, str]
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await open_shop(shops)
        before = await _now(shops, merchant_id)
        assert (await send(shops, f"storefront/{path}", form)).status_code == 422
        assert await _now(shops, merchant_id) == before

    run_shops(database_url, body)


def test_a_merchant_sets_and_clears_its_email_and_the_marketplace(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await open_shop(shops)
        email = "help@linen.example"
        assert email in await enter(shops, "storefront/email", {"email": email})
        await enter(shops, "storefront/marketplace", {"listed": "yes"})
        now = await _now(shops, merchant_id)
        seller, where = now.seller, now.where
        assert (seller.support_email, where.marketplace_listed) == (email, True)
        await enter(shops, "storefront/email", {"email": ""})
        await enter(shops, "storefront/marketplace", {})
        now = await _now(shops, merchant_id)
        seller, where = now.seller, now.where
        assert (seller.support_email, where.marketplace_listed) == (None, False)

    run_shops(database_url, body)


def test_a_merchant_takes_its_storefront_live_once_approved_and_pauses_it(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await open_shop(shops)
        page = await fetch(shops, "storefront")
        assert "once we have approved your business" in page.text
        assert "Go live" not in page.text
        said = await enter(shops, "storefront/state", {"move": "go_live"})
        assert "Your storefront is not live" in said
        assert (await _now(shops, merchant_id)).where.state == StorefrontState.PREVIEW
        said = await enter(shops, "storefront/state", {"move": "pause"})
        assert "Not paused" in said
        await _set_kyb(shops, merchant_id, KybState.APPROVED)
        assert "Go live" in (await fetch(shops, "storefront")).text
        said = await enter(shops, "storefront/state", {"move": "go_live"})
        assert "Your storefront is live" in said
        assert (await _now(shops, merchant_id)).where.state == StorefrontState.LIVE
        said = await enter(shops, "storefront/state", {"move": "pause"})
        assert "Your storefront is paused" in said
        assert (await _now(shops, merchant_id)).where.state == StorefrontState.PAUSED

    run_shops(database_url, body)


def test_in_prod_the_page_says_that_no_storefront_goes_live_yet(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await open_shop(shops)
        await _set_kyb(shops, merchant_id, KybState.APPROVED)
        prod = mor.web.main.make_app(
            Settings(
                environment=Environment.PROD,
                database_url=shops.url,
                self_url="http://mor",
                fake_psp_origin="http://psp.mor",
                storefront_origin="http://{slug}.shops.mor",
                secret_keys=KEYS,
            ),
            None,
            lambda: shops.clock[0],
            lambda: shops.rng,
            postgresql_kit.connection.connect,
            shops.wired.http,
        )
        token = await session_token(shops)
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=prod),
            base_url="http://mor",
            headers={"authorization": f"Bearer {token}"},
            follow_redirects=True,
        ) as admin:
            path = f"/shops/{shops.app.id}/storefront"
            page = await admin.get(path)
            assert "we do not take orders for storefronts yet" in page.text
            assert "Go live" not in page.text
            moved = await admin.post(f"{path}/state", data={"move": "go_live"})
            assert "Your storefront is not live" in moved.text
        assert (await _now(shops, merchant_id)).where.state == StorefrontState.PREVIEW

    run_shops(database_url, body)


def test_the_links_to_share_lead_to_the_storefront_and_what_it_sells(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        await open_shop(shops, SHIRT)
        await load_a_market(shops)
        before = (await fetch(shops, "share")).text
        assert "Your storefront is not live" in before
        assert "No product is ready to sell yet" in before

    async def live(shops: Shops) -> None:
        merchant_id = await live_shop(shops, SHIRT)
        shared = (await fetch(shops, "share")).text
        assert "Your storefront is not live" not in shared
        where = (await _now(shops, merchant_id)).where
        async with await connect(shops.url) as conn:
            (product,) = await products_of(conn, merchant_id)
        async with visitor_at(shops, where.slug) as visitor:
            for path in (f"/products/{product_public_id(product.id)}", "/?country=SG"):
                assert f'value="{host_of(where.slug)}{path}"' in shared, path
                led = await visitor.get(path, follow_redirects=True)
                assert led.status_code == 200, path

    run_shops(database_url, body)
    asyncio.run(empty_tables(database_url))
    run_shops(database_url, live)


# --- staff ---------------------------------------------------------------------------


def test_staff_approve_a_merchant_under_the_names_and_address_they_give(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await open_shop(shops)
        form = await _staff_form(shops, merchant_id) | {
            "legal_name": "Linen Company Ltd.",
            "display_name": "Linen House",
            "slug": "linen-house",
            "decide": "approve",
        }
        assert (await _post_staff(shops, merchant_id, form)).status_code == 303
        now = await _now(shops, merchant_id)
        seller, where = now.seller, now.where
        assert seller.legal_name == "Linen Company Ltd."
        assert seller.display_name == "Linen House"
        assert seller.kyb_state == KybState.APPROVED
        assert where.slug == "linen-house"
        # The same page sent again is of names that are no more.
        again = await _post_staff(shops, merchant_id, form)
        assert again.status_code == 422
        saved = await _post_staff(
            shops, merchant_id, await _staff_form(shops, merchant_id)
        )
        assert saved.status_code == 303
        changes = "SELECT count(*) FROM merchant_kyb_change"
        assert await count_rows(shops.url, changes) == 1

    run_shops(database_url, body)


def test_a_merchant_that_renamed_itself_since_is_not_approved_by_that_page(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await open_shop(shops)
        form = await _staff_form(shops, merchant_id) | {"decide": "approve"}
        await enter(shops, "storefront/name", {"name": "A Famous Brand"})
        refused = await _post_staff(shops, merchant_id, form)
        assert refused.status_code == 422
        assert "changed since you opened the page" in refused.text
        assert 'value="A Famous Brand"' in refused.text
        assert (await _now(shops, merchant_id)).seller.kyb_state == KybState.PENDING

    run_shops(database_url, body)


@pytest.mark.parametrize("typed", ["checkout", "linen house", "taken", "Example"])
def test_an_address_kept_or_taken_is_refused_and_nothing_is_saved(
    database_url: str, typed: str
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await open_shop(shops)
        async with await connect(shops.url) as conn, transaction(conn):
            other = await _new_merchant(conn, shops, "Taken")
            shop = ShopDomain("taken.example")
            now = shops.clock[0]
            await shop_came(conn, other, shop, MERCHANT, now, shops.rng)
        before = await _now(shops, merchant_id)
        form = await _staff_form(shops, merchant_id)
        changed = {"display_name": "Linen House", "slug": typed, "decide": "approve"}
        refused = await _post_staff(shops, merchant_id, form | changed)
        assert refused.status_code == 422
        assert f'value="{typed}"' in refused.text, "what was typed stays"
        assert await _now(shops, merchant_id) == before

    run_shops(database_url, body)


def test_staff_pages_refuse_another_site_and_an_unknown_merchant(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await open_shop(shops)
        form = await _staff_form(shops, merchant_id)
        url = f"http://mor/staff/merchants/{merchant_public_id(merchant_id)}"
        foreign = {"origin": "http://elsewhere.example"}
        crossed = await shops.wired.control.post(url, data=form, headers=foreign)
        assert crossed.status_code == 403
        nobody = MerchantId((await _now(shops, merchant_id)).where.id)
        assert (await _post_staff(shops, nobody, form)).status_code == 404

    run_shops(database_url, body)


# --- at once -------------------------------------------------------------------------


async def _new_merchant(conn: Connection, shops: Shops, name: str) -> MerchantId:
    now = shops.clock[0]
    made = await create_merchant(
        conn, name, name, CountryCode("VN"), 10, STAFF, now, shops.rng
    )
    return made.id


def test_an_approval_waits_for_a_merchant_that_is_renaming_itself(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await open_shop(shops)
        now = await _now(shops, merchant_id)
        seller, where = now.seller, now.where
        names = Names(seller.legal_name, seller.display_name, where.slug)
        ended: list[object] = []

        async def settle(conn: Connection, naming: Naming) -> object:
            now, rng = shops.clock[0], shops.rng
            approved = KybState.APPROVED
            return await settle_merchant(
                conn, merchant_id, approved, naming, STAFF, now, rng
            )

        async def first(conn: Connection) -> None:
            renamed = Names(names.legal_name, "Linen House", names.slug)
            assert await settle(conn, Naming(names, renamed)) == Settled()

        async def second(conn: Connection) -> None:
            ended.append(await settle(conn, Naming(names, names)))

        await second_waits(shops.url, first, second)
        assert ended == [ChangedSince()]

    run_shops(database_url, body)


def test_a_new_shop_looking_for_an_address_never_deadlocks_with_a_change_of_one(
    database_url: str,
) -> None:
    """One leaves `linen` for `linen-2` as another of its name takes the first free."""
    slugs: set[StorefrontSlug] = set()

    async def at_once(shops: Shops, stop: int) -> None:
        now, rng = shops.clock[0], shops.rng
        async with await connect(shops.url) as conn, transaction(conn):
            moving = await _new_merchant(conn, shops, "Linen")
            coming = await _new_merchant(conn, shops, "Linen")
            shop = ShopDomain("linen.example")
            await shop_came(conn, moving, shop, MERCHANT, now, rng)
        race = new_race(second_stops_at(stop))

        async def move() -> None:
            async with (
                await connect(shops.url, open_connection=race.open_connection) as conn,
                transaction(conn),
            ):
                there = Names("Linen", "Linen", StorefrontSlug("linen"))
                wanted = Names("Linen", "Linen", StorefrontSlug("linen-2"))
                naming = Naming(there, wanted)
                settled = await settle_merchant(
                    conn, moving, None, naming, STAFF, now, rng
                )
                # Taken where the new shop got there first.
                assert settled in (Settled(), AddressTaken()), settled

        async def come() -> None:
            async with (
                await connect(shops.url, open_connection=race.open_connection) as conn,
                transaction(conn),
            ):
                shop = ShopDomain("linen-too.example")
                await shop_came(conn, coming, shop, MERCHANT, now, rng)

        await run_race(shops.url, race, [come(), move()])
        slugs.add((await _now(shops, coming)).where.slug)
        assert (await _now(shops, moving)).where.slug != (
            await _now(shops, coming)
        ).where.slug

    for stop in range(16):
        asyncio.run(empty_tables(database_url))

        async def body(shops: Shops, stop: int = stop) -> None:
            await at_once(shops, stop)

        run_shops(database_url, body)
    assert len(slugs) > 1, slugs
