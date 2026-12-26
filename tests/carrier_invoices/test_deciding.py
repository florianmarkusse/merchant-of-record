"""Who bears a carrier's difference (docs/design-carrier-invoices.md §6), through
the staff pages: a parcel is billed above and below what its buyer paid, a person
decides, decides again, links a line that names nobody's label or takes it as ours,
and the ledger comes out."""

import asyncio
import re
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from fractions import Fraction
from urllib.parse import parse_qs, urlsplit

import httpx2
from postgresql_kit.connection import transaction
from postgresql_kit.rows import fetch_all, one_value

from mor.carrier_invoices.decisions import (
    Decided,
    DecidedSmall,
    NotDecided,
    Verdict,
    decide,
    decide_small,
)
from mor.carrier_invoices.matching import (
    LineLinked,
    LineTaken,
    NotTaken,
    link_line,
    match_shipment,
    take_line,
)
from mor.carrier_invoices.records import VarianceBearer, VarianceCause
from mor.carriers.port import ChargeGroup
from mor.carriers.records import CarrierTrackingMode
from mor.db.connect import Connection, connect
from mor.dev_vendors.carrier_invoices import FakeLine, invoice_file
from mor.ids import (
    CarrierInvoiceId,
    CarrierInvoiceLineId,
    ExportDeclarationNo,
    TrackingNumber,
    VarianceCaseId,
)
from mor.ledger.account import AccountKind
from mor.messaging.guard import DuplicateGuard
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.public_ids import shipment_public_id
from mor.shipments.records import BookingState, Shipment
from mor.shipments.store import lock_shipment, set_booking
from mor.web.staff_carrier_forms import INVOICES
from tests.carrier_invoices.support import (
    SAME_SITE,
    At,
    Desk,
    balances,
    desk_at,
    fake_charge,
    fake_invoice,
    fake_line,
    take,
)
from tests.helpers import count_rows
from tests.payments.support import (
    ACTOR,
    FAT_SALE_KEYED,
    Setup,
    approve_at_the_psp,
    drain,
    drain_all_but_invoices,
    with_setup,
    words,
)
from tests.races import second_waits
from tests.shipments.support import (
    fault,
    labelled_shipment,
    make_carrier,
    shipment_of_session,
)


# The set's rates, chained: dong per Singapore dollar. An order below the tax limit
# is sent by the economy card, priced in dong.
VND_PER_SGD = Fraction("1.1165") * 25_600 / Fraction("1.4309")
ECONOMY_VND = 150_000
VARIANCE = At(AccountKind.CARRIER_VARIANCE, Currency.VND)
SUSPENSE = At(AccountKind.CARRIER_SUSPENSE, Currency.VND)
MERCHANT = At(AccountKind.MERCHANT_PAYABLE, Currency.SGD)
CASES = "http://mor/staff/carrier-differences"
OURS = Verdict(VarianceBearer.OURS, VarianceCause.OUR_RATE_TABLE, "")
MERCHANTS = Verdict(VarianceBearer.MERCHANT, VarianceCause.MERCHANT_WEIGHT, "")


type _Step = Callable[[Connection, str], Awaitable[object]]


def _cents(vnd: int) -> int:
    return round(vnd / VND_PER_SGD * 100)


async def _bill(desk: Desk, number: str, *lines: FakeLine) -> None:
    await take(desk, invoice_file(fake_invoice(number, *lines)))


def _freight(tracking_number: str | None, vnd: int) -> FakeLine:
    return fake_line(tracking_number, fake_charge("FF", vnd * 100))


@dataclass(frozen=True)
class _Row:
    id: VarianceCaseId


async def _case_of(desk: Desk, number: str) -> VarianceCaseId:
    """The one case of an invoice."""
    async with await connect(desk.url) as conn:
        (row,) = await fetch_all(
            conn,
            """
            SELECT v.id FROM variance_case v
            JOIN carrier_invoice_line l ON l.id = v.line_id
            JOIN carrier_invoice i ON i.id = l.invoice_id
            WHERE i.vendor_invoice_no = %(number)s
            ORDER BY v.id, l.id, i.id
            """,
            {"number": number},
            _Row,
        )
    return row.id


