"""Refunds at their edges (docs/design-refunds.md §9), on a real database against the
fake PSP: a merchant asks through the API, the buyer reads the order page and the
credit note, staff try one again, and the sandbox page ends one at the PSP. Every
merchant, buyer and address here is made up."""

import asyncio
from dataclasses import dataclass, replace

import httpx2
from postgresql_kit.connection import transaction
from postgresql_kit.rows import one_value

from mor.db.connect import connect
from mor.ids import CountryCode, OrderId
from mor.merchants.records import KeyEnv
from mor.merchants.store import create_api_key, create_merchant
from mor.messaging.guard import DuplicateGuard
from mor.public_ids import order_public_id, refund_public_id
from mor.refunds.records import RefundReason, RefundState
from tests.helpers import count_rows
from tests.payments.support import (
    ACTOR,
    FAT_SALE_KEYED,
    NOW,
    Setup,
    attempts_of,
    drain,
    pay_after_a_decline,
    pay_on_page,
    release,
    with_setup,
    words,
)
from tests.refunds.support import (
    end_at_the_psp,
    made_refund,
    paid_order,
    refunds_at_the_psp,
    script_refund_fault,
    tries_seen,
)


REFUNDS = "http://mor/v1/refunds"
STAFF = "http://mor/staff/refunds"
SAME_SITE = {"origin": "http://mor"}
PENDING = replace(FAT_SALE_KEYED, refunds="pending")
UNKEYED = replace(FAT_SALE_KEYED, guard=DuplicateGuard.NONE)
COUNT = "SELECT count(*) FROM refund"


async def _auth(setup: Setup) -> dict[str, str]:
    async with await connect(setup.url) as conn, transaction(conn):
        key = await create_api_key(
            conn, setup.shop.merchant_id, KeyEnv.TEST, NOW, setup.rng
        )
    return {"authorization": f"Bearer {key.text}"}


async def _stranger(setup: Setup) -> dict[str, str]:
    async with await connect(setup.url) as conn, transaction(conn):
        other = await create_merchant(
            conn,
            "Other Shop Co.",
            "Other Shop",
            CountryCode("TH"),
            100,
            ACTOR,
            NOW,
            setup.rng,
        )
        key = await create_api_key(conn, other.id, KeyEnv.TEST, NOW, setup.rng)
    return {"authorization": f"Bearer {key.text}"}


def _body(
    order_id: OrderId, quantity: int, line: int = 0, reason: str = "withdrawal"
) -> dict[str, object]:
    return {
        "order_id": order_public_id(order_id),
        "reason": reason,
        "lines": [{"line": line, "quantity": quantity}],
    }


async def _ask(
    setup: Setup, auth: dict[str, str], body: dict[str, object], key: str
) -> httpx2.Response:
    return await setup.wired.control.post(
        REFUNDS, json=body, headers={**auth, "idempotency-key": key}
    )


async def _order_url(setup: Setup) -> str:
    async with await connect(setup.url) as conn:
        token = await one_value(conn, "SELECT buyer_token FROM order_", {}, str)
    return f"http://mor/o/{token}"


# --- the merchant's API -----------------------------------------------------------


