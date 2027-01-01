"""Disputes at their edges (docs/design-disputes.md §4): the staff pages, the merchant's
API and the sandbox's buttons, on a real database against the fake PSP. Every merchant,
buyer and address here is made up."""

import asyncio
import random
import re
from typing import Any

import httpx2
import pytest
from postgresql_kit.connection import transaction

from mor.carriers.records import CarrierTrackingMode
from mor.db.connect import connect
from mor.disputes.records import DisputeBearer, DisputeCause
from mor.ids import PspDisputeId
from mor.psp.port import DisputeStatus
from mor.public_ids import dispute_public_id, order_public_id, return_public_id
from mor.shipments.cancelling import ask_cancel
from tests.disputes.support import (
    bank,
    decide,
    dispute,
    other_payments,
    our_dispute,
    settle,
    start_reading,
)
from tests.helpers import count_rows
from tests.payments.support import (
    ACTOR,
    FAT_SALE_KEYED,
    Setup,
    attempts_of,
    drain,
    merchant_auth,
    stranger_auth,
    with_setup,
    words,
)
from tests.refunds.support import made_refund, only_order, paid_order
from tests.returns.support import Sold, asked, with_sold
from tests.shipments.support import labelled_shipment, make_carrier


SAME_SITE = {"origin": "http://mor"}
CROSS_SITE = {"origin": "http://evil"}
LIST = "http://mor/staff/disputes"
ANSWERS = "SELECT count(*) FROM dispute_answer"
STATEMENTS = "SELECT count(*) FROM dispute_statement"


async def _disputed(setup: Setup, stage: str = "dispute") -> PspDisputeId:
    await paid_order(setup)
    await drain(setup)
    return await _dispute_it(setup, stage)


async def _dispute_it(setup: Setup, stage: str = "dispute") -> PspDisputeId:
    paid = (await attempts_of(setup))[-1].amount.amount_minor
    theirs = await dispute(setup, paid, stage=stage)
    await drain(setup)
    return theirs


async def _address(setup: Setup, theirs: PspDisputeId) -> str:
    return f"{LIST}/{dispute_public_id((await our_dispute(setup, theirs)).id)}"


async def _get(setup: Setup, url: str) -> str:
    answer = await setup.wired.control.get(url)
    assert answer.status_code == 200, answer.text
    return answer.text


async def _post(
    setup: Setup, url: str, form: dict[str, str], headers: dict[str, str] = SAME_SITE
) -> httpx2.Response:
    return await setup.wired.control.post(url, data=form, headers=headers)


async def _said(setup: Setup, url: str, form: dict[str, str]) -> str:
    """The note the page comes back with."""
    sent = await _post(setup, url, form)
    assert sent.status_code == 303, sent.text
    shown = words(await _get(setup, f"http://mor{_path(sent)}"))
    return shown


def _path(sent: httpx2.Response) -> str:
    return sent.headers["location"].removeprefix("http://mor")


# --- the staff pages ----------------------------------------------------------------


