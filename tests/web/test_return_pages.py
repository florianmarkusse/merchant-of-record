"""Returns at their edges (docs/design-refunds.md §8, §9): the buyer's two steps on the
order page, the merchant's API and the staff pages, on a real database against the fake
carrier and PSP. Every merchant, buyer and address here is made up."""

import asyncio
from dataclasses import replace
from typing import Any

import httpx2
import pytest
from conventions_core.dates import nato_minute, rfc3339_seconds
from postgresql_kit.rows import one_value

from mor.carriers.records import CarrierTrackingMode
from mor.db.connect import connect
from mor.ids import ReturnRequestId, ShipmentId
from mor.merchants.return_settings import KeepIt
from mor.public_ids import (
    order_public_id,
    refund_public_id,
    return_public_id,
    shipment_public_id,
)
from mor.refunds.records import RefundReason
from mor.returns.records import ReturnState
from mor.returns.review import (
    ReturnSeen,
    merchant_returns,
    one_return,
    recent_returns,
)
from mor.shipments.records import BookingState, TrackingStatus
from mor.shipments.store import recent_shipments
from mor.web.api_return_wire import return_list_out
from tests.helpers import count_rows
from tests.payments.support import (
    FAT_SALE_KEYED,
    Setup,
    drain,
    merchant_auth,
    stranger_auth,
    with_setup,
    words,
)
from tests.refunds.support import made_refund
from tests.returns.support import (
    DAY,
    HOUR,
    Sold,
    asked,
    carrier_leaves,
    claimed,
    depot,
    paid_back,
    returns_of,
    scan,
    sent_parcel,
    with_sold,
)
from tests.shipments.support import labelled_shipment, make_carrier


SAME_SITE = {"origin": "http://mor"}
CROSS_SITE = {"origin": "http://evil"}
RETURNS = "SELECT count(*) FROM return_request"
WHOLE_ONLY = replace(FAT_SALE_KEYED, partial_refunds=False)


async def _order_url(setup: Setup) -> str:
    async with await connect(setup.url) as conn:
        token = await one_value(conn, "SELECT buyer_token FROM order_", {}, str)
    return f"http://mor/o/{token}"


async def _page(setup: Setup, url: str) -> str:
    answer = await setup.wired.control.get(url)
    assert answer.status_code == 200, answer.text
    return words(answer.text)


async def _send(setup: Setup, url: str, form: dict[str, str]) -> httpx2.Response:
    return await setup.wired.control.post(url, data=form, headers=SAME_SITE)


async def _seen(setup: Setup, return_id: ReturnRequestId) -> ReturnSeen:
    async with await connect(setup.url) as conn:
        seen = await one_return(conn, return_id, setup.clock[0])
    assert seen is not None
    return seen


CLAIM = {
    "number": "1",
    "units-0": "1",
    "reason": "defective",
    "explanation": "a seam is open",
}


# --- the buyer ------------------------------------------------------------------


