"""What a carrier and the people at the staff pages do about its bills, for the flow
machine and the concurrent run (docs/design-carrier-invoices.md §9): cut invoices at
the fake, upload their files, decide a difference, link a line or take it. Every
step of a person's goes through the pages."""

import random
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Literal
from urllib.parse import parse_qs, urlsplit

import httpx2
from postgresql_kit.connection import transaction
from postgresql_kit.rows import fetch_all

from mor.carrier_invoices.records import VarianceBearer, VarianceCause
from mor.carriers.accounts import create_carrier_account
from mor.carriers.port import ChargeGroup
from mor.carriers.records import CarrierProvider, CarrierTrackingMode, PriceExpiry
from mor.db.connect import Connection, connect
from mor.dev_vendors.carrier_invoices import InvoiceFault, invoice_file
from mor.ids import (
    CarrierAccountId,
    CarrierInvoiceId,
    CarrierInvoiceLineId,
    ShipmentId,
    TrackingNumber,
    VarianceCaseId,
)
from mor.messaging.guard import DuplicateGuard
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.provider_accounts import ProviderAccountKind
from mor.public_ids import shipment_public_id
from mor.seed import carrier_flavour
from tests.carrier_invoices.support import (
    CARRIER,
    PAGE,
    SAME_SITE,
    fake_charge,
    fake_invoice,
    fake_line,
    merged,
)
from tests.flow.carrier_invoice_checks import Uploaded
from tests.helpers import VENDOR_TIMEOUT


CASES = "http://mor/staff/carrier-differences"
# What an order is priced at: below the tax limit, above it (duties are held too),
# and in the currency the carrier bills in.
PRICES = (
    Money(2_500, Currency.SGD),
    Money(30_000, Currency.SGD),
    Money(400_000, Currency.VND),
)
# What a cut can be asked for. A second bill and a credit twice: decisions on them
# rest on each other.
CUTS: tuple[tuple[InvoiceFault, ...], ...] = (
    (),
    ("heavier_weight",),
    ("unlisted_surcharge", "unknown_code"),
    ("higher_duty",),
    ("unknown_label",),
    ("no_label",),
    ("cancelled_label",),
    ("second_bill",),
    ("second_bill",),
    ("second_bill", "wrong_total"),
    ("credit_note",),
    ("credit_note",),
    ("changed_content",),
)


async def make_billing_account(
    url: str, guard: DuplicateGuard, now: datetime, rng: random.Random
) -> CarrierAccountId:
    """One that pushes its tracking and is never subscribed: no event of a parcel
    comes in between."""
    async with await connect(url) as conn, transaction(conn):
        return await create_carrier_account(
            conn,
            CARRIER,
            CarrierProvider.FAKE,
            ProviderAccountKind.FAKE,
            account_base(guard),
            VENDOR_TIMEOUT,
            timedelta(hours=24),
            PriceExpiry.CARRIER_FIRST,
            now,
            rng,
            book_guard=guard,
            tracking_mode=CarrierTrackingMode.PUSH_FAT,
            webhook_secret="whsec-carrier-bills",
        )


def account_base(guard: DuplicateGuard) -> str:
    return f"http://mor/_fake/carrier/{carrier_flavour(guard)}/acct"


async def lose_a_booking_answer(control: httpx2.AsyncClient) -> None:
    """The next booking makes its label and never answers."""
    response = await control.post(
        "http://mor/_fake/carrier/faults",
        json={"operation": "book", "fault": "timeout_after_work"},
    )
    assert response.status_code == 204, response.text


# --- the carrier's files ------------------------------------------------------


async def cut_bills(
    control: httpx2.AsyncClient, base: str, faults: Sequence[InvoiceFault]
) -> list[Uploaded]:
    """The invoices of one cut; none where there is nothing to bill, or nothing for
    a fault to work on."""
    made = await control.post(f"{base}/invoices", json={"faults": list(faults)})
    if made.status_code == 409:
        return []
    assert made.status_code == 201, made.text
    bills: list[Uploaded] = []
    for bill in made.json()["invoices"]:
        file = await control.get(f"{base}/invoices/{bill['number']}")
        assert file.status_code == 200, file.text
        bills.append(Uploaded(bill["number"], file.content))
    return bills


def bill_in_won(
    number: str, tracking_number: TrackingNumber, now: datetime
) -> Uploaded:
    """In a currency no quote has a rate for: its line can only be taken."""
    line = fake_line(tracking_number, fake_charge("FF", 100_000))
    bill = fake_invoice(number, line, currency=Currency.KRW)
    day = now.date()
    dated = replace(bill, invoiced_on=day, due_on=day + timedelta(days=30))
    return Uploaded(number, invoice_file(dated))


async def upload_bills(
    control: httpx2.AsyncClient, account_id: CarrierAccountId, bills: Sequence[Uploaded]
) -> Literal["stored", "uploaded before"]:
    """In one file, in the order given."""
    body = bills[0].body
    if len(bills) > 1:
        body = merged([bill.body for bill in bills])
    sent = await control.post(
        PAGE,
        data={"account": str(account_id)},
        files={"file": ("invoice.csv", body, "text/csv")},
        headers=SAME_SITE,
    )
    note = _note(sent)
    if note.startswith("stored"):
        return "stored"
    assert "uploaded before" in note, note
    return "uploaded before"


