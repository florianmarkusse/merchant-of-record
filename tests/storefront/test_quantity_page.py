"""The merchant's page for how many its storefront sells, in its shop's admin
(docs/design-storefront.md §7, §9)."""

import asyncio
import re
from dataclasses import dataclass

import pytest
from postgresql_kit.rows import one_value

from mor.checkout.records import CheckoutSession
from mor.db.connect import connect
from mor.ids import CheckoutSessionId, MerchantId, MerchantSku, ShopDomain, VariantId
from tests.flow.storefront_actions import pay_for
from tests.flow.taking_checks import left_now
from tests.helpers import count_rows, empty_tables, wire
from tests.races import new_race, run_race, second_stops_at
from tests.shops.catalog import delete, goods, with_stock
from tests.shops.pages import address, enter, fetch, send
from tests.shops.support import Shops, install, session_token, work
from tests.storefront.support import (
    cart_with,
    check_out,
    live_shop,
    quote,
    run_shops,
    variant_of,
)


S, M = MerchantSku("LIN-S"), MerchantSku("LIN-M")
SHIRT = goods("p-1", S, M)  # five of each
PATH, REMOVE = "quantities", "quantities/remove"
SAID = "SELECT count(*) FROM storefront_quantity"
COUNT_AGAIN = "Not saved: since you opened the page a buyer ordered some"


@dataclass(frozen=True, kw_only=True)
class Row:
    """What the page shows of one variant."""

    source: str
    left: str
    bought: str
    being_paid: str
    seen: str
    can_take_back: bool


def _row(page: str, variant_id: VariantId) -> Row:
    for row in re.findall(r"<tr>.*?</tr>", page, re.DOTALL):
        if f'value="{variant_id}"' in row:
            cells = re.findall(r"<td[^>]*>(.*?)</td>", row, re.DOTALL)
            seen = re.search(r'name="seen" value="(\w+)"', row)
            assert seen is not None
            return Row(
                source=cells[1],
                left=cells[2],
                bought=cells[3],
                being_paid=cells[4],
                seen=seen[1],
                can_take_back="Take back" in row,
            )
    raise AssertionError(f"no {variant_id} in {page}")


def _seen_for_each(page: str) -> str:
    """The form on top, for every variant."""
    seen = re.search(r'name="seen" value="(\w+)"', page)
    assert seen is not None
    return seen[1]


async def _variant(shops: Shops, sku: MerchantSku) -> VariantId:
    async with await connect(shops.url) as conn:
        return await variant_of(conn, sku)


async def _left(shops: Shops, variant_id: VariantId) -> int | None:
    async with await connect(shops.url) as conn:
        return await left_now(conn, variant_id)


async def _checkout(
    shops: Shops, merchant_id: MerchantId, quantity: int
) -> CheckoutSessionId:
    started = await check_out(shops, await cart_with(shops, merchant_id, {S: quantity}))
    assert isinstance(started, CheckoutSession), started
    await quote(shops, started.id)
    return started.id


async def _pays(shops: Shops, session_id: CheckoutSessionId) -> None:
    async with await connect(shops.url) as conn:
        ended = await pay_for(conn, session_id, shops.clock[0], shops.rng)
    assert ended == "a checkout can be paid"


async def _psp_takes_the_money(shops: Shops) -> None:
    await work(shops)
    async with await connect(shops.url) as conn:
        payment_id = await one_value(
            conn,
            "SELECT id FROM fake_vendor.psp_fake_payment"
            " WHERE status = 'requires_action'",
            {},
            str,
        )
    answer = await shops.wired.control.post(
        f"http://mor/_fake/psp/acct/payments/{payment_id}/release",
        json={"outcome": "paid"},
    )
    assert answer.status_code == 200, answer.text
    await work(shops)


def test_a_merchant_sees_what_is_left_bought_and_being_paid_of_its_number(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, with_stock(SHIRT, 9))
        small = await _variant(shops, S)
        first = _row((await fetch(shops, PATH)).text, small)
        assert "stock: 9" in first.source
        assert (first.left, first.bought, first.being_paid) == ("9", "0", "0")
        assert not first.can_take_back
        form = {"variant": str(small), "quantity": "7", "seen": first.seen}
        saved = await enter(shops, PATH, form)
        assert "Saved: we sell so many more from now." in saved
        assert _row(saved, small).source == "its own number: 7"
        assert _row(saved, await _variant(shops, M)).left == "5"

        await _pays(shops, await _checkout(shops, merchant_id, 2))
        paying = _row((await fetch(shops, PATH)).text, small)
        assert (paying.left, paying.bought, paying.being_paid) == ("5", "0", "2")
        await _psp_takes_the_money(shops)
        bought = _row((await fetch(shops, PATH)).text, small)
        assert (bought.left, bought.bought, bought.being_paid) == ("5", "2", "0")

        # So many more from now: what was bought is of the number before.
        again = _row(await enter(shops, PATH, form | {"seen": bought.seen}), small)
        assert (again.left, again.bought) == ("7", "0")
        back = {"variant": str(small), "seen": again.seen}
        page = await enter(shops, REMOVE, back)
        assert "Your number is taken back." in page
        assert "stock: 9" in _row(page, small).source
        assert not _row(page, small).can_take_back

    run_shops(database_url, body)