def test_a_merchant_refunds_units_once_per_key_and_reads_what_became_of_it(
    database_url: str,
) -> None:
    async def body(setup: Setup) -> None:
        order_id = await paid_order(setup)
        auth = await _auth(setup)
        asked = await _ask(setup, auth, _body(order_id, 1), "k-1")
        assert asked.status_code == 201, asked.text
        refund = asked.json()
        assert refund["id"].startswith("ref_")
        assert refund["object"] == "refund"
        assert refund["order_id"] == order_public_id(order_id)
        assert refund["reason"] == "withdrawal"
        assert refund["state"] == "requested"
        assert refund["lines"] == [{"line": 0, "quantity": 1}]
        assert refund["credit_note_number"] is None

        await drain(setup)
        replayed = await _ask(setup, auth, _body(order_id, 1), "k-1")
        assert (replayed.status_code, replayed.content) == (201, asked.content)
        reused = await _ask(setup, auth, _body(order_id, 2), "k-1")
        assert reused.status_code == 409
        assert reused.json()["error"]["code"] == "idempotency_key_reused"
        assert await count_rows(setup.url, COUNT) == 1

        read = await setup.wired.control.get(f"{REFUNDS}/{refund['id']}", headers=auth)
        assert read.status_code == 200
        assert read.json() == refund | {
            "state": "succeeded",
            "credit_note_number": "CN-2043-000001",
        }
        rest = await _ask(setup, auth, _body(order_id, 1, reason="defective"), "k-2")
        assert rest.status_code == 201, rest.text
        order = await setup.wired.control.get(
            f"http://mor/v1/orders/{order_public_id(order_id)}", headers=auth
        )
        assert order.json()["refunds"] == [read.json(), rest.json()]
        (attempt,) = await attempts_of(setup)
        given = refund["amount"]["amount_minor"] + rest.json()["amount"]["amount_minor"]
        assert given == attempt.amount.amount_minor

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


@dataclass(frozen=True, kw_only=True)
class _Refused:
    sent: dict[str, object]
    status: int
    code: str
    param: str


def test_a_refund_refused_writes_nothing_and_leaves_its_key_free(
    database_url: str,
) -> None:
    async def body(setup: Setup) -> None:
        order_id = await paid_order(setup)
        auth = await _auth(setup)
        for refused in (
            _Refused(
                sent=_body(order_id, 1, line=1),
                status=422,
                code="unknown_line",
                param="lines",
            ),
            _Refused(
                sent=_body(order_id, 3),
                status=422,
                code="more_than_left",
                param="lines",
            ),
            _Refused(
                sent=_body(order_id, 0),
                status=400,
                code="invalid_field",
                param="lines[0].quantity",
            ),
            # What we would bear, or what waits for the label, is not for it to say.
            _Refused(
                sent=_body(order_id, 1, reason="lost"),
                status=400,
                code="invalid_field",
                param="reason",
            ),
            _Refused(
                sent=_body(order_id, 1, reason="cancelled"),
                status=400,
                code="invalid_field",
                param="reason",
            ),
            _Refused(
                sent=_body(order_id, 1) | {"order_id": "ord_none"},
                status=404,
                code="not_found",
                param="order_id",
            ),
        ):
            answer = await _ask(setup, auth, refused.sent, "k-1")
            assert answer.status_code == refused.status, answer.text
            error = answer.json()["error"]
            assert (error["code"], error["param"]) == (refused.code, refused.param)
        assert await count_rows(setup.url, COUNT) == 0
        keyless = await setup.wired.control.post(
            REFUNDS, json=_body(order_id, 1), headers=auth
        )
        assert keyless.json()["error"]["code"] == "idempotency_key_missing"
        assert (await _ask(setup, auth, _body(order_id, 1), "k-1")).status_code == 201

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


def test_a_part_is_refused_where_the_psp_gives_back_only_the_whole(
    database_url: str,
) -> None:
    async def body(setup: Setup) -> None:
        order_id = await paid_order(setup)
        auth = await _auth(setup)
        part = await _ask(setup, auth, _body(order_id, 1), "k-1")
        assert part.status_code == 422
        assert part.json()["error"]["code"] == "partial_refund_not_supported"
        assert (await _ask(setup, auth, _body(order_id, 2), "k-1")).status_code == 201

    whole_only = replace(FAT_SALE_KEYED, partial_refunds=False)
    asyncio.run(with_setup(database_url, whole_only, body))


