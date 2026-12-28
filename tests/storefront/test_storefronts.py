"""A merchant's storefront as its shops come and go, and as it opens it
(docs/design-storefront.md §3, §6)."""

import pytest
from postgresql_kit.connection import transaction

from mor.catalog.entering import lock_entry_by_hand
from mor.config import Environment
from mor.db.connect import connect
from mor.ids import MerchantId, ShopDomain
from mor.merchants.records import KybState
from mor.merchants.store import set_kyb_state
from mor.storefront.records import StorefrontState
from mor.storefront.settings import (
    Moved,
    NotMoved,
    go_live,
    list_on_marketplace,
    pause,
)
from tests.flow.catalog_actions import STAFF
from tests.flow.entering_actions import MERCHANT
from tests.flow.storefront_checks import check_storefronts
from tests.shops.support import (
    Shops,
    install,
    link,
    open_app,
    open_with,
    sellers,
    session_token,
    uninstall,
    work,
)
from tests.storefront.support import open_shop, run_shops, storefront


OTHER_SHOP = ShopDomain("silk.example")


async def _state(shops: Shops, merchant_id: MerchantId) -> StorefrontState:
    async with await connect(shops.url) as conn:
        await check_storefronts(conn)
        return (await storefront(conn, merchant_id)).state


async def _approve(shops: Shops, merchant_id: MerchantId, state: KybState) -> None:
    async with await connect(shops.url) as conn, transaction(conn):
        await set_kyb_state(conn, merchant_id, state, STAFF, shops.clock[0], shops.rng)


async def _go_live(
    shops: Shops, merchant_id: MerchantId, environment: Environment
) -> Moved | NotMoved:
    async with await connect(shops.url) as conn, transaction(conn):
        entry = await lock_entry_by_hand(conn, merchant_id)
        return await go_live(conn, entry, environment, MERCHANT, shops.clock[0])


async def _pause(shops: Shops, merchant_id: MerchantId) -> Moved | NotMoved:
    async with await connect(shops.url) as conn, transaction(conn):
        entry = await lock_entry_by_hand(conn, merchant_id)
        return await pause(conn, entry, MERCHANT, shops.clock[0])


async def _open_other(shops: Shops) -> None:
    await install(shops, OTHER_SHOP)
    answer = await open_with(shops, await session_token(shops, OTHER_SHOP))
    assert answer.status_code == 200, answer.text
    await work(shops)


def test_a_shop_that_connects_gives_its_merchant_a_preview_under_its_name(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await open_shop(shops)
        async with await connect(shops.url) as conn:
            made = await storefront(conn, merchant_id)
        assert made.state == StorefrontState.PREVIEW
        assert made.slug == "linen-co"
        assert not made.marketplace_listed
        assert made.preview_token not in repr(made)

    run_shops(database_url, body)


def test_a_second_merchant_of_the_same_name_gets_a_number(database_url: str) -> None:
    async def body(shops: Shops) -> None:
        first = await open_shop(shops)
        await _open_other(shops)
        async with await connect(shops.url) as conn:
            merchants = await sellers(shops)
            slugs = {(await storefront(conn, each.id)).slug for each in merchants}
            assert (await storefront(conn, first)).slug == "linen-co"
        assert slugs == {"linen-co", "linen-co-2"}

    run_shops(database_url, body)


def test_a_storefront_closes_with_the_last_shop_and_is_a_preview_when_one_returns(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await open_shop(shops)
        await link(shops, merchant_id, OTHER_SHOP)
        await _open_other(shops)
        await _approve(shops, merchant_id, KybState.APPROVED)
        assert await _go_live(shops, merchant_id, Environment.DEV) == Moved()
        await uninstall(shops)
        await work(shops)
        assert await _state(shops, merchant_id) == StorefrontState.LIVE
        await uninstall(shops, shop=OTHER_SHOP)
        await work(shops)
        assert await _state(shops, merchant_id) == StorefrontState.CLOSED
        refused = await _go_live(shops, merchant_id, Environment.DEV)
        assert refused == NotMoved("closed")
        await install(shops)
        assert (await open_app(shops)).status_code == 200
        assert await _state(shops, merchant_id) == StorefrontState.PREVIEW

    run_shops(database_url, body)


def test_only_an_approved_merchant_goes_live_and_in_prod_none_yet(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await open_shop(shops)
        for state in (KybState.PENDING, KybState.SUSPENDED):
            await _approve(shops, merchant_id, state)
            refused = await _go_live(shops, merchant_id, Environment.DEV)
            assert refused == NotMoved("not_approved"), state
        await _approve(shops, merchant_id, KybState.APPROVED)
        in_prod = await _go_live(shops, merchant_id, Environment.PROD)
        assert in_prod == NotMoved("no_emails")
        assert await _state(shops, merchant_id) == StorefrontState.PREVIEW
        assert await _pause(shops, merchant_id) == NotMoved("not_live")
        for _ in range(2):  # the same step twice changes nothing more
            assert await _go_live(shops, merchant_id, Environment.DEV) == Moved()
            assert await _state(shops, merchant_id) == StorefrontState.LIVE
        for _ in range(2):
            assert await _pause(shops, merchant_id) == Moved()
            assert await _state(shops, merchant_id) == StorefrontState.PAUSED

    run_shops(database_url, body)


@pytest.mark.parametrize("listed", [True, False])
def test_a_merchant_says_whether_the_marketplace_may_show_its_goods(
    database_url: str, listed: bool
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await open_shop(shops)
        async with await connect(shops.url) as conn, transaction(conn):
            entry = await lock_entry_by_hand(conn, merchant_id)
            assert await list_on_marketplace(conn, entry, listed=listed) == Moved()
            assert (await storefront(conn, merchant_id)).marketplace_listed == listed

    run_shops(database_url, body)