async def _invoice_of(desk: Desk, number: str) -> CarrierInvoiceId:
    async with await connect(desk.url) as conn:
        return CarrierInvoiceId(
            await one_value(
                conn,
                "SELECT id FROM carrier_invoice WHERE vendor_invoice_no = %(number)s",
                {"number": number},
                uuid.UUID,
            )
        )


async def _line_of(desk: Desk, number: str) -> CarrierInvoiceLineId:
    """The one line of an invoice."""
    async with await connect(desk.url) as conn:
        return CarrierInvoiceLineId(
            await one_value(
                conn,
                "SELECT l.id FROM carrier_invoice_line l"
                " JOIN carrier_invoice i ON i.id = l.invoice_id"
                " WHERE i.vendor_invoice_no = %(number)s",
                {"number": number},
                uuid.UUID,
            )
        )


def _note(answer: httpx2.Response) -> str:
    assert answer.status_code == 303, answer.text
    return parse_qs(urlsplit(answer.headers["location"]).query)["note"][0]


async def _decide(
    desk: Desk, case_id: VarianceCaseId, number: int, verdict: Verdict
) -> str:
    """The page's note on it."""
    return _note(
        await desk.wired.control.post(
            f"{CASES}/{case_id}",
            data={
                "number": str(number),
                "bearer": verdict.bearer.value,
                "cause": verdict.cause.value,
                "note": verdict.note,
            },
            headers=SAME_SITE,
        )
    )


async def _on_line(desk: Desk, number: str, step: str, form: Mapping[str, str]) -> str:
    invoice_id = await _invoice_of(desk, number)
    line_id = await _line_of(desk, number)
    return _note(
        await desk.wired.control.post(
            f"http://mor/staff/carrier-invoices/{invoice_id}/lines/{line_id}/{step}",
            data=form,
            headers=SAME_SITE,
        )
    )


async def _page(desk: Desk, address: str) -> str:
    answer = await desk.wired.control.get(address)
    assert answer.status_code == 200, answer.text
    return words(answer.text)


@dataclass(frozen=True)
class _Parcel:
    desk: Desk
    tracking_number: str


async def _paid_parcel(setup: Setup) -> _Parcel:
    desk = desk_at(setup, await make_carrier(setup, CarrierTrackingMode.POLL))
    tracking_number = (await labelled_shipment(setup)).tracking_number
    assert tracking_number is not None
    return _Parcel(desk, tracking_number)


@dataclass(frozen=True)
class _Unanswered:
    desk: Desk
    shipment: Shipment


async def _booking_unanswered(setup: Setup) -> _Unanswered:
    """The carrier's answer to our booking is lost: a label may exist."""
    desk = desk_at(setup, await make_carrier(setup, CarrierTrackingMode.POLL))
    await fault(setup, "timeout_after_work")
    await approve_at_the_psp(setup)
    await drain_all_but_invoices(setup)
    shipment = await shipment_of_session(setup)
    assert shipment.booking_state == BookingState.BOOKING
    return _Unanswered(desk, shipment)


def test_a_decision_changed_twice_books_only_the_one_in_force(
    database_url: str,
) -> None:
    async def body(setup: Setup) -> None:
        parcel = await _paid_parcel(setup)
        desk, tracking_number = parcel.desk, parcel.tracking_number
        await _bill(desk, "IN1", _freight(tracking_number, 1_000_000))
        case_id = await _case_of(desk, "IN1")
        undecided = await balances(desk)
        difference = 1_000_000 - ECONOMY_VND
        assert undecided[VARIANCE] == difference
        charged = _cents(difference)

        assert "charged" in await _decide(desk, case_id, 1, MERCHANTS)
        borne = await balances(desk)
        assert VARIANCE not in borne
        assert borne[MERCHANT] == undecided[MERCHANT] + charged
        fx = At(AccountKind.FX_POSITION, Currency.VND)
        assert borne[fx] == undecided[fx] + difference
        assert "charged" in await _page(desk, f"{CASES}/{case_id}")

        assert await _decide(desk, case_id, 2, OURS) == "decided: ours"
        assert await balances(desk) == undecided
        assert "charged" in await _decide(desk, case_id, 3, MERCHANTS)
        assert await balances(desk) == borne
        # Each decision stays, and each entry with its reverse.
        assert await count_rows(desk.url, "SELECT count(*) FROM variance_decision") == 3
        entries = await count_rows(
            desk.url,
            "SELECT count(*) FROM journal_entry"
            " WHERE idempotency_key LIKE 'variance:%%'",
        )
        assert entries == 3

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