def test_another_merchants_order_and_refund_do_not_exist_for_you(
    database_url: str,
) -> None:
    async def body(setup: Setup) -> None:
        order_id = await paid_order(setup)
        stranger = await _stranger(setup)
        asked = await _ask(setup, stranger, _body(order_id, 1), "k-1")
        assert asked.status_code == 404
        assert await count_rows(setup.url, COUNT) == 0
        made = await made_refund(setup, order_id, 1)
        address = f"{REFUNDS}/{refund_public_id(made.refund_id)}"
        hidden = await setup.wired.control.get(address, headers=stranger)
        assert hidden.status_code == 404
        assert (await setup.wired.control.get(address)).status_code == 401
        assert (await setup.wired.control.post(REFUNDS)).status_code == 401
        nonsense = await setup.wired.control.get(f"{REFUNDS}/ref_1", headers=stranger)
        assert nonsense.status_code == 404

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


# --- the buyer's pages ------------------------------------------------------------


def test_the_buyer_reads_where_the_refund_stands_and_its_credit_note(
    database_url: str,
) -> None:
    async def body(setup: Setup) -> None:
        order_id = await paid_order(setup)
        order_url = await _order_url(setup)
        api = setup.wired.control
        assert "Your refund" not in words((await api.get(order_url)).text)
        made = await made_refund(setup, order_id, 1)
        asked = words((await api.get(order_url)).text)
        assert "We are refunding" in asked and "1 × Linen shirt" in asked
        assert "View credit note" not in asked
        await drain(setup, rounds=3)
        (waiting,) = await tries_seen(setup)
        assert waiting.state == RefundState.PENDING
        assert "We are refunding" in words((await api.get(order_url)).text)
        await end_at_the_psp(setup, waiting, "succeeded")
        await drain(setup)
        paid = words((await api.get(order_url)).text)
        assert "We refunded" in paid and "View credit note CN-2043-000001" in paid
        await end_at_the_psp(setup, waiting, "failed")
        await drain(setup)
        assert "taking longer than usual" in words((await api.get(order_url)).text)

        note_url = f"{order_url}/credit-notes/CN-2043-000001"
        page = await api.get(note_url)
        assert page.status_code == 200
        assert page.headers["referrer-policy"] == "no-referrer"
        text = words(page.text)
        assert "Credit note CN-2043-000001" in text
        assert "INV-2043-000001 of" in text
        assert "Tan Mei Ling" in text and "Sold on behalf of Test Shop Co." in text
        async with await connect(setup.url) as conn:
            total = await one_value(
                conn, "SELECT total_minor FROM credit_note", {}, int
            )
        assert total == made.amount.amount_minor
        assert f"Total credited {total // 100}.{total % 100:02} SGD" in text
        pdf = await api.get(f"{note_url}.pdf")
        assert pdf.headers["content-type"] == "application/pdf"
        assert pdf.content.startswith(b"%PDF-")
        assert 'filename="CN-2043-000001.pdf"' in pdf.headers["content-disposition"]

        for elsewhere in (
            f"{order_url}/credit-notes/CN-2043-000002",
            f"{order_url}/credit-notes/CN-2043-000002.pdf",
            "http://mor/o/no-such/credit-notes/CN-2043-000001",
        ):
            missing = await api.get(elsewhere)
            assert missing.status_code == 404
            assert missing.headers["referrer-policy"] == "no-referrer"

    asyncio.run(with_setup(database_url, PENDING, body))


# --- the staff pages --------------------------------------------------------------


