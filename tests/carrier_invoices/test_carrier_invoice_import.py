"""Importing a carrier's invoices through the staff page
(docs/design-carrier-invoices.md §3, §4): a file is uploaded, the worker reads
it, and the rows, the ledger and the page come out."""

import asyncio
import random
from dataclasses import replace
from datetime import UTC, date, datetime
from fractions import Fraction

import pytest
from postgresql_kit.connection import transaction
from postgresql_kit.rows import one_value

from mor.audit import Actor, ActorKind
from mor.carrier_invoices.inbound import decode_inbox, read_invoice, store_inbox
from mor.carriers.dev_client import decode_invoices
from mor.carriers.port import CarrierInvoice
from mor.db.connect import connect
from mor.dev_vendors.carrier_invoices import FakeInvoice, invoice_file
from mor.ids import ActorId, CarrierInvoiceNo
from mor.messaging.facts import CarrierInvoiceInboxStoredV1
from mor.messaging.routing import ConsumerName
from mor.money.currency import Currency
from mor.vendor_failures import UndecodableBody
from mor.vendor_inbox import Stored, UndecodableKind
from tests.carrier_invoices.support import (
    NOW,
    PAGE,
    SAME_SITE,
    Desk,
    book_label,
    cut,
    fake_charge,
    fake_invoice,
    fake_line,
    one_file,
    owed,
    redirect_note,
    take,
    upload,
    with_desk,
    work,
)
from tests.flow.payment_checks import handled_locally, meet_again
from tests.helpers import count_rows
from tests.payments.support import words
from tests.races import Race, new_race, run_race, turns_from, waited_at_a_lock
from tests.undecodable import assert_failed_undecodable, rows_written


UPLOADER = Actor(ActorKind.STAFF, ActorId("test"))


def _decoded(body: bytes) -> CarrierInvoice:
    bills = decode_invoices(body)
    assert not isinstance(bills, UndecodableBody), bills
    (bill,) = bills
    return bill


async def _stored(desk: Desk, number: str) -> CarrierInvoice:
    async with await connect(desk.url) as conn:
        found = await read_invoice(conn, desk.account_id, CarrierInvoiceNo(number))
    return found.bill


async def _page(desk: Desk) -> str:
    shown = await desk.wired.control.get(PAGE)
    assert shown.status_code == 200
    return words(shown.text)


async def _entries(desk: Desk) -> int:
    return await count_rows(desk.url, "SELECT count(*) FROM journal_entry")


async def _invoices(desk: Desk) -> int:
    return await count_rows(desk.url, "SELECT count(*) FROM carrier_invoice")


async def _conflicts(desk: Desk) -> int:
    return await count_rows(desk.url, "SELECT count(*) FROM carrier_invoice_conflict")


async def _line_facts(desk: Desk) -> int:
    return await count_rows(
        desk.url,
        "SELECT count(*) FROM outbox"
        " WHERE message_type = 'carrier_invoice_line_received'",
    )


