"""Orders that wait for their merchant (docs/design-storefront.md §7)."""

import random
from dataclasses import dataclass, replace
from datetime import timedelta

import pytest
from postgresql_kit.connection import transaction
from postgresql_kit.rows import fetch_all, one_row, one_value

from mor.audit import Actor, ActorKind
from mor.catalog.entering import lock_entry_by_hand
from mor.db.connect import Connection, connect
from mor.ids import (
    ActorId,
    MerchantSku,
    OrderId,
    PspPaymentId,
)
from mor.orders.confirmations import TIME_TO_CONFIRM
from mor.orders.confirming import (
    Decided,
    DecidedBefore,
    cancel_order,
    confirm,
    say_out_of_stock,
    time_out,
)
from mor.orders.records import ConfirmationState
from mor.orders.store import lock_order
from mor.public_ids import merchant_public_id, order_public_id
from mor.refunds.records import RefundBearer, RefundReason
from mor.refunds.requests import NotRefundable, RefundUnits, request_refund
from mor.shipments.records import Cancellation, CancellationState
from tests.flow.entering_actions import MERCHANT
from tests.flow.storefront_actions import set_number
from tests.flow.taking_checks import check_takings
from tests.races import second_waits
from tests.shops.catalog import goods, put, set_stock, sharing, with_stock
from tests.shops.pages import enter, fetch, send
from tests.shops.support import Shops, run_shops, the_connection, work, work_after
from tests.storefront.support import (
    buy,
    left,
    live_shop,
    variant_of,
)


S, M = MerchantSku("LIN-S"), MerchantSku("LIN-M")
SHIRT = goods("p-1", S, M)
SHIRT_S = SHIRT.sizes[0].platform_variant_id
BUYER = Actor(ActorKind.BUYER, ActorId("order-page"))


@dataclass(frozen=True, kw_only=True)
class Stands:
    state: ConfirmationState | None
    shipments: int
    refunds: int


@dataclass(frozen=True)
class _Paid:
    provider_payment_id: PspPaymentId
    amount_minor: int


async def _stands(shops: Shops, order_id: OrderId) -> Stands:
    async with await connect(shops.url) as conn:
        await check_takings(conn)
        return await one_row(
            conn,
            """
            SELECT (SELECT c.state FROM order_confirmation c WHERE c.order_id = o.id)
                     AS state,
                   (SELECT count(*) FROM shipment s WHERE s.order_id = o.id)
                     AS shipments,
                   (SELECT count(*) FROM refund r WHERE r.order_id = o.id) AS refunds
            FROM order_ o WHERE o.id = %(order)s
            """,
            {"order": order_id},
            Stands,
        )


async def _number(shops: Shops, sku: MerchantSku, quantity: int) -> None:
    shop = await the_connection(shops)
    async with await connect(shops.url) as conn:
        variant_id = await variant_of(conn, sku)
        now = shops.clock[0]
        await set_number(conn, shop.id, variant_id, quantity, now, shops.rng)


async def _answer(shops: Shops, order_id: OrderId, answer: str) -> str:
    path = f"orders/{order_public_id(order_id)}/answer"
    return await enter(shops, path, {"answer": answer})


WAITS = Stands(state=ConfirmationState.AWAITING_MERCHANT, shipments=0, refunds=0)


def test_an_order_from_stock_gets_its_label_once_its_merchant_confirms(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, with_stock(SHIRT, 3))
        order_id = await buy(shops, merchant_id)
        assert await _stands(shops, order_id) == WAITS
        assert await left(shops, S) == 2
        page = (await fetch(shops, "orders")).text
        assert "Confirm stock &amp; get label" in page
        label = f"orders/{order_public_id(order_id)}/label"
        assert (await fetch(shops, label)).status_code == 404
        assert "Confirmed: its label" in await _answer(shops, order_id, "confirm")
        await work(shops)
        stands = await _stands(shops, order_id)
        assert stands == Stands(
            state=ConfirmationState.CONFIRMED, shipments=1, refunds=0
        )
        # From now the merchant's own shop takes it off.
        assert await left(shops, S) == 3
        # Said twice, and the clock after it, change nothing.
        assert "confirmed before" in await _answer(shops, order_id, "out_of_stock")
        await work_after(shops, TIME_TO_CONFIRM)
        assert await _stands(shops, order_id) == stands

    run_shops(database_url, body, rng)


