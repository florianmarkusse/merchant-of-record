"""Shared setup for the carrier invoice tests: a carrier account at the fake,
labels booked and invoices cut there, and the staff page they are uploaded on.
Every person and address here is made up."""

import csv
import io
import random
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from fractions import Fraction
from urllib.parse import parse_qs, urlsplit

import httpx2
from postgresql_kit.connection import transaction
from postgresql_kit.rows import fetch_all

from mor.carriers.accounts import create_carrier_account
from mor.carriers.records import CarrierProvider, PriceExpiry
from mor.db.connect import connect
from mor.dev_vendors.carrier_invoices import (
    FakeCharge,
    FakeInvoice,
    FakeLine,
    file_columns,
    invoice_file,
)
from mor.ids import CarrierAccountId, CarrierCode
from mor.ledger.account import AccountKind, CarrierPayable, CarrierSuspense
from mor.ledger.store import balance
from mor.messaging.worker import drain_once
from mor.money.currency import Currency
from mor.provider_accounts import ProviderAccountKind
from tests.helpers import ENV, KEYS, VENDOR_TIMEOUT, Wired, wire
from tests.payments.support import Setup
from tests.shipments.support import Carrier


NOW = datetime(2027, 1, 5, 9, 0, tzinfo=UTC)
CARRIER = CarrierCode("carrier")
BASE = "http://mor/_fake/carrier/cancellable/acct"
PAGE = "http://mor/staff/carrier-invoices"
SAME_SITE = {"origin": "http://mor"}
# The market set's chained rate and its economy card's price.
VND_PER_SGD = Fraction("1.1165") * 25_600 / Fraction("1.4309")
ECONOMY_VND = 150_000


def redirect_note(answer: httpx2.Response) -> str:
    assert answer.status_code == 303, answer.text
    return parse_qs(urlsplit(answer.headers["location"]).query)["note"][0]


@dataclass(frozen=True, kw_only=True)
class Desk:
    url: str
    wired: Wired
    clock: list[datetime]
    rng: random.Random
    account_id: CarrierAccountId


async def with_desk(url: str, body: Callable[[Desk], Awaitable[None]]) -> None:
    rng = random.Random(1)
    clock = [NOW]
    wired = wire(url, lambda: clock[0], lambda: rng)
    async with wired.http, wired.control:
        async with await connect(url) as conn, transaction(conn):
            account_id = await create_carrier_account(
                conn,
                CARRIER,
                CarrierProvider.FAKE,
                ProviderAccountKind.FAKE,
                BASE,
                VENDOR_TIMEOUT,
                timedelta(hours=24),
                PriceExpiry.CARRIER_FIRST,
                NOW,
                rng,
            )
        await body(
            Desk(url=url, wired=wired, clock=clock, rng=rng, account_id=account_id)
        )


def desk_at(setup: Setup, carrier: Carrier) -> Desk:
    return Desk(
        url=setup.url,
        wired=setup.wired,
        clock=setup.clock,
        rng=setup.rng,
        account_id=carrier.id,
    )


def party(country: str, line1: str = "1 Test Street") -> dict[str, str | None]:
    return {
        "name": "Lan Nguyen",
        "email": "lan@example.test",
        "phone": "+6500000000",
        "line1": line1,
        "line2": None,
        "city": "Singapore",
        "region": None,
        "postcode": "018956",
        "country": country,
    }


async def book_label(desk: Desk, incoterm: str = "ddp") -> None:
    booked = await desk.wired.control.post(
        f"{BASE}/shipments",
        json={
            "reference": "shp-1",
            "service": "FAKE-EXPRESS",
            "shipper": party("VN"),
            "receiver": party("SG"),
            "parcel": {
                "weight_g": 400,
                "length_mm": 300,
                "width_mm": 200,
                "height_mm": 50,
            },
            "incoterm": incoterm,
            "items": [
                {
                    "description": "Cotton shirt",
                    "hs_code": "620520",
                    "origin": "VN",
                    "quantity": 1,
                    "value_minor": 2503,
                    "currency": "SGD",
                }
            ],
        },
    )
    assert booked.status_code == 201, booked.text