def test_staff_see_what_waits_first_and_try_a_lost_refund_again_once(
    database_url: str,
) -> None:
    async def body(setup: Setup) -> None:
        api = setup.wired.control
        order_id = await paid_order(setup)
        paid = await made_refund(setup, order_id, 1)
        await drain(setup)
        await script_refund_fault(setup, "fail_500")
        lost = await made_refund(setup, order_id, 1, RefundReason.LOST)
        await drain(setup)
        listing = words((await api.get(STAFF)).text)
        lost_name = refund_public_id(lost.refund_id)
        assert listing.index(lost_name) < listing.index(
            refund_public_id(paid.refund_id)
        )
        calm = await api.get(f"{STAFF}/{refund_public_id(paid.refund_id)}")
        assert "Try again" not in calm.text

        address = f"{STAFF}/{lost_name}"
        page = words((await api.get(address)).text)
        assert "needs person" in page and str(lost.refund_id) in page
        assert "it may have paid already" in page

        send = f"{address}/again"
        evil = await api.post(
            send, data={"seen": "1"}, headers={"origin": "http://evil"}
        )
        assert evil.status_code == 403
        for bad in ({}, {"seen": "x"}):
            assert (
                await api.post(send, data=bad, headers=SAME_SITE)
            ).status_code == 400
        first = await api.post(send, data={"seen": "1"}, headers=SAME_SITE)
        assert "try+2+is+on+its+way" in first.headers["location"]
        twice = await api.post(send, data={"seen": "1"}, headers=SAME_SITE)
        assert "it+is+requested" in twice.headers["location"]
        # The second try is lost as well: the form of the first asks for no third.
        await script_refund_fault(setup, "fail_500")
        await drain(setup)
        stale = await api.post(send, data={"seen": "1"}, headers=SAME_SITE)
        assert "try+2+was+made+since" in stale.headers["location"]
        assert (await tries_seen(setup))[-1].state == RefundState.NEEDS_PERSON
        assert await count_rows(setup.url, "SELECT count(*) FROM refund_request") == 3
        assert await refunds_at_the_psp(setup) == 1

        for unknown in ("ref_1", f"ref_{'0' * 32}"):
            assert (await api.get(f"{STAFF}/{unknown}")).status_code == 404
            gone = await api.post(
                f"{STAFF}/{unknown}/again", data={"seen": "1"}, headers=SAME_SITE
            )
            assert gone.status_code == 404

    asyncio.run(with_setup(database_url, UNKEYED, body))


def test_staff_see_a_second_capture_s_refund_without_an_order(
    database_url: str,
) -> None:
    async def body(setup: Setup) -> None:
        await pay_on_page(setup)
        await drain(setup)
        await release(setup, (await attempts_of(setup))[-1], "declined")
        await drain(setup)
        await pay_after_a_decline(setup)
        async with await connect(setup.url) as conn:
            hex_id = await one_value(
                conn, "SELECT replace(id::text, '-', '') FROM refund", {}, str
            )
        listing = words((await setup.wired.control.get(STAFF)).text)
        assert "none, a second capture" in listing
        page = words((await setup.wired.control.get(f"{STAFF}/ref_{hex_id}")).text)
        assert "The whole payment, which made no order." in page

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


# --- the sandbox page -------------------------------------------------------------


def test_the_sandbox_page_ends_a_refund_as_the_buyers_bank_would(
    database_url: str,
) -> None:
    async def body(setup: Setup) -> None:
        api = setup.wired.control
        order_id = await paid_order(setup)
        await made_refund(setup, order_id, 1)
        await drain(setup, rounds=3)
        (waiting,) = await tries_seen(setup)
        form = {
            "account_id": str(setup.shop.account.id),
            "provider_refund_id": str(waiting.provider_refund_id),
            "outcome": "succeeded",
        }
        assert (
            f"pay {waiting.provider_refund_id}"
            in (await api.get("http://mor/_fake/")).text
        )
        send = "http://mor/_fake/sandbox/refund"
        assert (await api.post(send, data=form)).status_code == 403
        wrong = form | {"outcome": "pending"}
        assert (await api.post(send, data=wrong, headers=SAME_SITE)).status_code == 400
        for outcome, state in (
            ("succeeded", RefundState.SUCCEEDED),
            ("failed", RefundState.FAILED),
        ):
            ended = await api.post(
                send, data=form | {"outcome": outcome}, headers=SAME_SITE
            )
            assert "answered+200" in ended.headers["location"]
            await drain(setup)
            assert (await tries_seen(setup))[0].state == state

    asyncio.run(with_setup(database_url, PENDING, body))