def test_a_merchant_priced_in_the_carriers_currency_bears_what_was_billed(
    database_url: str,
) -> None:
    async def body(setup: Setup) -> None:
        parcel = await _paid_parcel(setup)
        desk, tracking_number = parcel.desk, parcel.tracking_number
        await _bill(desk, "IN1", _freight(tracking_number, 1_000_000))
        before = await balances(desk)
        await _decide(desk, await _case_of(desk, "IN1"), 1, MERCHANTS)
        after = await balances(desk)
        payable = At(AccountKind.MERCHANT_PAYABLE, Currency.VND)
        assert after[payable] == before[payable] + 1_000_000 - ECONOMY_VND
        for currency in (Currency.VND, Currency.SGD):
            fx = At(AccountKind.FX_POSITION, currency)
            assert after[fx] == before[fx]

    price = Money(400_000, Currency.VND)
    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, price=price))


def test_a_credit_gives_the_merchant_back_at_most_what_it_was_charged(
    database_url: str,
) -> None:
    async def body(setup: Setup) -> None:
        parcel = await _paid_parcel(setup)
        desk, tracking_number = parcel.desk, parcel.tracking_number
        await _bill(desk, "IN1", _freight(tracking_number, 1_000_000))
        await _bill(desk, "IN2", _freight(tracking_number, -1_000_000))
        bill, credit = await _case_of(desk, "IN1"), await _case_of(desk, "IN2")
        before = await balances(desk)

        assert "nothing to give back" in await _page(desk, f"{CASES}/{credit}")
        assert "nothing to give back" in await _decide(desk, credit, 1, MERCHANTS)
        assert await balances(desk) == before

        await _decide(desk, bill, 1, MERCHANTS)
        assert "all it was charged" in await _page(desk, f"{CASES}/{credit}")
        assert "given back" in await _decide(desk, credit, 1, MERCHANTS)
        after = await balances(desk)
        assert after[MERCHANT] == before[MERCHANT]
        # What the merchant was not given back stays ours.
        assert abs(after[VARIANCE] - before[VARIANCE]) <= 200

        # The charge the credit rests on stays until the credit is decided again.
        assert "decide that credit again first" in await _page(desk, f"{CASES}/{bill}")
        refused = await _decide(desk, bill, 2, OURS)
        assert "decide that credit again first" in refused
        assert await balances(desk) == after
        assert await _decide(desk, credit, 2, OURS) == "decided: ours"
        assert await _decide(desk, bill, 2, OURS) == "decided: ours"
        assert await balances(desk) == before

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


def test_a_decision_that_cannot_be_is_refused_and_books_nothing(
    database_url: str,
) -> None:
    async def body(setup: Setup) -> None:
        parcel = await _paid_parcel(setup)
        desk, tracking_number = parcel.desk, parcel.tracking_number
        await _bill(desk, "IN1", _freight(tracking_number, 1_000_000))
        # One dong too much is no cent.
        await _bill(desk, "IN2", _freight(tracking_number, 1))
        case_id = await _case_of(desk, "IN1")
        before = await balances(desk)
        for verdict, why in (
            (
                Verdict(VarianceBearer.MERCHANT, VarianceCause.CARRIER_ERROR, "x"),
                "only what its own data caused",
            ),
            (Verdict(VarianceBearer.OURS, VarianceCause.OTHER, " "), "write what"),
        ):
            assert why in await _decide(desk, case_id, 1, verdict)
        assert "no amount" in await _decide(
            desk, await _case_of(desk, "IN2"), 1, MERCHANTS
        )
        assert await balances(desk) == before
        assert await _decide(desk, case_id, 1, OURS) == "decided: ours"
        # The same form again, and one from a page read before.
        for verdict in (OURS, MERCHANTS):
            assert "decided meanwhile" in await _decide(desk, case_id, 1, verdict)
        assert await balances(desk) == before
        foreign = await desk.wired.control.post(
            f"{CASES}/{case_id}", data={}, headers={"origin": "http://evil.example"}
        )
        assert foreign.status_code == 403

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