def test_a_form_shown_before_a_buyer_paid_is_refused_and_asks_to_count_again(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, SHIRT)
        small = await _variant(shops, S)
        shown = (await fetch(shops, PATH)).text
        await _pays(shops, await _checkout(shops, merchant_id, 1))
        of_small = {"variant": str(small), "seen": _row(shown, small).seen}
        for path, form in (
            (PATH, of_small | {"quantity": "4"}),
            (PATH, {"quantity": "4", "seen": _seen_for_each(shown)}),
            (REMOVE, of_small),
        ):
            page = await enter(shops, path, form)
            assert COUNT_AGAIN in page
            assert _row(page, small).being_paid == "1"
        assert await count_rows(shops.url, SAID) == 0

    run_shops(database_url, body)


def test_one_number_holds_for_every_variant_without_its_own(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        await live_shop(shops, SHIRT)
        small, medium = await _variant(shops, S), await _variant(shops, M)
        shown = (await fetch(shops, PATH)).text
        assert "You set none" in shown
        own = {"variant": str(small), "seen": _row(shown, small).seen, "quantity": "0"}
        shown = await enter(shops, PATH, own)
        shown = await enter(
            shops, PATH, {"quantity": "3", "seen": _seen_for_each(shown)}
        )
        assert "We sell 3 of each variant" in shown
        assert _row(shown, small).left == "0"
        assert _row(shown, medium).source == "the number for every variant: 3"
        assert not _row(shown, medium).can_take_back
        assert (await _left(shops, small), await _left(shops, medium)) == (0, 3)
        needs = (await fetch(shops, "products")).text
        assert "a number you set for us" in needs
        shown = await enter(shops, REMOVE, {"seen": _seen_for_each(shown)})
        assert "You set none" in shown
        assert (await _left(shops, small), await _left(shops, medium)) == (0, 5)

    run_shops(database_url, body)


@pytest.mark.parametrize("quantity", ["", "-1", "1.5", "1000000", "007", "many"])
def test_a_number_we_cannot_read_changes_nothing(
    database_url: str, quantity: str
) -> None:
    """An empty one neither: only its own button takes a number back."""

    async def body(shops: Shops) -> None:
        await live_shop(shops, SHIRT)
        seen = _seen_for_each((await fetch(shops, PATH)).text)
        refused = await send(shops, PATH, {"quantity": quantity, "seen": seen})
        assert refused.status_code == 422
        assert 'role="alert">Not saved' in refused.text
        assert (await send(shops, PATH, {"quantity": "3"})).status_code == 422
        assert await count_rows(shops.url, SAID) == 0

    run_shops(database_url, body)


def test_a_number_for_a_variant_the_shop_does_not_have_is_refused(
    database_url: str,
) -> None:
    async def body(shops: Shops) -> None:
        await live_shop(shops, SHIRT)
        small = await _variant(shops, S)
        seen = _row((await fetch(shops, PATH)).text, small).seen
        form = {"variant": str(small), "quantity": "3", "seen": seen}
        # Another merchant's shop, which neither sees it nor sets its number.
        other = ShopDomain("silk.example")
        await install(shops, other)
        token = await session_token(shops, other)
        opened = await shops.wired.control.post(
            address(shops, "open"), headers={"authorization": f"Bearer {token}"}
        )
        assert opened.status_code == 200
        gone = "your shop does not have that variant any more"
        assert str(small) not in (await fetch(shops, PATH, other)).text
        assert gone in await enter(shops, PATH, form, other)
        await delete(shops, SHIRT.platform_product_id)
        await work(shops)
        page = await enter(shops, PATH, form)
        assert gone in page
        assert "Your shop has no variants yet." in page
        assert await count_rows(shops.url, SAID) == 0

    run_shops(database_url, body)


def test_a_page_read_as_a_buyer_pays_never_hides_the_payment_from_its_form(
    database_url: str,
) -> None:
    """It stops after each number of statements until the payment is done: either it
    shows the payment, or its form is refused."""

    async def at_once(shops: Shops, session_id: CheckoutSessionId, stop: int) -> str:
        token = await session_token(shops)
        race = new_race(second_stops_at(stop))
        racing = wire(
            shops.url,
            lambda: shops.clock[0],
            lambda: shops.rng,
            open_connection=race.open_connection,
        )
        pages: list[str] = []

        async def looks() -> None:
            answer = await racing.control.get(
                address(shops, PATH), headers={"authorization": f"Bearer {token}"}
            )
            assert answer.status_code == 200, answer.text
            pages.append(answer.text)

        async def pays() -> None:
            async with await connect(
                shops.url, open_connection=race.open_connection
            ) as conn:
                await pay_for(conn, session_id, shops.clock[0], shops.rng)

        await run_race(shops.url, race, [pays(), looks()])
        await racing.http.aclose()
        await racing.control.aclose()
        return pages[0]

    ended: set[str] = set()
    for stop in range(0, 60, 3):
        asyncio.run(empty_tables(database_url))

        async def body(shops: Shops, stop: int = stop) -> None:
            merchant_id = await live_shop(shops, SHIRT)
            session_id = await _checkout(shops, merchant_id, 1)
            small = await _variant(shops, S)
            row = _row(await at_once(shops, session_id, stop), small)
            form = {"variant": str(small), "quantity": "4", "seen": row.seen}
            saved = COUNT_AGAIN not in await enter(shops, PATH, form)
            shown = "shown" if row.being_paid == "1" else "not shown"
            ended.add(f"{shown}, {'saved' if saved else 'refused'}")

        run_shops(database_url, body)
    # One that shows it may be refused all the same.
    assert ended == {"shown, saved", "not shown, refused", "shown, refused"}, ended