# --- what a person finds on the pages -----------------------------------------


@dataclass(frozen=True, kw_only=True)
class Case:
    id: VarianceCaseId
    invoice_id: CarrierInvoiceId
    shipment_id: ShipmentId
    charge_group: ChargeGroup
    difference_minor: int
    currency: Currency
    decisions: int  # so the next is one more
    borne_minor: int  # by the merchant, by the decision in force
    others_minor: int  # by the merchant, of the shipment's other cases


async def cases(conn: Connection) -> list[Case]:
    return await fetch_all(
        conn,
        """
        WITH in_force AS (
          SELECT v.id AS case_id, v.shipment_id,
                 coalesce(d.merchant_amount_minor, 0) AS borne
          FROM variance_case v JOIN variance_decision d ON d.case_id = v.id
          WHERE NOT EXISTS (SELECT 1 FROM variance_decision later
                            WHERE later.case_id = d.case_id
                              AND later.number > d.number)
        )
        SELECT v.id, l.invoice_id, v.shipment_id, v.charge_group, v.difference_minor,
               v.currency,
               (SELECT count(*) FROM variance_decision d
                WHERE d.case_id = v.id) AS decisions,
               (SELECT coalesce(sum(f.borne), 0)::bigint FROM in_force f
                WHERE f.case_id = v.id) AS borne_minor,
               (SELECT coalesce(sum(f.borne), 0)::bigint FROM in_force f
                WHERE f.shipment_id = v.shipment_id
                  AND f.case_id <> v.id) AS others_minor
        FROM variance_case v JOIN carrier_invoice_line l ON l.id = v.line_id
        ORDER BY v.id, l.id
        """,
        {},
        Case,
    )


@dataclass(frozen=True)
class OpenLine:
    id: CarrierInvoiceLineId
    invoice_id: CarrierInvoiceId
    currency: Currency


async def open_lines(conn: Connection) -> list[OpenLine]:
    """Still in suspense, also one the worker is about to match."""
    return await fetch_all(
        conn,
        """
        SELECT l.id, l.invoice_id, i.currency
        FROM carrier_invoice_line l JOIN carrier_invoice i ON i.id = l.invoice_id
        WHERE NOT EXISTS (SELECT 1 FROM carrier_invoice_line_match m
                          WHERE m.line_id = l.id)
          AND NOT EXISTS (SELECT 1 FROM carrier_invoice_line_taken t
                          WHERE t.line_id = l.id)
        ORDER BY l.id, i.id
        """,
        {},
        OpenLine,
    )


@dataclass(frozen=True)
class Parcel:
    id: ShipmentId
    tracking_number: TrackingNumber | None


async def parcels(conn: Connection) -> list[Parcel]:
    return await fetch_all(
        conn, "SELECT id, tracking_number FROM shipment ORDER BY id", {}, Parcel
    )


# --- what a person does there -------------------------------------------------


def _note(answer: httpx2.Response) -> str:
    assert answer.status_code == 303, answer.text
    return parse_qs(urlsplit(answer.headers["location"]).query)["note"][0]


async def _send(
    control: httpx2.AsyncClient, address: str, form: Mapping[str, str]
) -> str:
    return _note(await control.post(address, data=form, headers=SAME_SITE))


async def decide_on(
    control: httpx2.AsyncClient, case: Case, bearer: VarianceBearer
) -> str:
    """The number is the one after those the person was shown."""
    match bearer:
        case VarianceBearer.OURS:
            cause = VarianceCause.OUR_RATE_TABLE
        case VarianceBearer.MERCHANT:
            cause = VarianceCause.MERCHANT_WEIGHT
    note = await _send(
        control,
        f"{CASES}/{case.id}",
        {
            "number": str(case.decisions + 1),
            "bearer": bearer.value,
            "cause": cause.value,
            "note": "",
        },
    )
    assert note.startswith(("decided", "not decided")), note
    return note


async def take_small_ones(control: httpx2.AsyncClient, case: Case, up_to: str) -> int:
    """Of the case's invoice and group."""
    note = await _send(
        control,
        f"{CASES}/small",
        {
            "of": f"{case.invoice_id}:{case.charge_group}",
            "up_to": up_to,
            "cause": VarianceCause.OUR_RATE_TABLE.value,
            "note": "",
        },
    )
    count, _, rest = note.partition(" ")
    assert rest == "taken as ours", note
    return int(count)


async def link_to(
    control: httpx2.AsyncClient, line: OpenLine, shipment_id: ShipmentId
) -> str:
    note = await _send(
        control,
        f"{PAGE}/{line.invoice_id}/lines/{line.id}/link",
        {"shipment": shipment_public_id(shipment_id)},
    )
    assert note.startswith(("linked", "not linked")), note
    return note


async def take_as_ours(control: httpx2.AsyncClient, line: OpenLine) -> str:
    note = await _send(
        control,
        f"{PAGE}/{line.invoice_id}/lines/{line.id}/take",
        {"cause": VarianceCause.CARRIER_ERROR.value, "note": ""},
    )
    assert note.startswith(("taken", "not taken")), note
    return note