def test_an_order_waits_if_any_line_has_no_number_and_not_if_each_has(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, SHIRT)
        await _number(shops, S, 3)
        numbered = await buy(shops, merchant_id)
        assert await _stands(shops, numbered) == Stands(
            state=None, shipments=1, refunds=0
        )
        mixed = await buy(shops, merchant_id, {S: 1, M: 1})
        assert await _stands(shops, mixed) == WAITS

    run_shops(database_url, body, rng)


@dataclass(frozen=True, kw_only=True)
class _Refund:
    reason: RefundReason
    bearer: RefundBearer
    whole: bool


async def _refund_of(shops: Shops, order_id: OrderId) -> _Refund:
    async with await connect(shops.url) as conn:
        return await one_row(
            conn,
            """
            SELECT r.reason, r.bearer, r.amount_minor = a.amount_minor AS whole
            FROM refund r JOIN payment_attempt a ON a.id = r.attempt_id
            WHERE r.order_id = %(order)s
            """,
            {"order": order_id},
            _Refund,
        )


@dataclass(frozen=True)
class _KindSum:
    account_kind: str
    summed: int


async def _held_for_a_carrier(conn: Connection, order_id: OrderId) -> int:
    """And of the taxes: nothing may be left of an order that is not sent."""
    sums = await fetch_all(
        conn,
        """
        SELECT l.account_kind::text AS account_kind, sum(l.amount_minor)::int AS summed
        FROM journal_line l JOIN journal_entry e ON e.id = l.entry_id
        WHERE e.order_id = %(order)s
          AND l.account_kind IN ('shipping_payable', 'duties_payable', 'tax_payable',
                                 'refund_borne', 'fx_fee_collected')
        GROUP BY l.account_kind ORDER BY l.account_kind
        """,
        {"order": order_id},
        _KindSum,
    )
    assert sums, "the capture booked shipping"
    return sum(abs(each.summed) for each in sums)


def test_out_of_stock_refunds_whole_at_the_merchants_cost_and_holds_the_goods_back(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, with_stock(SHIRT, 3))
        order_id = await buy(shops, merchant_id)
        said = await _answer(shops, order_id, "out_of_stock")
        assert "We are refunding the buyer" in said
        assert "Correct the stock in your shop" in said
        await work(shops)
        assert await _stands(shops, order_id) == Stands(
            state=ConfirmationState.OUT_OF_STOCK, shipments=0, refunds=1
        )
        assert await _refund_of(shops, order_id) == _Refund(
            reason=RefundReason.OUT_OF_STOCK,
            bearer=RefundBearer.MERCHANT,
            whole=True,
        )
        async with await connect(shops.url) as conn:
            assert await _held_for_a_carrier(conn, order_id) == 0
        # Its shop says 3 still: nobody else pays for what is not there.
        assert await left(shops, S) == 0
        staff = await shops.wired.control.get(
            f"http://mor/staff/merchants/{merchant_public_id(merchant_id)}"
        )
        assert "1 out of stock" in staff.text
        assert "Not sold until it corrects" in staff.text
        await set_stock(shops, SHIRT_S, 2)
        await work(shops)
        assert await left(shops, S) == 2
        assert "Correct the stock" not in (await fetch(shops, "orders")).text

    run_shops(database_url, body, rng)


def test_a_merchant_that_has_it_after_all_sells_it_again(
    database_url: str, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, with_stock(SHIRT, 3))
        order_id = await buy(shops, merchant_id)
        await _answer(shops, order_id, "out_of_stock")
        assert await left(shops, S) == 0
        async with await connect(shops.url) as conn:
            small = await variant_of(conn, S)
        said = await enter(shops, "orders/sell-again", {"variant": str(small)})
        assert "We sell it again." in said
        assert await left(shops, S) == 3

    run_shops(database_url, body, rng)