def test_two_people_deciding_one_case_make_one_decision(database_url: str) -> None:
    async def body(setup: Setup) -> None:
        parcel = await _paid_parcel(setup)
        desk, tracking_number = parcel.desk, parcel.tracking_number
        shipment = await shipment_of_session(setup)
        now, rng = desk.clock[0], desk.rng

        async def one(conn: Connection, number: str) -> object:
            case_id = await _case_of(desk, number)
            locked = await lock_shipment(conn, shipment.id)
            return await decide(conn, locked, case_id, 1, MERCHANTS, ACTOR, now, rng)

        async def all_small(conn: Connection, number: str) -> object:
            return await decide_small(
                conn,
                await _invoice_of(desk, number),
                ChargeGroup.CARRIAGE,
                10**9,
                VarianceCause.OUR_RATE_TABLE,
                "",
                ACTOR,
                now,
            )

        async def race(number: str, first_step: _Step, second_step: _Step) -> None:
            await _bill(desk, number, _freight(tracking_number, 1_000_000))
            results: list[object] = []

            async def first(conn: Connection) -> None:
                results.append(await first_step(conn, number))

            async def second(conn: Connection) -> None:
                results.append(await second_step(conn, number))

            await second_waits(desk.url, first, second)
            made, late = results
            assert isinstance(made, Decided) or made == DecidedSmall(1)
            assert late in (NotDecided("decided_meanwhile"), DecidedSmall(0))

        await race("IN1", one, one)
        await race("IN2", all_small, one)
        await race("IN3", one, all_small)
        assert await count_rows(desk.url, "SELECT count(*) FROM variance_decision") == 3
        entries = await count_rows(
            desk.url,
            "SELECT count(*) FROM journal_entry"
            " WHERE idempotency_key LIKE 'variance:%%'",
        )
        assert entries == 2

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


def test_the_small_ones_of_an_invoice_and_group_are_taken_together(
    database_url: str,
) -> None:
    async def body(setup: Setup) -> None:
        parcel = await _paid_parcel(setup)
        desk, tracking_number = parcel.desk, parcel.tracking_number
        await _bill(
            desk,
            "IN1",
            _freight(tracking_number, ECONOMY_VND + 500),
            _freight(tracking_number, -500),
            _freight(tracking_number, 501),
            fake_line(tracking_number, fake_charge("ZQ", 100)),
        )
        await _bill(desk, "IN2", _freight(tracking_number, 10))
        before = await balances(desk)
        of = f"{await _invoice_of(desk, 'IN1')}:carriage"

        async def small(up_to: str, cause: str = "our_rate_table") -> str:
            return _note(
                await desk.wired.control.post(
                    f"{CASES}/small",
                    data={"of": of, "up_to": up_to, "cause": cause},
                    headers=SAME_SITE,
                )
            )

        for text in ("", "-1", "0", "1.5", "much"):
            assert "give an amount in VND" in await small(text)
        assert "write what" in await small("500", "other")
        assert await small("500") == "2 taken as ours"
        assert await small("500") == "0 taken as ours"
        assert await balances(desk) == before
        listed = await _page(desk, CASES)
        assert "501 VND" in listed and "10 VND" in listed
        assert "500 VND" not in listed

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