def test_an_uploaded_invoice_is_stored_whole_and_booked_as_owed(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(desk: Desk) -> None:
        await book_label(desk)
        await book_label(desk, "dap")
        transport, customs = await cut(desk)
        sent = await upload(desk, transport)
        assert "stored: 1 invoice" in redirect_note(sent)
        await work(desk)
        # 605,000 of carriage a parcel, and 432,000 for paying the duties of one.
        assert await owed(desk) == 2 * 605_000 + 432_000
        await take(desk, customs)
        assert await _line_facts(desk) == 3
        # Duty is 48,808.50, a half dong rounded to the even one and kept.
        customs_bill = _decoded(customs)
        assert customs_bill.lines[0].charges[0].exact == Fraction(97_617, 2)
        for file in (transport, customs):
            bill = _decoded(file)
            assert await _stored(desk, bill.vendor_invoice_no) == bill
        async with await connect(desk.url) as conn:
            effective_at = await one_value(
                conn,
                "SELECT DISTINCT effective_at FROM journal_entry",
                {},
                datetime,
            )
            uploaded_by = await one_value(
                conn,
                "SELECT DISTINCT actor_id FROM carrier_invoice_inbox",
                {},
                str,
            )
        assert effective_at == datetime(2027, 1, 5, tzinfo=UTC)
        assert uploaded_by == "dev"
        text = await _page(desk)
        assert customs_bill.vendor_invoice_no in text
        assert "1,642,000 VND 1,642,000 VND on 2 agrees" in text

    asyncio.run(with_desk(database_url, body, rng))


def test_an_invoice_that_comes_again_adds_nothing(
    database_url: str, rng: random.Random
) -> None:
    async def body(desk: Desk) -> None:
        first = fake_invoice("IN1", fake_line("FK1", fake_charge("FF", 5_000)))
        second = fake_invoice("IN2", fake_line("FK2", fake_charge("FF", 7_000)))
        await take(desk, invoice_file(first))
        again = await upload(desk, invoice_file(first))
        assert "uploaded before" in redirect_note(again)
        # Another file that holds it too, beside a new one.
        await take(desk, one_file([second, first]))
        await take(desk, invoice_file(second))
        assert await owed(desk) == 120
        assert await _invoices(desk) == 2
        assert await _line_facts(desk) == 2
        assert await _conflicts(desk) == 0

    asyncio.run(with_desk(database_url, body, rng))


BILL = fake_invoice(
    "IN1",
    fake_line(
        "FK1", fake_charge("Weight Charge", 60_000), fake_charge("FF", 9_050, 50)
    ),
    fake_line("FK2", fake_charge("Weight Charge", 60_000)),
)
FIRST, SECOND = BILL.lines
FREIGHT, FUEL = FIRST.charges


def _first_line(**changes: str | int | None) -> FakeInvoice:
    changed = replace(FIRST, **changes)
    return replace(BILL, lines=(changed, SECOND))


def _fuel(**changes: str | int) -> FakeInvoice:
    changed = replace(FUEL, **changes)
    return replace(BILL, lines=(replace(FIRST, charges=(FREIGHT, changed)), SECOND))


@pytest.mark.parametrize(
    ("changed", "differs"),
    [
        (replace(BILL, currency="SGD"), "the currency, the total, line 1, line 2"),
        (replace(BILL, total_hundredths=129_101), "the total"),
        (replace(BILL, invoiced_on=date(2027, 1, 6)), "the invoice date"),
        (replace(BILL, due_on=date(2027, 2, 5)), "the due date"),
        (replace(BILL, original_number="IN0"), "the invoice it corrects"),
        (replace(BILL, lines=(FIRST,)), "the number of lines (2, now 1)"),
        (_first_line(tracking_number="FK3"), "line 1"),
        (_first_line(tracking_number=None), "line 1"),
        (_first_line(measured_weight_g=1_600), "line 1"),
        (_first_line(service="FAKE-ECONOMY"), "line 1"),
        (replace(BILL, lines=(replace(FIRST, charges=(FREIGHT,)), SECOND)), "line 1"),
        (_fuel(code="SD"), "line 1"),
        (_fuel(name="FUEL"), "line 1"),
        (_fuel(net_hundredths=9_051), "line 1"),  # both are 91 dong
        (_fuel(net_hundredths=9_000, tax_hundredths=100), "line 1"),
    ],
)
def test_an_old_number_with_other_content_is_shown_and_books_nothing(
    database_url: str, changed: FakeInvoice, differs: str, rng: random.Random
) -> None:
    async def body(desk: Desk) -> None:
        await take(desk, invoice_file(BILL))
        before = await owed(desk)
        await take(desk, invoice_file(changed))
        assert await owed(desk) == before
        assert await _entries(desk) == await _invoices(desk) == 1
        assert await _stored(desk, "IN1") == _decoded(invoice_file(BILL))
        assert await _conflicts(desk) == 1
        assert f"IN1 {differs} 05-Jan-2027" in await _page(desk)

    asyncio.run(with_desk(database_url, body, rng))


def test_a_file_read_again_records_its_conflict_once(
    database_url: str, rng: random.Random
) -> None:
    async def body(desk: Desk) -> None:
        await take(desk, invoice_file(BILL))
        await take(desk, invoice_file(_fuel(code="SD")))
        async with await connect(desk.url) as conn:
            handled = await handled_locally(conn)
        for delivery in handled:
            if delivery.consumer == ConsumerName.CARRIER_INVOICE_DECODE:
                await meet_again(delivery, NOW, rng)
        assert await _conflicts(desk) == 1
        assert await _entries(desk) == await _invoices(desk) == 1

    asyncio.run(with_desk(database_url, body, rng))


def test_a_total_that_is_not_the_sum_of_its_lines_is_shown(
    database_url: str, rng: random.Random
) -> None:
    async def body(desk: Desk) -> None:
        await book_label(desk, "dap")
        (file,) = await cut(desk, "wrong_total")
        await take(desk, file)
        # The lines are booked, as they say what is owed for what.
        assert await owed(desk) == 605_000
        assert "605,000 VND 605,000 VND on 1 off by 100 VND" in await _page(desk)

    asyncio.run(with_desk(database_url, body, rng))


def test_a_gap_finer_than_our_unit_is_shown_exactly(
    database_url: str, rng: random.Random
) -> None:
    async def body(desk: Desk) -> None:
        await take(desk, invoice_file(replace(BILL, total_hundredths=129_050)))
        assert "off by -1/2 VND minor" in await _page(desk)

    asyncio.run(with_desk(database_url, body, rng))


def test_a_gap_beyond_a_bigint_is_shown(database_url: str, rng: random.Random) -> None:
    """The total and the lines each fit; their difference does not."""

    async def body(desk: Desk) -> None:
        line = fake_line("FK1", fake_charge("FF", 10**17 - 1))
        bill = replace(
            fake_invoice("IN1", *([line] * 92)),
            currency="SGD",
            total_hundredths=1 - 10**17,
        )
        await take(desk, invoice_file(bill))
        assert "off by -9299999999999999907 SGD minor" in await _page(desk)

    asyncio.run(with_desk(database_url, body, rng))


def test_a_credit_note_takes_back_what_we_owed(
    database_url: str, rng: random.Random
) -> None:
    async def body(desk: Desk) -> None:
        await book_label(desk, "dap")
        (first,) = await cut(desk)
        await take(desk, first)
        (credit,) = await cut(desk, "credit_note")
        await take(desk, credit)
        assert await owed(desk) == 0
        assert await _entries(desk) == 2
        bill = _decoded(credit)
        assert bill.original_invoice_no == _decoded(first).vendor_invoice_no
        assert await _stored(desk, bill.vendor_invoice_no) == bill
        assert "-605,000 VND -605,000 VND on 1 agrees" in await _page(desk)

    asyncio.run(with_desk(database_url, body, rng))


def test_an_invoice_that_comes_to_nothing_is_kept_and_books_nothing(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(desk: Desk) -> None:
        bill = fake_invoice(
            "IN1",
            fake_line("FK1", fake_charge("FF", 5_000)),
            fake_line("FK1", fake_charge("FF", -5_000)),
            fake_line("FK2"),
        )
        await take(desk, invoice_file(bill))
        assert await _line_facts(desk) == 3
        assert await _entries(desk) == 0
        assert await _stored(desk, "IN1") == _decoded(invoice_file(bill))

    asyncio.run(with_desk(database_url, body, rng))


def test_an_exact_amount_beyond_a_bigint_is_kept(
    database_url: str, rng: random.Random
) -> None:
    async def body(desk: Desk) -> None:
        bill = fake_invoice("IN1", fake_line("FK1", fake_charge("FF", 10**16)))
        amount = b"100000000000000.00"
        file = invoice_file(bill)
        assert amount in file
        file = file.replace(amount, b"100000000000000.000001")
        await take(desk, file)
        assert _decoded(file).stated_total.numerator > 2**63
        assert await _stored(desk, "IN1") == _decoded(file)
        assert await owed(desk) == 10**14

    asyncio.run(with_desk(database_url, body, rng))


def test_invoices_in_two_currencies_are_owed_apart(
    database_url: str, rng: random.Random
) -> None:
    async def body(desk: Desk) -> None:
        in_dong = fake_invoice("IN1", fake_line("FK1", fake_charge("FF", 5_000)))
        in_dollars = replace(
            fake_invoice("IN2", fake_line("FK2", fake_charge("FF", 700))),
            currency="SGD",
        )
        await take(desk, one_file([in_dong, in_dollars]))
        assert await owed(desk) == 50
        assert await owed(desk, Currency.SGD) == 700

    asyncio.run(with_desk(database_url, body, rng))


def test_a_file_we_cannot_read_is_refused_and_nothing_is_stored(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(desk: Desk) -> None:
        good = invoice_file(BILL)
        for file in (b"", b"%PDF-1.7", good.replace(b",VND,", b",XXX,", 1)):
            refused = await upload(desk, file)
            assert refused.status_code == 400
            assert 'role="alert"' in refused.text
            assert "Not stored: we cannot read this file" in words(refused.text)
        assert (
            await count_rows(desk.url, "SELECT count(*) FROM carrier_invoice_inbox")
            == 0
        )

    asyncio.run(with_desk(database_url, body, rng))


def test_an_upload_that_is_not_one_is_refused(
    database_url: str, rng: random.Random
) -> None:
    async def body(desk: Desk) -> None:
        post = desk.wired.control.post
        account = {"account": str(desk.account_id)}
        file = {"file": ("invoice.csv", invoice_file(BILL), "text/csv")}
        elsewhere = await post(
            PAGE, data=account, files=file, headers={"origin": "http://evil"}
        )
        assert elsewhere.status_code == 403
        large = await upload(desk, b"x" * 1024 * 1024)
        assert large.status_code == 413
        assert "larger than 1 MB" in words(large.text)
        for answer in (
            await post(PAGE, data=account, headers=SAME_SITE),
            await post(PAGE, files=file, headers=SAME_SITE),
            await post(PAGE, data={"account": "acct"}, files=file, headers=SAME_SITE),
            await post(
                PAGE, data=account | {"more": "1"}, files=file, headers=SAME_SITE
            ),
            await post(
                PAGE,
                content=b"--x\r\nnot a form",
                headers=SAME_SITE | {"content-type": "multipart/form-data; boundary=x"},
            ),
        ):
            assert answer.status_code == 400, answer.text
        unknown = await post(
            PAGE,
            data={"account": "01890000-0000-7000-8000-000000000000"},
            files=file,
            headers=SAME_SITE,
        )
        assert unknown.status_code == 404
        assert (
            await count_rows(desk.url, "SELECT count(*) FROM carrier_invoice_inbox")
            == 0
        )

    asyncio.run(with_desk(database_url, body, rng))


def test_a_stored_file_we_can_no_longer_read_fails_its_delivery(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(desk: Desk) -> None:
        async with await connect(desk.url) as conn, transaction(conn):
            stored = await store_inbox(
                conn, desk.account_id, b"not a file", UPLOADER, NOW, desk.rng
            )
        assert isinstance(stored, Stored)
        await work(desk)
        decoder = ConsumerName.CARRIER_INVOICE_DECODE
        await assert_failed_undecodable(
            desk.url, decoder, UndecodableKind.CARRIER_INVOICES, stored.inbox_id
        )
        assert await rows_written(desk.url, decoder) == 0

    asyncio.run(with_desk(database_url, body, rng))


async def _decode(
    desk: Desk, race: Race, fact: CarrierInvoiceInboxStoredV1, rng: random.Random
) -> None:
    async with (
        await connect(desk.url, open_connection=race.open_connection) as conn,
        transaction(conn),
    ):
        await decode_inbox(conn, fact, NOW, rng)


def test_two_files_with_the_same_invoices_read_at_once_book_each_once(
    database_url: str, rng: random.Random
) -> None:
    """Each file has the two in another order. A deadlock fails the race."""

    async def body(desk: Desk) -> None:
        waited = 0
        for number in range(8):
            one = fake_invoice(
                f"IN{number}-1", fake_line("FK1", fake_charge("FF", 5_000))
            )
            two = fake_invoice(
                f"IN{number}-2", fake_line("FK2", fake_charge("FF", 7_000))
            )
            facts: list[CarrierInvoiceInboxStoredV1] = []
            async with await connect(desk.url) as conn, transaction(conn):
                for bills in ([one, two], [two, one]):
                    stored = await store_inbox(
                        conn, desk.account_id, one_file(bills), UPLOADER, NOW, rng
                    )
                    assert isinstance(stored, Stored)
                    facts.append(
                        CarrierInvoiceInboxStoredV1(
                            carrier_account_id=desk.account_id,
                            inbox_id=stored.inbox_id,
                        )
                    )
            race = new_race(turns_from(rng))

            await run_race(
                desk.url, race, [_decode(desk, race, fact, rng) for fact in facts]
            )
            waited += waited_at_a_lock(race)
            assert await owed(desk) == 120 * (number + 1)
            assert await _invoices(desk) == 2 * (number + 1)
        assert await _conflicts(desk) == 0
        assert waited > 0, "the two never met"

    asyncio.run(with_desk(database_url, body, rng))