def test_an_order_nobody_answered_for_two_days_is_refunded(
    database_url: str, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, with_stock(SHIRT, 3))
        order_id = await buy(shops, merchant_id, {S: 2, M: 1})
        await work_after(shops, TIME_TO_CONFIRM - timedelta(minutes=1))
        assert await _stands(shops, order_id) == WAITS
        await work_after(shops, timedelta(minutes=1))
        assert await _stands(shops, order_id) == Stands(
            state=ConfirmationState.TIMED_OUT, shipments=0, refunds=1
        )
        assert await _refund_of(shops, order_id) == _Refund(
            reason=RefundReason.OUT_OF_STOCK, bearer=RefundBearer.MERCHANT, whole=True
        )
        assert await left(shops, S) == 3
        late = await _answer(shops, order_id, "confirm")
        assert "your 2 days were over" in late
        await work(shops)
        assert (await _stands(shops, order_id)).shipments == 0

    run_shops(database_url, body, rng)


async def _order_page(shops: Shops, order_id: OrderId) -> str:
    async with await connect(shops.url) as conn:
        return await one_value(
            conn,
            "SELECT buyer_token FROM order_ WHERE id = %(order)s",
            {"order": order_id},
            str,
        )


def test_a_buyer_cancels_on_its_page_while_the_order_waits(
    database_url: str, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, with_stock(SHIRT, 3))
        order_id = await buy(shops, merchant_id)
        page = f"http://mor/o/{await _order_page(shops, order_id)}"
        shown = (await shops.wired.control.get(page)).text
        assert "is checking that it has what you ordered" in shown
        assert "Cancel this order" in shown
        for _ in range(2):  # sent twice, it is the same one
            sent = await shops.wired.control.post(
                f"{page}/cancel", headers={"origin": "http://mor"}
            )
            assert sent.status_code == 303, sent.text
        await work(shops)
        assert await _stands(shops, order_id) == Stands(
            state=ConfirmationState.CANCELLED, shipments=0, refunds=1
        )
        assert await _refund_of(shops, order_id) == _Refund(
            reason=RefundReason.CANCELLED, bearer=RefundBearer.MERCHANT, whole=True
        )
        assert await left(shops, S) == 3
        assert "Your order is cancelled" in (await shops.wired.control.get(page)).text
        late = await _answer(shops, order_id, "confirm")
        assert "Do not send it: the order was cancelled" in late

    run_shops(database_url, body, rng)


def test_a_merchant_cancels_a_confirmed_order_in_its_admin(
    database_url: str, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, with_stock(SHIRT, 3))
        order_id = await buy(shops, merchant_id)
        await _answer(shops, order_id, "confirm")
        cancel = f"orders/{order_public_id(order_id)}/cancel"
        assert "its label is being made" in await enter(shops, cancel, {})
        await work(shops)
        said = await enter(shops, cancel, {})
        assert "Do not send it" in said
        await work(shops)
        assert (await _stands(shops, order_id)).refunds == 1

    run_shops(database_url, body, rng)


def test_nothing_is_refunded_by_itself_while_the_order_waits(
    database_url: str, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, with_stock(SHIRT, 3))
        order_id = await buy(shops, merchant_id)
        async with await connect(shops.url) as conn, transaction(conn):
            order = await lock_order(conn, order_id)
            refused = await request_refund(
                conn,
                order,
                RefundReason.DEFECTIVE,
                [RefundUnits(0, 1)],
                MERCHANT,
                shops.clock[0],
                shops.rng,
            )
        assert refused == NotRefundable("not_confirmed")

    run_shops(database_url, body, rng)