def test_evidence_is_drafted_from_what_we_know_and_sent_as_changed(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        await made_refund(setup, sold.order_id, 1)
        await drain(setup)
        theirs = await _dispute_it(setup)
        address = await _address(setup, theirs)
        page = await _get(setup, address)
        assert "delivered" in page
        assert "We refunded" in page
        for name in (
            "invoice_number",
            "carrier_name",
            "tracking_number",
            "delivered_at",
            "delivery_address",
        ):
            assert re.search(rf'name="{name}" value="[^"]+"', page), name
        form = {
            "number": "1",
            "explanation": "The buyer signed for it.",
            "invoice_number": "INV-9",
            "delivered_at": "2026-11-20T09:30",
        }
        assert "answer 1 is on its way" in await _said(
            setup, f"{address}/evidence", form
        )
        assert "it was answered meanwhile" in await _said(
            setup, f"{address}/evidence", form
        )
        await drain(setup)
        shown = words(await _get(setup, address))
        assert "The buyer signed for it." in shown
        assert "the buyer's bank decides" in shown
        assert await count_rows(setup.url, ANSWERS) == 1

    with_sold(database_url, None, body, rng)


def test_a_dispute_is_accepted_only_by_who_says_they_are_sure(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup) -> None:
        theirs = await _disputed(setup)
        accept = f"{await _address(setup, theirs)}/accept"
        assert (await _post(setup, accept, {"number": "1"})).status_code == 400
        sure = {"number": "1", "sure": "yes"}
        assert (await _post(setup, accept, sure, CROSS_SITE)).status_code == 403
        assert await count_rows(setup.url, ANSWERS) == 0
        assert "on its way" in await _said(setup, accept, sure)
        await drain(setup)
        assert (await our_dispute(setup, theirs)).state == DisputeStatus.ACCEPTED

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


@pytest.mark.parametrize(
    "form",
    [
        {"number": "1", "explanation": "x", "delivered_at": "yesterday"},
        {"number": "1", "explanation": "a\x00b"},
        {"number": "one", "explanation": "x"},
        {"explanation": "x"},
    ],
)
def test_a_form_we_cannot_read_sends_nothing(
    database_url: str, form: dict[str, str], rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        theirs = await _disputed(setup)
        sent = await _post(setup, f"{await _address(setup, theirs)}/evidence", form)
        assert sent.status_code == 400
        assert await count_rows(setup.url, ANSWERS) == 0

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


def test_who_bears_a_loss_is_decided_on_its_page(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        await start_reading(setup)
        await paid_order(setup)
        await drain(setup)
        await other_payments(setup)
        theirs = await _dispute_it(setup)
        address = await _address(setup, theirs)
        assert "Who bears it" not in words(await _get(setup, address))
        await bank(setup, theirs, "lost")
        assert "ours until a person says who bears it" in words(await _get(setup, LIST))
        merchants = {
            "number": "1",
            "bearer": "merchant",
            "cause": "not_as_described",
        }
        url = f"{address}/decide"
        assert "in its settlement" in await _said(setup, url, merchants)
        await settle(setup)
        unexplained = {"number": "1", "bearer": "ours", "cause": "other"}
        assert "say in the note" in await _said(setup, url, unexplained)
        fraud = {**merchants, "cause": "fraud"}
        assert "does not bear this cause" in await _said(setup, url, fraud)
        assert "the merchant bears" in await _said(setup, url, merchants)
        assert "decided meanwhile" in await _said(setup, url, merchants)
        again = {**unexplained, "number": "2", "note": "we were too late"}
        assert "decided: we bear it" in await _said(setup, url, again)
        assert "ours until a person" not in words(await _get(setup, LIST))

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


def test_the_list_shows_what_to_answer_by_its_deadline(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        assert "No disputes yet." in await _get(setup, LIST)
        theirs = await _disputed(setup)
        assert "answer it before" in words(await _get(setup, LIST))
        setup.clock[0] = (await our_dispute(setup, theirs)).respond_by
        assert "answer it before" not in words(await _get(setup, LIST))
        page = words(await _get(setup, await _address(setup, theirs)))
        assert "The time to answer is over." in page

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


def test_a_cancelled_order_a_lost_dispute_left_no_room_for_is_listed(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup) -> None:
        await make_carrier(setup, CarrierTrackingMode.POLL)
        shipment = await labelled_shipment(setup)
        theirs = await _dispute_it(setup)
        async with await connect(setup.url) as conn, transaction(conn):
            await ask_cancel(conn, shipment.id, ACTOR, setup.clock[0], setup.rng)
        await drain(setup)
        heading = "Not refunded, as a dispute took the money"
        assert heading not in await _get(setup, LIST)
        await bank(setup, theirs, "lost")
        shown = words(await _get(setup, LIST))
        assert heading in shown
        assert f"{order_public_id(await only_order(setup))}" in shown
        assert "the order was cancelled" in shown
        await bank(setup, theirs, "won")
        assert heading not in await _get(setup, LIST)

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


def test_a_return_a_lost_dispute_left_no_room_for_is_listed(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        theirs = await _dispute_it(setup)
        name = str(return_public_id(await asked(setup, sold)))
        assert name not in await _get(setup, LIST)
        await bank(setup, theirs, "lost")
        assert f"return {name}" in words(await _get(setup, LIST))
        await bank(setup, theirs, "won")
        assert name not in await _get(setup, LIST)

    with_sold(database_url, None, body, rng)


def test_a_settled_line_the_psp_never_told_of_is_listed(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        await start_reading(setup)
        await paid_order(setup)
        await drain(setup)
        await other_payments(setup)
        paid = (await attempts_of(setup))[-1].amount.amount_minor
        theirs = await dispute(setup, paid, push="bad_signature")
        await drain(setup)
        await settle(setup)
        # Its news is asked for once: here the line waits for it no more.
        heading = "Settled, but never told"
        assert heading not in await _get(setup, LIST)
        async with await connect(setup.url) as conn, transaction(conn):
            await conn.execute(
                "UPDATE settlement_line SET state = 'waiting' WHERE type = 'dispute'"
            )
        shown = words(await _get(setup, LIST))
        assert heading in shown and str(theirs) in shown

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


# --- the merchant's API -------------------------------------------------------------


async def _tell(
    setup: Setup, url: str, text: str, headers: dict[str, str], key: str = "key-1"
) -> httpx2.Response:
    return await setup.wired.control.post(
        f"{url}/statements",
        json={"text": text},
        headers={**headers, "idempotency-key": key},
    )


async def _dispute_url(setup: Setup, theirs: PspDisputeId) -> str:
    ours = await our_dispute(setup, theirs)
    return f"http://mor/v1/disputes/{dispute_public_id(ours.id)}"


def test_a_merchant_reads_its_disputes_and_tells_us_what_it_knows(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup) -> None:
        theirs = await _disputed(setup)
        mine = await merchant_auth(setup)
        url = await _dispute_url(setup, theirs)
        told = await _tell(setup, url, "They wrote that it fits well.", mine)
        assert told.status_code == 201, told.text
        again = await _tell(setup, url, "They wrote that it fits well.", mine)
        assert (again.status_code, again.json()) == (201, told.json())
        reused = await _tell(setup, url, "Something else.", mine)
        assert reused.json()["error"]["code"] == "idempotency_key_reused"
        assert await count_rows(setup.url, STATEMENTS) == 1
        page = await _get(setup, await _address(setup, theirs))
        assert "They wrote that it fits well." in page

        one: dict[str, Any] = (await setup.wired.control.get(url, headers=mine)).json()
        assert one == told.json()
        assert one["state"] == "needs_response"
        assert one["statements"][0]["text"] == "They wrote that it fits well."
        assert (one["evidence_sent_at"], one["decision"]) == (None, None)
        order_id = order_public_id(await only_order(setup))
        order = await setup.wired.control.get(
            f"http://mor/v1/orders/{order_id}", headers=mine
        )
        assert order.json()["disputes"] == [one]

        await bank(setup, theirs, "lost")
        ours = DisputeBearer.OURS
        await decide(setup, theirs, 1, ours, DisputeCause.FRAUD, "for us only")
        lost = await setup.wired.control.get(url, headers=mine)
        decision = {"bearer": "ours", "cause": "fraud", "amount": None}
        assert lost.json()["decision"] == decision
        assert "for us only" not in lost.text

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


def test_nothing_is_told_once_we_answered(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        theirs = await _disputed(setup)
        mine = await merchant_auth(setup)
        url = await _dispute_url(setup, theirs)
        address = await _address(setup, theirs)
        for text in ("", "  ", "a\x00b"):
            assert (await _tell(setup, url, text, mine)).status_code == 400
        await _post(
            setup, f"{address}/evidence", {"number": "1", "explanation": "It came."}
        )
        late = await _tell(setup, url, "More.", mine)
        assert late.status_code == 409
        assert late.json()["error"]["code"] == "dispute_answered"
        await drain(setup)
        one = await setup.wired.control.get(url, headers=mine)
        assert one.json()["evidence_sent_at"] is not None
        await bank(setup, theirs, "won")
        # A refusal leaves its key free.
        over = await _tell(setup, url, "More.", mine)
        assert over.json()["error"]["code"] == "dispute_over"
        assert await count_rows(setup.url, STATEMENTS) == 0

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


def test_nothing_is_told_after_the_deadline(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        theirs = await _disputed(setup)
        setup.clock[0] = (await our_dispute(setup, theirs)).respond_by
        late = await _tell(
            setup,
            await _dispute_url(setup, theirs),
            "More.",
            await merchant_auth(setup),
        )
        assert late.json()["error"]["code"] == "answer_time_over"

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


def test_another_merchant_finds_no_dispute(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        theirs = await _disputed(setup)
        url = await _dispute_url(setup, theirs)
        other = await stranger_auth(setup)
        assert (await setup.wired.control.get(url, headers=other)).status_code == 404
        assert (await _tell(setup, url, "Mine.", other)).status_code == 404
        listed = await setup.wired.control.get("http://mor/v1/disputes", headers=other)
        assert listed.json() == {"object": "list", "data": [], "has_more": False}
        assert (await setup.wired.control.get(url)).status_code == 401

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


def test_the_list_of_disputes_is_filtered_and_paged(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        await paid_order(setup)
        await drain(setup)
        paid = (await attempts_of(setup))[-1].amount.amount_minor
        first = await dispute(setup, paid // 2)
        await drain(setup)
        second = await dispute(setup, paid // 4, stage="inquiry")
        await drain(setup)
        mine = await merchant_auth(setup)
        names = [
            str(dispute_public_id((await our_dispute(setup, theirs)).id))
            for theirs in (second, first)
        ]

        async def listed(query: str) -> list[str]:
            answer = await setup.wired.control.get(
                f"http://mor/v1/disputes{query}", headers=mine
            )
            assert answer.status_code == 200, answer.text
            return [each["id"] for each in answer.json()["data"]]

        assert await listed("") == names
        assert await listed("?state=inquiry") == names[:1]
        assert await listed(f"?starting_after={names[0]}") == names[1:]
        for query in ("?state=odd", "?starting_after=dsp_1", "?page=2"):
            refused = await setup.wired.control.get(
                f"http://mor/v1/disputes{query}", headers=mine
            )
            assert refused.status_code == 400, query

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


# --- the sandbox --------------------------------------------------------------------


def test_the_sandbox_plays_the_buyers_bank(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        await paid_order(setup)
        await drain(setup)
        attempt = (await attempts_of(setup))[-1]
        sandbox = "http://mor/_fake/sandbox"
        opened = {"attempt_id": str(attempt.id), "stage": "inquiry"}
        crossed = await _post(setup, f"{sandbox}/dispute", opened, CROSS_SITE)
        assert crossed.status_code == 403
        assert "vendor answered 20" in await _said(setup, f"{sandbox}/dispute", opened)
        await drain(setup)
        ids = re.findall(
            r'name="dispute_id" value="([^"]+)"', await _get(setup, "http://mor/_fake/")
        )
        assert len(set(ids)) == 1
        for outcome, state in (
            ("opened", DisputeStatus.NEEDS_RESPONSE),
            ("lost", DisputeStatus.LOST),
            ("won", DisputeStatus.WON),
        ):
            end = {"dispute_id": ids[0], "outcome": outcome}
            await _said(setup, f"{sandbox}/dispute-end", end)
            await drain(setup)
            count = f"SELECT count(*) FROM dispute WHERE state = '{state.value}'"
            assert await count_rows(setup.url, count) == 1

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))