def test_a_linked_line_clears_what_we_held(database_url: str) -> None:
    async def body(setup: Setup) -> None:
        desk = (await _paid_parcel(setup)).desk
        shipment = await shipment_of_session(setup)
        await _bill(desk, "IN1", _freight(None, ECONOMY_VND))
        assert (await balances(desk))[SUSPENSE] == ECONOMY_VND

        for text, why in (
            ("nonsense", "give a shipment"),
            (f"shp_{uuid.UUID(int=1).hex}", "no such shipment"),
        ):
            assert why in await _on_line(desk, "IN1", "link", {"shipment": text})
        form = {"shipment": shipment_public_id(shipment.id)}
        assert await _on_line(desk, "IN1", "link", form) == "linked"
        after = await balances(desk)
        assert SUSPENSE not in after and VARIANCE not in after
        assert At(AccountKind.SHIPPING_PAYABLE, Currency.SGD) not in after
        assert "explained already" in await _on_line(desk, "IN1", "link", form)
        take_form = {"cause": "carrier_error"}
        assert "explained already" in await _on_line(desk, "IN1", "take", take_form)
        assert await balances(desk) == after

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


def test_nothing_is_linked_while_the_label_may_still_come(database_url: str) -> None:
    async def body(setup: Setup) -> None:
        waiting = await _booking_unanswered(setup)
        desk, shipment = waiting.desk, waiting.shipment
        await _bill(desk, "IN1", _freight("FK-lost", 90_000))
        form = {"shipment": shipment_public_id(shipment.id)}
        assert "still being booked" in await _on_line(desk, "IN1", "link", form)

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


def test_a_line_linked_to_a_shipment_without_a_label_clears_nothing(
    database_url: str,
) -> None:
    async def body(setup: Setup) -> None:
        carrier = await make_carrier(
            setup, CarrierTrackingMode.POLL, DuplicateGuard.NONE
        )
        desk = desk_at(setup, carrier)
        await fault(setup, "fail_500")
        await approve_at_the_psp(setup)
        await drain(setup)
        shipment = await shipment_of_session(setup)
        assert shipment.booking_state == BookingState.NEEDS_PERSON
        await _bill(desk, "IN1", _freight("FK-odd", 90_000))
        form = {"shipment": shipment_public_id(shipment.id)}
        assert await _on_line(desk, "IN1", "link", form) == "linked"
        after = await balances(desk)
        assert after[VARIANCE] == 90_000
        assert At(AccountKind.SHIPPING_PAYABLE, Currency.SGD) in after

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


def test_a_line_of_nobody_is_taken_as_ours_for_good(database_url: str) -> None:
    async def body(setup: Setup) -> None:
        parcel = await _paid_parcel(setup)
        desk, tracking_number = parcel.desk, parcel.tracking_number
        await _bill(desk, "IN1", _freight("FK-not-ours", 70_000))
        for cause, why in (("merchant_weight", "no merchant"), ("other", "write what")):
            assert why in await _on_line(desk, "IN1", "take", {"cause": cause})
        form = {"cause": "other", "note": "an old label"}
        assert await _on_line(desk, "IN1", "take", form) == "taken as ours"
        after = await balances(desk)
        assert SUSPENSE not in after
        assert after[VARIANCE] == 70_000
        assert "explained already" in await _on_line(desk, "IN1", "take", form)
        shown = await _page(
            desk,
            f"http://mor/staff/carrier-invoices/{await _invoice_of(desk, 'IN1')}",
        )
        assert "taken as ours, other: an old label" in shown

        # One in a currency the quote has no rate for can only be taken.
        line = fake_line(tracking_number, fake_charge("FF", 100_000))
        bill = fake_invoice("IN2", line, currency=Currency.KRW)
        await take(desk, invoice_file(bill))
        shipment = shipment_public_id((await shipment_of_session(setup)).id)
        linked = await _on_line(desk, "IN2", "link", {"shipment": shipment})
        assert "no confirmed rate" in linked
        taken = await _on_line(desk, "IN2", "take", {"cause": "carrier_error"})
        assert taken == "taken as ours"
        assert At(AccountKind.CARRIER_SUSPENSE, Currency.KRW) not in (
            await balances(desk)
        )

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