@pytest.mark.parametrize(("outcome", "refunds"), [("won", 1), ("lost", 0)])
def test_a_refund_a_dispute_held_up_is_asked_for_once_it_is_won(
    database_url: str, outcome: str, refunds: int, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, with_stock(SHIRT, 3))
        order_id = await buy(shops, merchant_id)
        fake = "http://mor/_fake/psp/acct"
        async with await connect(shops.url) as conn:
            paid = await one_row(
                conn,
                """
                SELECT a.provider_payment_id, a.amount_minor
                FROM payment_attempt a JOIN order_ o ON o.attempt_id = a.id
                WHERE o.id = %(order)s
                """,
                {"order": order_id},
                _Paid,
            )
        opened = await shops.wired.control.post(
            f"{fake}/payments/{paid.provider_payment_id}/dispute",
            json={
                "amount_minor": paid.amount_minor,
                "reason": "product_not_received",
                "debit": "with_notice",
                "stage": "dispute",
                "push": "once",
            },
        )
        assert opened.status_code in (200, 201), opened.text
        await work(shops)
        await _answer(shops, order_id, "out_of_stock")
        await work(shops)
        assert (await _stands(shops, order_id)).refunds == 0
        async with await connect(shops.url) as conn:
            theirs = await one_value(
                conn, "SELECT provider_dispute_id FROM dispute", {}, str
            )
        ended = await shops.wired.control.post(
            f"{fake}/disputes/{theirs}/release", json={"outcome": outcome}
        )
        assert ended.status_code == 200, ended.text
        await work(shops)
        assert (await _stands(shops, order_id)).refunds == refunds

    run_shops(database_url, body, rng)


def test_another_merchants_order_is_not_answered(
    database_url: str, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        await live_shop(shops, SHIRT)
        stranger = OrderId((await the_connection(shops)).id)
        path = f"orders/{order_public_id(stranger)}/answer"
        assert (await send(shops, path, {"answer": "confirm"})).status_code == 404

    run_shops(database_url, body, rng)


@pytest.mark.parametrize("confirmed_first", [True, False])
@pytest.mark.parametrize("other", ["buyer cancels", "time is up", "out of stock"])
def test_a_confirmation_and_an_end_wait_for_each_other(
    database_url: str, other: str, *, confirmed_first: bool, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, with_stock(SHIRT, 3))
        order_id = await buy(shops, merchant_id)
        now, rng = shops.clock[0], shops.rng
        said: list[object] = []

        async def confirms(conn: Connection) -> None:
            entry = await lock_entry_by_hand(conn, merchant_id)
            said.append(await confirm(conn, entry, order_id, MERCHANT, now, rng))

        async def ends(conn: Connection) -> None:
            match other:
                case "buyer cancels":
                    await cancel_order(conn, order_id, BUYER, now, rng)
                case "time is up":
                    order = await lock_order(conn, order_id)
                    await time_out(conn, order, now, rng)
                case _:
                    entry = await lock_entry_by_hand(conn, merchant_id)
                    await say_out_of_stock(conn, entry, order_id, MERCHANT, now, rng)

        if confirmed_first:
            await second_waits(shops.url, confirms, ends)
            assert said == [Decided()]
        else:
            await second_waits(shops.url, ends, confirms)
            assert len(said) == 1
            assert isinstance(said[0], DecidedBefore)
        await work(shops)
        stands = await _stands(shops, order_id)
        shipped = 1 if confirmed_first else 0
        assert (stands.shipments, stands.refunds) == (shipped, 1 - shipped)

    run_shops(database_url, body, rng)


def test_a_cancelled_order_tells_who_asked(
    database_url: str, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, SHIRT)
        order_id = await buy(shops, merchant_id)
        now = shops.clock[0]
        async with await connect(shops.url) as conn, transaction(conn):
            asked = await cancel_order(conn, order_id, BUYER, now, shops.rng)
            again = await cancel_order(conn, order_id, MERCHANT, now, shops.rng)
        assert asked == Cancellation(
            state=CancellationState.CANCELLED,
            asked_by=BUYER,
            asked_at=now,
            ended_at=now,
        )
        assert again == asked

    run_shops(database_url, body, rng)


def test_shared_stock_hold_lasts_until_the_pool_changes(
    database_url: str, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        shirt = sharing(SHIRT, 3)
        merchant_id = await live_shop(shops, shirt)
        order_id = await buy(shops, merchant_id, {S: 1})
        assert await left(shops, M) == 2
        await _answer(shops, order_id, "out_of_stock")
        await work(shops)
        assert await left(shops, M) == 0
        await put(shops, replace(shirt, title="New title"))
        await work(shops)
        assert await left(shops, M) == 0
        await put(shops, sharing(shirt, 4))
        await work(shops)
        assert await left(shops, M) == 4

    run_shops(database_url, body, rng)
