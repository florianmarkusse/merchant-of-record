"""A merchant's balance and payouts through its API (docs/design-payouts.md §12)."""

import random
from typing import Any

import pytest
from conventions_core.dates import iso_day

from mor.ids import JournalKey
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.payouts.records import PayoutRail
from mor.payouts.told import MovementKind, movement_kind
from mor.public_ids import order_public_id, payout_public_id
from tests.payments.support import Setup, drain, merchant_auth, stranger_auth
from tests.payouts.support import (
    PRICE,
    approve_payout,
    history_of,
    make_rail,
    next_month,
    press,
    set_up,
    sgd,
    top_up,
)
from tests.refunds.support import made_refund
from tests.returns.support import Sold, with_sold


UNIT = PRICE // 2


def _sgd(amount_minor: int) -> dict[str, object]:
    return {"amount_minor": amount_minor, "currency": "SGD"}


async def _get(setup: Setup, path: str, auth: dict[str, str]) -> Any:
    answer = await setup.wired.control.get(f"http://mor/v1/{path}", headers=auth)
    assert answer.status_code == 200, answer.text
    return answer.json()


async def _payable(setup: Setup, reserve_bps: int = 0) -> None:
    account = await make_rail(setup)
    await top_up(setup, account, Money(1_000_000, Currency.SGD))
    await set_up(
        setup, sgd(1000), reserve_bps=reserve_bps, rail=PayoutRail(account.id, None)
    )


def test_the_balance_is_held_then_payable_then_in_the_reserve(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        mine = await merchant_auth(setup)

        async def balance() -> object:
            shown = await _get(setup, "balance", mine)
            assert shown["object"] == "balance"
            return shown["currencies"]

        def row(held: int, payable: int, reserve: int) -> list[object]:
            return [
                {
                    "held": _sgd(held),
                    "payable": _sgd(payable),
                    "reserve": _sgd(reserve),
                }
            ]

        assert await balance() == row(PRICE, 0, 0)
        await _payable(setup, reserve_bps=1000)
        assert await balance() == row(0, PRICE, 0)
        await next_month(setup)
        assert await balance() == row(0, 0, PRICE // 10)

    with_sold(database_url, None, body, rng)


def test_a_payout_shows_its_orders_and_what_was_taken_off_them(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        await made_refund(setup, sold.order_id, 1)
        await drain(setup)
        await _payable(setup, reserve_bps=1000)
        run = await next_month(setup)
        assert run.payout_id is not None
        await approve_payout(setup, run.payout_id)
        listed = await _get(setup, "payouts", await merchant_auth(setup))
        assert listed["object"] == "list"
        assert listed["has_more"] is False
        (payout,) = listed["data"]
        assert payout["id"] == payout_public_id(run.payout_id)
        assert payout["state"] == "processing"
        assert payout["month"] == iso_day(run.month)
        (part,) = payout["parts"]
        (order,) = payout["orders"]
        assert order["order_id"] == order_public_id(sold.order_id)
        sale, refund = order["movements"]
        assert (sale["type"], sale["amount"]) == ("sale", _sgd(PRICE))
        assert refund["type"] == "refund"
        assert refund["amount"]["amount_minor"] < -UNIT  # with our fees
        left = PRICE + refund["amount"]["amount_minor"]
        assert order["amounts"] == [_sgd(left)]
        assert part["orders"] == _sgd(left)
        assert part["earlier"] == _sgd(0)
        assert part["reserve"] == _sgd(left // 10)
        assert part["paid"] == _sgd(left - left // 10)
        assert payout["amount"] == part["paid"]

    with_sold(database_url, None, body, rng)


def test_a_deduction_after_the_payout_shows_and_counts_in_no_part_of_it(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        await _payable(setup)
        run = await next_month(setup)
        setup.clock[0] = run.updated_at.replace(minute=30)
        await made_refund(setup, sold.order_id, 1)
        await drain(setup)
        mine = await merchant_auth(setup)
        (payout,) = (await _get(setup, "payouts", mine))["data"]
        (order,) = payout["orders"]
        assert order["amounts"] == [_sgd(PRICE)]
        assert order["movements"][1]["created_at"] > payout["created_at"]
        owes = (await _get(setup, "balance", mine))["currencies"][0]["payable"]
        assert owes == order["movements"][1]["amount"]

    with_sold(database_url, None, body, rng)


def test_money_that_came_back_is_in_the_next_payout_as_earlier(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup, _sold: Sold) -> None:
        await _payable(setup)
        first = await next_month(setup)
        assert first.payout_id is not None
        await press(setup, first.payout_id, "refuse")
        second = await next_month(setup)
        assert second.payout_id is not None
        mine = await merchant_auth(setup)
        newest, oldest = (await _get(setup, "payouts", mine))["data"]
        assert oldest["state"] == "withdrawn"
        assert newest["orders"] == []
        assert newest["parts"][0]["orders"] == _sgd(0)
        assert newest["parts"][0]["earlier"] == _sgd(PRICE)
        assert (await history_of(setup, second.payout_id)).facts.orders == 0

        after = f"payouts?starting_after={newest['id']}"
        assert [each["id"] for each in (await _get(setup, after, mine))["data"]] == [
            oldest["id"]
        ]
        for query in ("?starting_after=po_1", "?page=2"):
            refused = await setup.wired.control.get(
                f"http://mor/v1/payouts{query}", headers=mine
            )
            assert refused.status_code == 400, query

        other = await stranger_auth(setup)
        assert (await _get(setup, "payouts", other))["data"] == []
        assert (await _get(setup, "balance", other))["currencies"] == []
        foreign = await setup.wired.control.get(f"http://mor/v1/{after}", headers=other)
        assert foreign.status_code == 400
        for path in ("balance", "payouts"):
            nobody = await setup.wired.control.get(f"http://mor/v1/{path}")
            assert nobody.status_code == 401

    with_sold(database_url, None, body, rng)


@pytest.mark.parametrize(
    ("key", "kind"),
    [
        ("capture:a", MovementKind.SALE),
        ("refund:a", MovementKind.REFUND),
        ("cancelled:a", MovementKind.REFUND),
        ("dispute-decision:a:1", MovementKind.DISPUTE),
        ("variance:a:1:reversed", MovementKind.CARRIER_DIFFERENCE),
    ],
)
def test_each_entry_of_an_order_has_a_kind(key: str, kind: MovementKind) -> None:
    assert movement_kind(JournalKey(key)) == kind