async def cut(desk: Desk, *faults: str, base: str = BASE) -> list[bytes]:
    """The files of one cut, one invoice each. `base`: the account's path at the
    fake."""
    made = await desk.wired.control.post(f"{base}/invoices", json={"faults": faults})
    assert made.status_code == 201, made.text
    files: list[bytes] = []
    for bill in made.json()["invoices"]:
        file = await desk.wired.control.get(f"{base}/invoices/{bill['number']}")
        assert file.status_code == 200, file.text
        files.append(file.content)
    return files


async def upload(desk: Desk, body: bytes) -> httpx2.Response:
    return await desk.wired.control.post(
        PAGE,
        data={"account": str(desk.account_id)},
        files={"file": ("invoice.csv", body, "text/csv")},
        headers=SAME_SITE,
    )


async def work(desk: Desk) -> None:
    async with await connect(desk.url) as worker:
        while await drain_once(
            worker, desk.wired.http, ENV, KEYS, desk.clock[0], desk.rng
        ):
            pass


async def take(desk: Desk, body: bytes) -> None:
    """Uploaded, and read by the worker."""
    sent = await upload(desk, body)
    assert sent.status_code == 303, sent.text
    await work(desk)


async def owed(desk: Desk, currency: Currency = Currency.VND) -> int:
    """What we owe the carrier: as much as is unexplained, until lines are
    matched."""
    async with await connect(desk.url) as conn:
        payable = await balance(conn, CarrierPayable(CARRIER), currency)
        suspense = await balance(conn, CarrierSuspense(CARRIER), currency)
    assert suspense.amount_minor == -payable.amount_minor
    return suspense.amount_minor


@dataclass(frozen=True)
class At:
    kind: AccountKind
    currency: Currency


@dataclass(frozen=True)
class _Sum:
    account_kind: AccountKind
    currency: Currency
    amount: int


async def balances(desk: Desk) -> dict[At, int]:
    """Every balance that is not zero, debit positive."""
    async with await connect(desk.url) as conn:
        rows = await fetch_all(
            conn,
            """
            SELECT account_kind, currency, sum(amount_minor)::bigint AS amount
            FROM journal_line GROUP BY account_kind, currency
            HAVING sum(amount_minor) <> 0 ORDER BY account_kind, currency
            """,
            {},
            _Sum,
        )
    found: dict[At, int] = {}
    for row in rows:
        found[At(row.account_kind, row.currency)] = row.amount
    return found


# --- files made here ----------------------------------------------------------


def fake_charge(
    code: str, net: int, tax: int = 0, name: str | None = None
) -> FakeCharge:
    return FakeCharge(
        code=code, name=name or code, net_hundredths=net, tax_hundredths=tax
    )


def fake_line(tracking_number: str | None, *charges: FakeCharge) -> FakeLine:
    return FakeLine(
        tracking_number=tracking_number,
        service="FAKE-EXPRESS",
        weight_g=400,
        volumetric_weight_g=600,
        measured_weight_g=400,
        charges=charges,
    )


def fake_invoice(
    number: str, *lines: FakeLine, currency: Currency = Currency.VND
) -> FakeInvoice:
    """Its total is the sum of its lines."""
    total = 0
    for line in lines:
        for charge in line.charges:
            total += charge.net_hundredths + charge.tax_hundredths
    return FakeInvoice(
        number=number,
        version=1,
        kind="transport",
        original_number=None,
        currency=currency.value,
        total_hundredths=total,
        invoiced_on=date(2027, 1, 5),
        due_on=date(2027, 2, 4),
        lines=lines,
    )


def one_file(bills: Sequence[FakeInvoice]) -> bytes:
    """Several invoices in one file, which the fake never hands out."""
    out = io.StringIO()
    writer = csv.DictWriter(out, file_columns("transport"))
    writer.writeheader()
    for bill in bills:
        text = invoice_file(bill).decode()
        writer.writerows(csv.DictReader(io.StringIO(text, newline="")))
    return out.getvalue().encode()


def merged(files: Sequence[bytes]) -> bytes:
    """Files the fake handed out as one, in this order: a transport file and a
    customs file have most columns in common."""
    columns: list[str] = []
    rows: list[dict[str, str]] = []
    for body in files:
        reader = csv.DictReader(io.StringIO(body.decode(), newline=""))
        for row in reader:
            rows.append(row)
        for column in reader.fieldnames or ():
            if column not in columns:
                columns.append(column)
    out = io.StringIO()
    writer = csv.DictWriter(out, columns, restval="")
    writer.writeheader()
    writer.writerows(rows)
    return out.getvalue().encode()
