"""The fake carrier's invoices (docs/design-carrier-invoices.md §8): what a
cut bills, and each fault as our decoder reads it back."""

import asyncio
import random
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime
from fractions import Fraction

import httpx2
from postgresql_kit.connection import Connect

import mor.dev_vendors.app
import mor.dev_vendors.connection
from mor.carriers.dev_client import decode_invoices
from mor.carriers.port import (
    CarrierInvoice,
    CarrierInvoiceLine,
    ChargeGroup,
    total_gap,
)
from mor.money.currency import Currency
from mor.vendor_failures import UndecodableBody
from tests.helpers import NO_HTTP, never_answer
from tests.races import new_race, run_race, turns_from, waited_at_a_lock


NOW = datetime(2027, 1, 5, 9, 0, tzinfo=UTC)
A = "/_fake/carrier/cancellable/acct"


def _party(country: str) -> dict[str, str | None]:
    return {
        "name": "Lan Nguyen",
        "email": "lan@example.test",
        "phone": "+6500000000",
        "line1": "1 Test Street",
        "line2": None,
        "city": "Singapore",
        "region": None,
        "postcode": "018956",
        "country": country,
    }


async def _book(
    http: httpx2.AsyncClient, incoterm: str = "ddp", service: str = "FAKE-EXPRESS"
) -> str:
    response = await http.post(
        f"{A}/shipments",
        json={
            "reference": "shp-1",
            "service": service,
            "shipper": _party("VN"),
            "receiver": _party("SG"),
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
    assert response.status_code == 201, response.text
    return response.json()["tracking_number"]


async def _cancel(http: httpx2.AsyncClient, tracking_number: str) -> None:
    response = await http.post(f"{A}/shipments/{tracking_number}/cancel")
    assert response.status_code == 200, response.text


async def _refusal(http: httpx2.AsyncClient, *faults: str) -> str:
    response = await http.post(f"{A}/invoices", json={"faults": faults})
    assert response.status_code == 409, response.text
    return response.json()["error"]


async def _download(http: httpx2.AsyncClient, number: str) -> CarrierInvoice:
    response = await http.get(f"{A}/invoices/{number}")
    assert response.status_code == 200, response.text
    decoded = decode_invoices(response.content)
    assert not isinstance(decoded, UndecodableBody), decoded
    (bill,) = decoded
    assert bill.vendor_invoice_no == number
    return bill


async def _cut(http: httpx2.AsyncClient, *faults: str) -> list[CarrierInvoice]:
    response = await http.post(f"{A}/invoices", json={"faults": faults})
    assert response.status_code == 201, response.text
    found: list[CarrierInvoice] = []
    for cut in response.json()["invoices"]:
        found.append(await _download(http, cut["number"]))
    return found


def _client(database_url: str, open_connection: Connect) -> httpx2.AsyncClient:
    app = mor.dev_vendors.app.make_app(
        database_url, open_connection, NO_HTTP, lambda: NOW, never_answer
    )
    return httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://fake"
    )


def _run(
    database_url: str, scenario: Callable[[httpx2.AsyncClient], Awaitable[None]]
) -> None:
    async def body() -> None:
        async with _client(database_url, mor.dev_vendors.connection.connect) as http:
            await scenario(http)

    asyncio.run(body())


def _billed(line: CarrierInvoiceLine) -> dict[str, int]:
    amounts: dict[str, int] = {}
    for charge in line.charges:
        amounts[charge.charge_code] = charge.amount_minor
    return amounts


def _labels(bill: CarrierInvoice) -> list[str | None]:
    return [line.tracking_number for line in bill.lines]


# 600 g by volume is billed as 1 kg: 300,000 and 150,000 a kilo, 30% fuel.
CARRIAGE = {"Weight Charge": 450_000, "FF": 135_000, "SD": 20_000}


def test_a_cut_bills_each_label_once_on_two_files(database_url: str) -> None:
    async def scenario(http: httpx2.AsyncClient) -> None:
        duties_paid = await _book(http)
        at_door = await _book(http, "dap")
        cancelled = await _book(http)
        await _cancel(http, cancelled)
        transport, customs = await _cut(http)
        assert transport.currency == Currency.VND
        assert transport.original_invoice_no is None
        assert transport.invoiced_on == date(2027, 1, 5)
        assert transport.due_on == date(2027, 2, 4)
        assert _labels(transport) == [duties_paid, at_door]
        assert _billed(transport.lines[0]) == CARRIAGE | {"DD": 432_000}
        assert _billed(transport.lines[1]) == CARRIAGE
        assert transport.lines[0].billed_weight_g == 1000
        fee = transport.lines[0].charges[-1]
        assert (fee.group, fee.tax_minor) == (ChargeGroup.DUTY_PAID_FEE, 32_000)
        # SGD 25.03 is 488,085 dong: duty 48,808.50, a half dong to the even one.
        assert _labels(customs) == [duties_paid]
        duty, import_tax = customs.lines[0].charges
        assert (duty.exact, duty.amount_minor) == (Fraction(97_617, 2), 48_808)
        assert duty.group == import_tax.group == ChargeGroup.BORDER
        assert total_gap(transport) == total_gap(customs) == 0
        assert await _refusal(http) == "nothing_to_bill"
        later = await _book(http, "dap")
        (next_cut,) = await _cut(http)
        assert _labels(next_cut) == [later]

    _run(database_url, scenario)


def test_freight_is_what_the_rate_call_answers(database_url: str) -> None:
    async def scenario(http: httpx2.AsyncClient) -> None:
        await _book(http, "dap")
        asked = await http.post(
            f"{A}/rates",
            json={
                "service": "FAKE-EXPRESS",
                "origin": "VN",
                "destination": "SG",
                "weight_g": 400,
                "length_mm": 300,
                "width_mm": 200,
                "height_mm": 50,
            },
        )
        (bill,) = await _cut(http)
        assert bill.stated_total == asked.json()["total_minor"]

    _run(database_url, scenario)


def test_labels_priced_in_two_currencies_get_an_invoice_each(
    database_url: str,
) -> None:
    async def scenario(http: httpx2.AsyncClient) -> None:
        await http.post(
            "/_fake/carrier/rates",
            json={
                "service": "FAKE-SGD",
                "destination": "SG",
                "currency": "SGD",
                "base_minor": 1000,
                "per_kg_minor": 500,
                "fuel_bp": 0,
                "surcharge_minor": 0,
            },
        )
        in_dong = await _book(http, "dap")
        in_dollars = await _book(http, "dap", "FAKE-SGD")
        first, second = await _cut(http)
        assert (first.currency, _labels(first)) == (Currency.VND, [in_dong])
        assert (second.currency, _labels(second)) == (Currency.SGD, [in_dollars])
        assert second.stated_total == 1500

    _run(database_url, scenario)


def test_the_faults_of_a_label_change_only_the_first_line(database_url: str) -> None:
    async def scenario(http: httpx2.AsyncClient) -> None:
        await _book(http)
        await _book(http)
        transport, customs = await _cut(
            http, "heavier_weight", "unlisted_surcharge", "unknown_code", "higher_duty"
        )
        # Twice 600 g and 500 g more: 2 kg.
        assert transport.lines[0].billed_weight_g == 2000
        assert _billed(transport.lines[0]) == {
            "Weight Charge": 600_000,
            "FF": 180_000,
            "SD": 20_000,
            "DD": 432_000,
            "OO": 600_000,
            "ZQ": 70_000,
        }
        assert transport.lines[0].charges[-1].group == ChargeGroup.OTHER
        assert _billed(transport.lines[1]) == CARRIAGE | {"DD": 432_000}
        assert _billed(customs.lines[0])["XB"] == 73_213
        assert _billed(customs.lines[1])["XB"] == 48_808
        assert total_gap(transport) == total_gap(customs) == 0

    _run(database_url, scenario)


def test_a_line_can_name_a_label_nobody_made_or_none(database_url: str) -> None:
    async def scenario(http: httpx2.AsyncClient) -> None:
        (bill,) = await _cut(http, "unknown_label", "no_label")
        stranger, fee = bill.lines
        assert stranger.tracking_number is not None
        assert stranger.tracking_number.startswith("NO")
        assert fee.tracking_number is None
        assert fee.billed_weight_g is None
        assert _billed(fee) == {"Invoice Fee": 50_000}
        assert fee.charges[0].group == ChargeGroup.OTHER

    _run(database_url, scenario)


def test_a_cancelled_label_is_billed_only_when_asked(database_url: str) -> None:
    async def scenario(http: httpx2.AsyncClient) -> None:
        cancelled = await _book(http, "dap")
        await _cancel(http, cancelled)
        assert await _refusal(http) == "nothing_to_bill"
        (bill,) = await _cut(http, "cancelled_label")
        assert _labels(bill) == [cancelled]

    _run(database_url, scenario)


def test_a_second_bill_names_a_label_billed_before(database_url: str) -> None:
    async def scenario(http: httpx2.AsyncClient) -> None:
        tracking_number = await _book(http, "dap")
        (first,) = await _cut(http)
        (second,) = await _cut(http, "second_bill")
        assert _labels(second) == [tracking_number]
        assert second.lines == first.lines
        assert second.vendor_invoice_no != first.vendor_invoice_no

    _run(database_url, scenario)


def test_a_credit_note_takes_back_the_invoice_it_names(database_url: str) -> None:
    async def scenario(http: httpx2.AsyncClient) -> None:
        await _book(http, "dap")
        (first,) = await _cut(http)
        (credit,) = await _cut(http, "credit_note")
        assert credit.original_invoice_no == first.vendor_invoice_no
        assert credit.stated_total == -first.stated_total
        for amount in _billed(first.lines[0]).values():
            assert -amount in _billed(credit.lines[0]).values()
        assert total_gap(credit) == 0

    _run(database_url, scenario)


def test_a_wrong_total_shows_as_a_gap(database_url: str) -> None:
    async def scenario(http: httpx2.AsyncClient) -> None:
        await _book(http, "dap")
        (bill,) = await _cut(http, "wrong_total")
        assert total_gap(bill) == 100

    _run(database_url, scenario)


def test_an_old_number_can_come_with_other_content(database_url: str) -> None:
    async def scenario(http: httpx2.AsyncClient) -> None:
        await _book(http, "dap")
        (first,) = await _cut(http)
        (again,) = await _cut(http, "changed_content")
        assert again.vendor_invoice_no == first.vendor_invoice_no
        assert again != first
        assert again.stated_total == first.stated_total + 100
        assert total_gap(again) == 0

    _run(database_url, scenario)


def test_a_fault_with_nothing_to_work_on_bills_nothing(database_url: str) -> None:
    async def scenario(http: httpx2.AsyncClient) -> None:
        for fault in ["second_bill", "credit_note", "changed_content", "wrong_total"]:
            assert await _refusal(http, fault) == "fault_not_possible"
        tracking_number = await _book(http, "dap")
        for fault in ["higher_duty", "cancelled_label", "credit_note"]:
            assert await _refusal(http, fault) == "fault_not_possible"
        # The refused cuts billed nothing.
        (bill,) = await _cut(http)
        assert _labels(bill) == [tracking_number]
        unknown = await http.get(f"{A}/invoices/IN999")
        elsewhere = await http.get(
            f"/_fake/carrier/cancellable/other/invoices/{bill.vendor_invoice_no}"
        )
        assert unknown.status_code == elsewhere.status_code == 404

    _run(database_url, scenario)


async def _cut_status(http: httpx2.AsyncClient, statuses: list[int]) -> None:
    answer = await http.post(f"{A}/invoices")
    statuses.append(answer.status_code)


def test_two_cuts_at_once_bill_a_label_once(
    database_url: str, rng: random.Random
) -> None:
    async def body() -> None:
        waited = 0
        for _ in range(5):
            race = new_race(turns_from(rng))
            async with _client(
                database_url, mor.dev_vendors.connection.connect
            ) as booking:
                await _book(booking, "dap")
            statuses: list[int] = []
            async with _client(database_url, race.open_at_fakes) as http:
                await run_race(
                    database_url,
                    race,
                    [_cut_status(http, statuses), _cut_status(http, statuses)],
                )
            assert sorted(statuses) == [201, 409]
            waited += waited_at_a_lock(race)
        assert waited > 0, "the two never met"

    asyncio.run(body())