def test_a_line_about_to_be_matched_is_left_to_the_match(database_url: str) -> None:
    async def body(setup: Setup) -> None:
        parcel = await _paid_parcel(setup)
        desk, tracking_number = parcel.desk, parcel.tracking_number
        await _bill(desk, "IN0", _freight(None, 1))
        # Read, and its match not run yet.
        await _bill(desk, "IN1", _freight(tracking_number, 10))
        shipment = await shipment_of_session(setup)
        async with await connect(desk.url) as conn, transaction(conn) as tx:
            line_id = await _unmatched_copy(conn, tracking_number)
            taken = await take_line(
                conn,
                line_id,
                VarianceCause.CARRIER_ERROR,
                "",
                ACTOR,
                desk.clock[0],
                desk.rng,
            )
            assert taken == NotTaken("being_matched")
            locked = await lock_shipment(conn, shipment.id)
            linked = await link_line(
                conn, locked, line_id, ACTOR, desk.clock[0], desk.rng
            )
            assert not isinstance(linked, LineLinked)
            assert linked.reason == "being_matched"
            tx.force_rollback = True

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


async def _unmatched_copy(
    conn: Connection, tracking_number: str
) -> CarrierInvoiceLineId:
    """Another line of the newest invoice that names the label, whose fact nobody
    sent."""
    line_id = CarrierInvoiceLineId(uuid.UUID(int=77))
    await conn.execute(
        """
        INSERT INTO carrier_invoice_line
          (id, invoice_id, line_no, tracking_number, billed_weight_g, description)
        SELECT %(line)s, l.invoice_id, 99, l.tracking_number, NULL, 'a copy'
        FROM carrier_invoice_line l WHERE l.tracking_number = %(number)s
        ORDER BY l.id LIMIT 1
        """,
        {"line": line_id, "number": tracking_number},
    )
    return line_id


def test_a_line_is_linked_or_taken_never_both(database_url: str) -> None:
    async def body(setup: Setup) -> None:
        desk = (await _paid_parcel(setup)).desk
        shipment = await shipment_of_session(setup)
        await _bill(desk, "IN1", _freight(None, 70_000))
        line_id = await _line_of(desk, "IN1")
        now, rng = desk.clock[0], desk.rng
        results: list[object] = []

        async def linking(conn: Connection) -> None:
            locked = await lock_shipment(conn, shipment.id)
            results.append(await link_line(conn, locked, line_id, ACTOR, now, rng))

        async def taking(conn: Connection) -> None:
            cause = VarianceCause.CARRIER_ERROR
            results.append(await take_line(conn, line_id, cause, "", ACTOR, now, rng))

        await second_waits(desk.url, linking, taking)
        assert results == [LineLinked(), NotTaken("not_in_suspense")]
        assert SUSPENSE not in await balances(desk)

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


def test_a_line_taken_while_its_label_is_booked_is_not_matched(
    database_url: str,
) -> None:
    async def body(setup: Setup) -> None:
        waiting = await _booking_unanswered(setup)
        desk, shipment = waiting.desk, waiting.shipment
        await _bill(desk, "IN1", _freight("FK-late", 70_000))
        line_id = await _line_of(desk, "IN1")
        now, rng = desk.clock[0], desk.rng
        results: list[object] = []

        async def taking(conn: Connection) -> None:
            cause = VarianceCause.CARRIER_ERROR
            results.append(await take_line(conn, line_id, cause, "", ACTOR, now, rng))

        async def labelling(conn: Connection) -> None:
            await set_booking(
                conn,
                await lock_shipment(conn, shipment.id),
                BookingState.LABELLED,
                now,
                tracking_number=TrackingNumber("FK-late"),
                export_declaration_no=ExportDeclarationNo("EX1"),
            )
            await match_shipment(conn, await lock_shipment(conn, shipment.id), now, rng)

        await second_waits(desk.url, taking, labelling)
        assert results == [LineTaken()]
        matches = "SELECT count(*) FROM carrier_invoice_line_match"
        assert await count_rows(desk.url, matches) == 0
        after = await balances(desk)
        assert SUSPENSE not in after
        assert after[VARIANCE] == 70_000

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