def test_a_buyer_withdraws_in_two_steps_and_sends_the_goods_back(
    database_url: str,
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        url = await _order_url(setup)
        api = setup.wired.control
        path = url.removeprefix("http://mor")
        home = (await api.get(url)).text
        assert f'href="{path}/withdraw"' in home
        assert "Withdraw from contract here" in home

        question = await api.get(f"{url}/withdraw")
        assert "Confirm withdrawal</button>" in question.text
        assert order_public_id(sold.order_id) in question.text
        # All of it, unless the buyer says less.
        assert 'name="units-0"' in question.text
        assert 'value="2"' in question.text
        # Under `no-referrer` a browser would send the form with no origin.
        assert question.headers["referrer-policy"] == "same-origin"
        form = {"number": "1", "units-0": "1"}
        evil = await api.post(f"{url}/withdraw", data=form, headers=CROSS_SITE)
        assert evil.status_code == 403
        assert await count_rows(setup.url, RETURNS) == 0

        requested_at = setup.clock[0]
        for _ in range(2):
            sent = await _send(setup, f"{url}/withdraw", form)
            assert sent.status_code == 303, sent.text
            assert sent.headers["location"] == path
        assert await count_rows(setup.url, RETURNS) == 1
        page = await _page(setup, url)
        assert "Accepted. We are preparing your return label." in page
        assert f"You withdrew from the contract on {nato_minute(requested_at)}" in page

        await drain(setup)
        (made,) = await returns_of(setup, sold)
        assert made.closes_at is not None
        page = await _page(setup, url)
        assert (
            f"Send the goods back with this label by {nato_minute(made.closes_at)}."
        ) in page
        parcel = await sent_parcel(setup, made.id)
        assert f"Tracking number: {parcel.tracking_number}" in page
        label = await api.get(f"{url}/returns/1/label.pdf")
        assert label.status_code == 200
        assert label.headers["content-type"] == "application/pdf"
        assert label.headers["referrer-policy"] == "no-referrer"
        assert label.content.startswith(b"%PDF")

        await scan(setup, sold.carrier, parcel, whole=False)
        assert "The goods are on their way back." in await _page(setup, url)
        await scan(setup, sold.carrier, parcel, whole=True)
        page = await _page(setup, url)
        assert "The goods arrived back." in page
        assert "We refunded" in page

    with_sold(database_url, depot(), body)


def test_a_label_is_only_of_its_orders_own_open_return(database_url: str) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        url = await _order_url(setup)
        await asked(setup, sold)
        api = setup.wired.control
        for wrong in (
            f"{url}/returns/2/label.pdf",
            f"{url}/returns/x/label.pdf",
            f"{url}/returns/9999999999999/label.pdf",
            "http://mor/o/nobodys/returns/1/label.pdf",
        ):
            assert (await api.get(wrong)).status_code == 404, wrong
        assert (await api.get(f"{url}/returns/1/label.pdf")).status_code == 200
        setup.clock[0] += 31 * DAY
        await drain(setup)
        (closed,) = await returns_of(setup, sold)
        assert closed.state == ReturnState.CLOSED
        assert (await api.get(f"{url}/returns/1/label.pdf")).status_code == 404
        page = await _page(setup, url)
        assert "This return is closed." in page
        assert "Contact us if you sent them" in page

    with_sold(database_url, depot(), body)


def test_a_buyer_who_keeps_the_goods_reads_so(database_url: str) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        del sold
        url = await _order_url(setup)
        await _send(setup, f"{url}/withdraw", {"number": "1", "units-0": "2"})
        await drain(setup)
        page = await _page(setup, url)
        assert "Accepted. You may keep the goods." in page
        assert "We refunded" in page
        # Nothing is left to ask for.
        assert "Withdraw from contract here" not in page
        assert "Report a problem" not in page
        again = await setup.wired.control.get(f"{url}/withdraw")
        assert again.status_code == 303

    with_sold(database_url, KeepIt(), body)


def test_a_buyer_claims_and_reads_the_answer(database_url: str) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        url = await _order_url(setup)
        assert "Report a problem with the goods" in await _page(setup, url)
        assert "Tell us more" in await _page(setup, f"{url}/claim")
        sent = await _send(setup, f"{url}/claim", CLAIM)
        assert sent.status_code == 303, sent.text
        page = await _page(setup, url)
        assert "Your request is being looked at." in page
        assert "You wrote: a seam is open" in page
        (made,) = await returns_of(setup, sold)
        assert made.reason == RefundReason.DEFECTIVE

        auth = await merchant_auth(setup)
        await _decide(setup, auth, made.id, "reject", "k-1", {"reason": "it was <cut>"})
        page = await _page(setup, url)
        assert "Your request was not accepted." in page
        assert "The reason given: it was <cut>" in page

    with_sold(database_url, depot(), body)


@pytest.mark.parametrize(
    ("way", "changed", "said"),
    [
        ("withdraw", {"units-0": "0"}, "Choose at least one item."),
        ("withdraw", {"units-0": ""}, "Choose at least one item."),
        ("withdraw", {"units-0": "3"}, "Choose from what is left."),
        ("withdraw", {"units-0": "-1"}, "in digits"),
        ("withdraw", {"units-0": "123456"}, "in digits"),
        ("withdraw", {"number": "2"}, "out of date"),
        ("claim", {"reason": ""}, "Choose what is wrong"),
        ("claim", {"reason": "lost"}, "Choose what is wrong"),
        ("claim", {"explanation": " \r\n "}, "Tell us what is wrong with the goods."),
    ],
)
def test_a_form_that_is_refused_comes_back_filled_in(
    database_url: str, way: str, changed: dict[str, str], said: str
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        del sold
        url = await _order_url(setup)
        refused = await _send(setup, f"{url}/{way}", CLAIM | changed)
        assert refused.status_code == 409
        page = words(refused.text)
        assert said in page
        assert 'role="alert"' in refused.text
        assert 'name="number" value="1"' in refused.text
        if way == "claim" and "explanation" not in changed:
            assert "a seam is open" in page
        assert await count_rows(setup.url, RETURNS) == 0

    with_sold(database_url, depot(), body)


@pytest.mark.parametrize(
    "bad", [{"number": "x"}, {"explanation": "a\x00b"}, {"explanation": "x" * 2001}]
)
def test_what_is_no_form_of_ours_is_refused(
    database_url: str, bad: dict[str, str]
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        del sold
        url = await _order_url(setup)
        refused = await _send(setup, f"{url}/claim", CLAIM | bad)
        assert refused.status_code == 400
        assert await count_rows(setup.url, RETURNS) == 0
        unknown = await _send(setup, "http://mor/o/nobodys/claim", CLAIM)
        assert unknown.status_code == 404
        gone = await setup.wired.control.get("http://mor/o/nobodys/claim")
        assert gone.status_code == 404

    with_sold(database_url, depot(), body)


def test_line_breaks_count_as_a_browser_counts_them(database_url: str) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        url = await _order_url(setup)
        long = "a\r\n" * 999 + "ab"  # 2,000 characters in the browser
        sent = await _send(setup, f"{url}/claim", CLAIM | {"explanation": long})
        assert sent.status_code == 303, sent.text
        (made,) = await returns_of(setup, sold)
        assert made.explanation == long.replace("\r\n", "\n")

    with_sold(database_url, depot(), body)


def test_another_form_beside_the_first_is_not_taken_for_it(database_url: str) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        url = await _order_url(setup)
        first = await _send(setup, f"{url}/withdraw", {"number": "1", "units-0": "1"})
        assert first.status_code == 303
        beside = await _send(setup, f"{url}/claim", CLAIM)
        assert beside.status_code == 409
        assert "You asked for return 1 meanwhile" in words(beside.text)
        assert "a seam is open" in beside.text
        assert await count_rows(setup.url, RETURNS) == 1
        assert 'name="number" value="2"' in beside.text
        again = await _send(setup, f"{url}/claim", CLAIM | {"number": "2"})
        assert again.status_code == 303
        assert len(await returns_of(setup, sold)) == 2

    with_sold(database_url, depot(), body)


def test_a_buyer_after_the_window_reads_so_and_may_still_claim(
    database_url: str,
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        del sold
        url = await _order_url(setup)
        setup.clock[0] += 60 * DAY
        page = await _page(setup, url)
        assert "The time to change your mind ended" in page
        assert "Withdraw from contract here" not in page
        assert "Report a problem with the goods" in page
        assert (await setup.wired.control.get(f"{url}/withdraw")).status_code == 303
        late = await _send(setup, f"{url}/withdraw", {"number": "1", "units-0": "1"})
        assert late.status_code == 409
        assert "The time to change your mind is over." in words(late.text)
        assert "Confirm withdrawal" not in late.text
        assert (await _send(setup, f"{url}/claim", CLAIM)).status_code == 303

    with_sold(database_url, depot(), body)


def test_a_payment_that_gives_no_parts_back_takes_everything_and_says_why(
    database_url: str,
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        url = await _order_url(setup)
        question = await setup.wired.control.get(f"{url}/withdraw")
        assert "refund only everything at once" in words(question.text)
        assert 'type="number"' not in question.text
        part = await _send(setup, f"{url}/withdraw", {"number": "1", "units-0": "1"})
        assert part.status_code == 409
        whole = await _send(setup, f"{url}/withdraw", {"number": "1", "units-0": "2"})
        assert whole.status_code == 303
        assert len(await returns_of(setup, sold)) == 1

    with_sold(database_url, depot(), body, wiring=WHOLE_ONLY)


def test_too_late_to_cancel_leads_to_the_withdrawal(database_url: str) -> None:
    async def body(setup: Setup) -> None:
        carrier = await make_carrier(setup, CarrierTrackingMode.PUSH_FAT)
        shipment = await labelled_shipment(setup)
        url = await _order_url(setup)
        # Before the first scan, cancelling is what is offered.
        page = await _page(setup, url)
        assert "Cancel this order" in page
        assert "Withdraw from contract here" not in page
        early = await _send(setup, f"{url}/withdraw", {"number": "1", "units-0": "1"})
        assert early.status_code == 409
        assert "You can cancel the order" in words(early.text)

        setup.clock[0] += HOUR
        await scan(setup, carrier, shipment, whole=False)
        late = await setup.wired.control.post(f"{url}/cancel", headers=SAME_SITE)
        assert late.status_code == 409
        assert "Withdraw from contract here" in late.text
        page = await _page(setup, url)
        assert "before your parcel arrives too" in page
        assert "Report a problem" not in page  # nobody has seen the goods yet
        soon = await _send(setup, f"{url}/claim", CLAIM)
        assert "not delivered yet" in words(soon.text)

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


def test_a_buyer_whose_cancelling_came_too_late_may_withdraw(database_url: str) -> None:
    async def body(setup: Setup) -> None:
        carrier = await make_carrier(setup, CarrierTrackingMode.PUSH_FAT)
        shipment = await labelled_shipment(setup)
        released = await setup.wired.control.post(
            f"{carrier.base}/events/release",
            json={"tracking_number": shipment.tracking_number},
        )
        assert released.status_code == 200
        url = await _order_url(setup)
        await setup.wired.control.post(f"{url}/cancel", headers=SAME_SITE)
        await drain(setup)
        page = await _page(setup, url)
        assert "It was too late to cancel your order" in page
        assert "You can still withdraw from the contract, below." in page
        assert "Withdraw from contract here" in page

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


# --- the merchant's API -----------------------------------------------------------

API = "http://mor/v1/returns"


async def _decide(
    setup: Setup,
    auth: dict[str, str],
    return_id: ReturnRequestId,
    decision: str,
    key: str,
    body: dict[str, str] | None = None,
) -> httpx2.Response:
    return await setup.wired.control.post(
        f"{API}/{return_public_id(return_id)}/{decision}",
        headers={**auth, "idempotency-key": key},
        json=body or {},
    )


def _code(answer: httpx2.Response) -> str:
    return answer.json()["error"]["code"]


def test_a_merchant_reads_and_approves_a_claim_once_per_key(database_url: str) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        requested_at = setup.clock[0]
        return_id = await claimed(setup, sold)
        auth = await merchant_auth(setup)
        api = setup.wired.control
        address = f"{API}/{return_public_id(return_id)}"
        read = await api.get(address, headers=auth)
        assert read.status_code == 200, read.text
        shown: dict[str, Any] = read.json()
        assert shown == {
            "id": return_public_id(return_id),
            "object": "return",
            "order_id": order_public_id(sold.order_id),
            "number": 1,
            "reason": "defective",
            "explanation": "a seam is open",
            "state": "requested",
            "lines": [{"line": 0, "quantity": 1}],
            "goes_back": True,
            "requested_at": rfc3339_seconds(requested_at),
            "answer_by": rfc3339_seconds(requested_at + 3 * DAY),
            "send_by": None,
            "rejected_because": None,
            "parcel": None,
            "refund_id": None,
        }
        listed = await api.get(API, headers=auth)
        assert listed.json() == {
            "object": "list",
            "data": [shown],
            "has_more": False,
        }
        order = await api.get(
            f"http://mor/v1/orders/{order_public_id(sold.order_id)}", headers=auth
        )
        assert order.json()["returns"] == [shown]

        assert (await api.post(f"{address}/approve", headers=auth)).status_code == 400
        approved = await _decide(setup, auth, return_id, "approve", "k-1")
        assert approved.status_code == 200, approved.text
        assert approved.json() == shown | {"state": "approved", "answer_by": None}
        await drain(setup)
        replayed = await _decide(setup, auth, return_id, "approve", "k-1")
        assert (replayed.status_code, replayed.content) == (200, approved.content)
        reused = await _decide(setup, auth, return_id, "reject", "k-1", {"reason": "x"})
        assert _code(reused) == "idempotency_key_reused"
        again = await _decide(setup, auth, return_id, "approve", "k-2")
        assert (again.status_code, _code(again)) == (409, "return_decided")

        parcel = await sent_parcel(setup, return_id)
        await scan(setup, sold.carrier, parcel, whole=True)
        ended = (await api.get(address, headers=auth)).json()
        assert ended["parcel"]["tracking_number"] == parcel.tracking_number
        assert ended["parcel"]["tracking"] == "delivered"
        assert ended["send_by"] is not None
        assert ended["refund_id"].startswith("ref_")

    with_sold(database_url, depot(), body)


def test_a_merchant_rejects_with_a_reason_and_only_its_own(database_url: str) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        return_id = await claimed(setup, sold)
        auth = await merchant_auth(setup)
        for bad in ({}, {"reason": ""}, {"reason": "  "}, {"reason": "a\x00"}):
            refused = await _decide(setup, auth, return_id, "reject", "k-1", bad)
            assert (refused.status_code, _code(refused)) == (400, "invalid_field"), bad
        other = await stranger_auth(setup)
        api = setup.wired.control
        address = f"{API}/{return_public_id(return_id)}"
        assert (await api.get(address, headers=other)).status_code == 404
        assert (await api.get(API, headers=other)).json()["data"] == []
        theirs = await _decide(setup, other, return_id, "approve", "k-1")
        assert theirs.status_code == 404
        for path in ("", "/ret_x"):
            assert (await api.get(f"{API}{path}")).status_code == 401
        assert (await api.get(f"{API}/ret_x", headers=auth)).status_code == 404

        rejected = await _decide(
            setup, auth, return_id, "reject", "k-1", {"reason": " worn "}
        )
        assert rejected.status_code == 200, rejected.text
        shown = rejected.json()
        assert (shown["state"], shown["rejected_because"]) == ("rejected", "worn")

    with_sold(database_url, depot(), body)


def test_a_merchant_too_late_or_refunded_since_is_told_so(database_url: str) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        auth = await merchant_auth(setup)
        return_id = await claimed(setup, sold, quantity=2)
        await made_refund(setup, sold.order_id, 2)
        await drain(setup)
        gone = await _decide(setup, auth, return_id, "approve", "k-1")
        assert (gone.status_code, _code(gone)) == (409, "refunded_already")
        setup.clock[0] += 3 * DAY
        late = await _decide(setup, auth, return_id, "reject", "k-1", {"reason": "x"})
        assert (late.status_code, _code(late)) == (409, "answer_time_over")

    with_sold(database_url, depot(), body)


def test_a_merchant_pages_through_its_returns_the_newest_first(
    database_url: str,
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        auth = await merchant_auth(setup)
        claim = return_public_id(await claimed(setup, sold))
        setup.clock[0] += HOUR
        newer = return_public_id(await asked(setup, sold, number=2))
        api = setup.wired.control

        async def listed(query: dict[str, str]) -> list[str]:
            answer = await api.get(API, headers=auth, params=query)
            assert answer.status_code == 200, answer.text
            ids: list[str] = []
            for shown in answer.json()["data"]:
                ids.append(shown["id"])
            return ids

        assert await listed({}) == [newer, claim]
        assert await listed({"starting_after": newer}) == [claim]
        assert await listed({"starting_after": claim}) == []
        assert await listed({"state": "requested"}) == [claim]
        for bad in (
            {"state": "lost"},
            {"page": "2"},
            {"starting_after": "ret_x"},
            {"starting_after": f"ret_{'0' * 32}"},
        ):
            refused = await api.get(API, headers=auth, params=bad)
            assert (refused.status_code, _code(refused)) == (400, "invalid_field"), bad
        async with await connect(setup.url) as conn:
            one = await merchant_returns(
                conn, setup.shop.merchant_id, None, None, setup.clock[0], 1
            )
        assert [return_public_id(seen.id) for seen in one] == [newer]

    with_sold(database_url, depot(), body)


def test_a_page_of_returns_says_whether_there_are_more() -> None:
    assert b'"has_more":true' in return_list_out([], True)
    assert b'"has_more":false' in return_list_out([], False)


# --- the staff pages ----------------------------------------------------------------

STAFF = "http://mor/staff/returns"


async def _staff_step(
    setup: Setup, return_id: ReturnRequestId, form: dict[str, str]
) -> str:
    """What the page says of it."""
    sent = await _send(setup, f"{STAFF}/{return_public_id(return_id)}", form)
    assert sent.status_code == 303, sent.text
    answer = await _page(setup, f"http://mor{sent.headers['location']}")
    await drain(setup)
    return answer


async def _waiting(setup: Setup) -> list[ReturnRequestId]:
    async with await connect(setup.url) as conn:
        listed = await recent_returns(conn, setup.clock[0], 0)
    ids: list[ReturnRequestId] = []
    for seen in listed:
        ids.append(seen.id)
    return ids


def test_staff_judge_a_claim_the_merchant_let_pass(database_url: str) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        assert "No returns yet." in await _page(setup, STAFF)
        return_id = await claimed(setup, sold)
        address = f"{STAFF}/{return_public_id(return_id)}"
        assert await _waiting(setup) == []
        assert "Decide before that only if" in await _page(setup, address)
        setup.clock[0] += 3 * DAY
        assert await _waiting(setup) == [return_id]
        assert "the merchant did not answer in time" in await _page(setup, STAFF)
        assert "it is ours to decide" in await _page(setup, address)

        api = setup.wired.control
        evil = await api.post(address, data={"step": "approve"}, headers=CROSS_SITE)
        assert evil.status_code == 403
        for bad in ({}, {"step": "sell"}, {"step": "reject", "because": "a\x00"}):
            assert (await _send(setup, address, bad)).status_code == 400
        said = await _staff_step(setup, return_id, {"step": "reject", "because": " "})
        assert "not rejected: say why" in said
        said = await _staff_step(setup, return_id, {"step": "approve"})
        assert "the claim is approved" in said
        said = await _staff_step(setup, return_id, {"step": "approve"})
        assert "it was decided before" in said
        assert await _waiting(setup) == []
        unknown = f"{STAFF}/ret_{'0' * 32}"
        assert (await api.get(unknown)).status_code == 404
        assert (await _send(setup, unknown, {"step": "approve"})).status_code == 404

    with_sold(database_url, depot(), body)


def test_staff_reject_a_claim_whose_units_were_refunded_since(
    database_url: str,
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        return_id = await claimed(setup, sold, quantity=2)
        await made_refund(setup, sold.order_id, 2)
        await drain(setup)
        page = await _page(setup, f"{STAFF}/{return_public_id(return_id)}")
        assert "it can only be rejected" in page
        assert "Approve the claim" not in page
        said = await _staff_step(setup, return_id, {"step": "approve"})
        assert "its units were refunded already" in said
        form = {"step": "reject", "because": "you have your money"}
        assert "the claim is rejected" in await _staff_step(setup, return_id, form)

    with_sold(database_url, depot(), body)


def test_staff_refund_a_buyer_whose_label_cannot_be_booked(database_url: str) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        await carrier_leaves(setup)
        return_id = await asked(setup, sold)
        failed = await sent_parcel(setup, return_id)
        assert failed.booking_state == BookingState.LABEL_FAILED
        assert await _waiting(setup) == [return_id]
        assert await _listed_shipments(setup) == [failed.id]
        url = await _order_url(setup)
        assert "takes longer than usual" in await _page(setup, url)
        address = f"{STAFF}/{return_public_id(return_id)}"
        page = await _page(setup, address)
        assert "Book again" in page
        assert "Refund without a return" in page

        said = await _staff_step(setup, return_id, {"step": "refund"})
        assert "goes back to the buyer, who keeps the goods" in said
        assert len(await paid_back(setup)) == 1
        # Neither list holds it for a person any more.
        assert await _waiting(setup) == []
        assert await _listed_shipments(setup) == []
        shipments = (await setup.wired.control.get("http://mor/staff/shipments")).text
        assert "refunded without sending the goods back" in shipments
        assert "Book again</button>" not in shipments
        seen = await _seen(setup, return_id)
        assert seen.refund_id is not None
        assert refund_public_id(seen.refund_id) in await _page(setup, address)
        assert "Accepted. You may keep the goods." in await _page(setup, url)
        said = await _staff_step(setup, return_id, {"step": "refund"})
        assert "its buyer was refunded already" in said

    with_sold(database_url, depot(), body)


async def _listed_shipments(setup: Setup) -> list[ShipmentId]:
    """Those that wait for a person."""
    ids: list[ShipmentId] = []
    async with await connect(setup.url) as conn:
        for listed in await recent_shipments(conn, 0):
            ids.append(listed.id)
    return ids


def test_staff_open_a_return_again_that_was_sent_too_late(database_url: str) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        return_id = await asked(setup, sold)
        said = await _staff_step(setup, return_id, {"step": "reopen"})
        assert "it is not closed" in said
        setup.clock[0] += 31 * DAY
        await drain(setup)
        assert await _waiting(setup) == []
        address = f"{STAFF}/{return_public_id(return_id)}"
        assert "30 more days" in await _page(setup, address)

        await scan(setup, sold.carrier, await sent_parcel(setup, return_id), whole=True)
        assert await paid_back(setup) == []
        assert await _waiting(setup) == [return_id]
        assert "sent after it closed" in await _page(setup, STAFF)
        said = await _staff_step(setup, return_id, {"step": "reopen"})
        assert "open again until" in said
        assert len(await paid_back(setup)) == 1
        assert await _waiting(setup) == []

    with_sold(database_url, depot(), body)


def test_a_return_sent_too_late_waits_for_nobody_once_its_units_are_refunded(
    database_url: str,
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        return_id = await asked(setup, sold, quantity=2)
        setup.clock[0] += 31 * DAY
        await drain(setup)
        await scan(setup, sold.carrier, await sent_parcel(setup, return_id), whole=True)
        assert await _waiting(setup) == [return_id]
        await made_refund(setup, sold.order_id, 2)
        await drain(setup)
        assert await _waiting(setup) == []
        page = await _page(setup, f"{STAFF}/{return_public_id(return_id)}")
        assert "it is not opened again" in page
        assert "its units were refunded otherwise" in page
        said = await _staff_step(setup, return_id, {"step": "reopen"})
        assert "refunded since" in said

    with_sold(database_url, depot(), body)


def test_staff_see_a_return_the_carrier_lost_after_those_that_wait(
    database_url: str,
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        lost = await asked(setup, sold)
        parcel = await sent_parcel(setup, lost)
        await scan(setup, sold.carrier, parcel, whole=True)
        seen = await _seen(setup, lost)
        assert seen.parcel is not None
        assert seen.parcel.tracking == TrackingStatus.LOST
        assert await _waiting(setup) == [lost]
        assert "claim it from the carrier" in await _page(setup, STAFF)
        url = await _order_url(setup)
        assert "We refund you on" in await _page(setup, url)

        made = await claimed(setup, sold, number=2)
        setup.clock[0] += 3 * DAY
        assert await _waiting(setup) == [made, lost]
        shipment = f"http://mor/staff/shipments/{shipment_public_id(parcel.id)}"
        page = await _page(setup, shipment)
        assert "A buyer's return" in page
        assert "Cancelling the order" not in page
        assert return_public_id(lost) in page

    with_sold(database_url, depot("LOST 9 Depot Lane"), body)