def test_the_sandbox_bills_the_labels_and_hands_over_the_files(
    database_url: str,
) -> None:
    async def body(setup: Setup) -> None:
        desk = (await _paid_parcel(setup)).desk
        address = "http://mor/_fake/sandbox/carrier-invoice"
        form = {"carrier_account_id": str(desk.account_id), "fault": "unknown_label"}
        cut = await desk.wired.control.post(address, data=form, headers=SAME_SITE)
        assert "billed" in _note(cut)
        page = await desk.wired.control.get(f"http://mor{cut.headers['location']}")
        (path,) = re.findall(r'href="([^"]*/invoices/[^"]+)"', page.text)
        file = await desk.wired.control.get(path)
        assert file.status_code == 200
        assert "attachment" in file.headers["content-disposition"]
        await take(desk, file.content)
        # The fake bills by its own prices, not by our card.
        assert "to decide (1)" in await _page(desk, f"http://mor{INVOICES}")
        assert SUSPENSE in await balances(desk)

        nobodys = {"carrier_account_id": str(uuid.UUID(int=1))}
        refused = await desk.wired.control.post(
            address, data=nobodys, headers=SAME_SITE
        )
        assert "no fake carrier account" in _note(refused)
        for data, headers, status in (
            (form | {"fault": "no such"}, SAME_SITE, 400),
            (form, {"origin": "http://evil.example"}, 403),
        ):
            answer = await desk.wired.control.post(address, data=data, headers=headers)
            assert answer.status_code == status

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


def test_the_list_shows_what_is_not_explained_and_the_balances(
    database_url: str,
) -> None:
    async def body(setup: Setup) -> None:
        parcel = await _paid_parcel(setup)
        desk, tracking_number = parcel.desk, parcel.tracking_number
        await _bill(
            desk,
            "IN1",
            _freight(tracking_number, ECONOMY_VND + 30_000),
            _freight(None, 20_000),
        )
        shown = await _page(desk, "http://mor/staff/carrier-invoices")
        assert "Differences to decide (1)" in shown
        assert "200,000 VND 20,000 VND on 1 agrees" in shown
        assert "carrier 200,000 VND 20,000 VND 30,000 VND" in shown
        for address in (
            f"http://mor/staff/carrier-invoices/{uuid.UUID(int=1)}",
            "http://mor/staff/carrier-invoices/none",
            f"{CASES}/{uuid.UUID(int=1)}",
        ):
            assert (await desk.wired.control.get(address)).status_code == 404

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


def test_what_a_buyer_paid_is_listed_until_a_line_clears_it(database_url: str) -> None:
    """The dear order: carriage, the fee for paying duties, and the border's."""

    async def body(setup: Setup) -> None:
        carrier = await make_carrier(setup, CarrierTrackingMode.POLL)
        desk = desk_at(setup, carrier)
        tracking_number = (await labelled_shipment(setup)).tracking_number
        address = "http://mor/staff/carrier-unbilled?days="
        assert "None." in await _page(desk, f"{address}0")
        released = await desk.wired.control.post(
            f"{carrier.base}/events/release",
            json={"tracking_number": tracking_number, "all": True},
        )
        assert released.status_code == 200, released.text
        for _ in range(3):
            await drain(setup)
        listed = await _page(desk, f"{address}0")
        found = re.findall(
            r"carrier (carriage|duty paid fee|border) ([\d.,]+) SGD", listed
        )
        held = await balances(desk)
        paid = {
            name: round(float(amount.replace(",", "")) * 100) for name, amount in found
        }
        assert set(paid) == {"carriage", "duty paid fee", "border"}
        shipping = At(AccountKind.SHIPPING_PAYABLE, Currency.SGD)
        duties = At(AccountKind.DUTIES_PAYABLE, Currency.SGD)
        assert paid["carriage"] == -held[shipping]
        assert paid["duty paid fee"] + paid["border"] == -held[duties]
        assert "None." in await _page(desk, f"{address}45")

        await _bill(desk, "IN1", _freight(tracking_number, 900_000))
        listed = await _page(desk, f"{address}0")
        assert "carrier carriage" not in listed and "carrier border" in listed
        bad = await desk.wired.control.get(f"{address}soon")
        assert bad.status_code == 400

    price = Money(30_000, Currency.SGD)
    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, price=price))
