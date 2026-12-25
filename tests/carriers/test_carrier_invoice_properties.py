"""The fake carrier client's invoice decoder (docs/design-carrier-invoices.md
§3, §9): any bytes give invoices or a typed error, never a raise; a file the
carrier writes reads back exactly, each charge rounded once with its exact
amount kept, whatever file holds the invoice and in whatever column order."""

import csv
import io
import random
from datetime import UTC, date, datetime
from fractions import Fraction

from hypothesis import given, strategies

from mor.audit import Actor, ActorKind
from mor.carrier_invoices.entries import billed_minor, invoice_entry
from mor.carriers.dev_client import CHARGE_GROUPS, decode_invoices
from mor.carriers.port import (
    CarrierInvoice,
    ChargeGroup,
    total_gap,
)
from mor.dev_vendors.carrier_invoices import (
    INVOICE_FEE,
    WEIGHT_CHARGE,
    FakeCharge,
    FakeInvoice,
    FakeLine,
    file_columns,
    invoice_file,
)
from mor.ids import ActorId, CarrierAccountId, CarrierCode, new_uuid7
from mor.ledger.account import CarrierPayable, CarrierSuspense
from mor.money.currency import Currency, exponent
from mor.vendor_failures import UndecodableBody


DAY = date(2027, 1, 5)
DUE = date(2027, 2, 4)


def _charge(code: str, net: int, tax: int = 0) -> FakeCharge:
    return FakeCharge(code=code, name=code, net_hundredths=net, tax_hundredths=tax)


def _line(tracking_number: str | None, *charges: FakeCharge) -> FakeLine:
    return FakeLine(
        tracking_number=tracking_number,
        service="FAKE-EXPRESS",
        weight_g=400,
        volumetric_weight_g=600,
        measured_weight_g=400,
        charges=charges,
    )


def _invoice(
    number: str, currency: str, total: int, lines: tuple[FakeLine, ...]
) -> FakeInvoice:
    return FakeInvoice(
        number=number,
        version=1,
        kind="transport",
        original_number=None,
        currency=currency,
        total_hundredths=total,
        invoiced_on=DAY,
        due_on=DUE,
        lines=lines,
    )


def _one(body: bytes) -> CarrierInvoice:
    decoded = decode_invoices(body)
    assert not isinstance(decoded, UndecodableBody), decoded
    (bill,) = decoded
    return bill


_hundredths = strategies.integers(-(10**14), 10**14)
_extra_codes = strategies.one_of(
    strategies.sampled_from(sorted(CHARGE_GROUPS)),
    strategies.text("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789", min_size=1, max_size=4),
)


@strategies.composite
def _lines(draw: strategies.DrawFn) -> FakeLine:
    charges: list[FakeCharge] = []
    if draw(strategies.booleans()):
        charges.append(_charge(WEIGHT_CHARGE, draw(_hundredths), draw(_hundredths)))
    if draw(strategies.booleans()):
        charges.append(_charge(INVOICE_FEE, draw(_hundredths)))
    for code in draw(strategies.lists(_extra_codes, max_size=9)):
        charges.append(_charge(code, draw(_hundredths), draw(_hundredths)))
    tracking_number = draw(strategies.sampled_from([None, "FK000000000001", "FK2"]))
    return _line(tracking_number, *charges)


@strategies.composite
def _invoices(draw: strategies.DrawFn) -> FakeInvoice:
    lines = draw(strategies.lists(_lines(), min_size=1, max_size=4))
    return _invoice(
        "IN000000000007",
        draw(strategies.sampled_from(sorted(Currency))),
        draw(_hundredths),
        tuple(lines),
    )


@given(body=strategies.binary(max_size=400))
def test_any_bytes_decode_to_invoices_or_a_typed_error(body: bytes) -> None:
    decoded = decode_invoices(body)
    assert isinstance(decoded, tuple | UndecodableBody)


_cells = strategies.one_of(
    strategies.sampled_from(
        ["", "I", "S", "-1", "1e9", "1/3", "nan", "٣", "9" * 5000, "9" * 15, "\x00"]
    ),
    strategies.text(max_size=12),
)


@given(data=strategies.data(), bill=_invoices())
def test_a_file_with_any_cells_garbled_decodes_or_gives_a_typed_error(
    data: strategies.DataObject, bill: FakeInvoice
) -> None:
    text = invoice_file(bill).decode()
    rows = list(csv.reader(io.StringIO(text, newline="")))
    # The filled-in columns, so that a garbled cell is one that is read.
    filled = [n for n, cell in enumerate(rows[1]) if cell or rows[-1][n]]
    for _ in range(data.draw(strategies.integers(1, 3))):
        row = data.draw(strategies.integers(0, len(rows) - 1))
        rows[row][data.draw(strategies.sampled_from(filled))] = data.draw(_cells)
    out = io.StringIO()
    csv.writer(out).writerows(rows)
    decoded = decode_invoices(out.getvalue().encode("utf-8", "replace"))
    assert isinstance(decoded, tuple | UndecodableBody)


@given(bill=_invoices())
def test_an_invoice_reads_back_exactly_with_each_charge_rounded_once(
    bill: FakeInvoice,
) -> None:
    decoded = _one(invoice_file(bill))
    unit = Fraction(10 ** exponent(decoded.currency), 100)
    assert decoded.vendor_invoice_no == bill.number
    assert decoded.currency.value == bill.currency
    assert (decoded.invoiced_on, decoded.due_on) == (DAY, DUE)
    assert decoded.stated_total == bill.total_hundredths * unit
    assert len(decoded.lines) == len(bill.lines)
    billed = Fraction(0)
    for number, (line, fake) in enumerate(
        zip(decoded.lines, bill.lines, strict=True), start=1
    ):
        assert line.line_no == number
        assert line.tracking_number == fake.tracking_number
        assert line.billed_weight_g == 1000  # 600 g by volume, by the half kilo
        for charge, made in zip(line.charges, fake.charges, strict=True):
            exact = (made.net_hundredths + made.tax_hundredths) * unit
            billed += exact
            assert charge.charge_code == made.code
            assert charge.exact == exact
            assert abs(charge.amount_minor - exact) <= Fraction(1, 2)
            assert abs(charge.tax_minor - made.tax_hundredths * unit) <= Fraction(1, 2)
            if made.code == WEIGHT_CHARGE:
                assert charge.group == ChargeGroup.CARRIAGE
            else:
                assert charge.group == CHARGE_GROUPS.get(made.code, ChargeGroup.OTHER)
    assert total_gap(decoded) == decoded.stated_total - billed


@given(data=strategies.data(), first=_invoices(), second=_invoices())
def test_an_invoice_reads_the_same_whatever_file_holds_it(
    data: strategies.DataObject, first: FakeInvoice, second: FakeInvoice
) -> None:
    """Two invoices in one file, their rows mixed and the columns moved."""
    other = _invoice("IN8", second.currency, second.total_hundredths, second.lines)
    columns = file_columns("transport")
    own_rows: list[list[dict[str, str]]] = []
    for bill in [first, other]:
        text = invoice_file(bill).decode()
        own_rows.append(list(csv.DictReader(io.StringIO(text, newline=""))))
    out = io.StringIO()
    writer = csv.DictWriter(out, data.draw(strategies.permutations(columns)))
    writer.writeheader()
    while own_rows[0] or own_rows[1]:
        turn = data.draw(strategies.integers(0, 1))
        if not own_rows[turn]:
            turn = 1 - turn
        writer.writerow(own_rows[turn].pop(0))
    decoded = decode_invoices(out.getvalue().encode())
    assert not isinstance(decoded, UndecodableBody), decoded
    by_number = {bill.vendor_invoice_no: bill for bill in decoded}
    assert len(by_number) == 2
    alone = [_one(invoice_file(first)), _one(invoice_file(other))]
    for bill in alone:
        assert by_number[bill.vendor_invoice_no] == bill


def test_a_charge_finer_than_our_unit_is_rounded_half_even() -> None:
    line = _line("FK1", _charge(WEIGHT_CHARGE, 100_050), _charge("FF", 100_150, 50))
    bill = _one(invoice_file(_invoice("IN1", "VND", 200_250, (line,))))
    freight, fuel = bill.lines[0].charges
    assert (freight.exact, freight.amount_minor) == (Fraction(2001, 2), 1000)
    assert (fuel.exact, fuel.amount_minor, fuel.tax_minor) == (1002, 1002, 0)
    # Our rounding is no gap in the carrier's total.
    assert total_gap(bill) == 0


def _refused(body: bytes) -> str:
    decoded = decode_invoices(body)
    assert isinstance(decoded, UndecodableBody), decoded
    return decoded.detail


def test_a_row_we_do_not_read_whole_is_refused() -> None:
    line = _line("FK1", _charge(WEIGHT_CHARGE, 100_000), _charge("FF", 5_000))
    text = invoice_file(_invoice("IN1", "SGD", 105_000, (line,))).decode()
    rows = list(csv.DictReader(io.StringIO(text, newline="")))
    rows[1]["Other Charges 1 Amount"] = "3.00"
    rows[1]["Total amount (incl. VAT)"] = "1053.00"
    out = io.StringIO()
    writer = csv.DictWriter(out, file_columns("transport"))
    writer.writeheader()
    writer.writerows(rows)
    assert _refused(out.getvalue().encode()) == "line 1 does not come to its total"


def test_a_file_without_its_invoices_whole_is_refused() -> None:
    line = _line("FK1", _charge(WEIGHT_CHARGE, 100_000))
    body = invoice_file(_invoice("IN1", "SGD", 100_000, (line,)))
    header, total, only_line = body.splitlines(keepends=True)
    assert "states 0 totals" in _refused(header + only_line)
    assert "states 2 totals" in _refused(header + total + total + only_line)
    assert "has no line" in _refused(header + total)
    assert _refused(header) == "no rows"
    assert "disagree" in _refused(
        header + total + only_line.replace(b"2027-02-04", b"2027-02-05")
    )
    assert "no column 'Currency'" in _refused(body.replace(b",Currency,", b",Valuta,"))


def test_an_invoice_too_large_to_store_is_refused() -> None:
    """Each amount fits; their sum does not."""
    lines = (_line("FK1", _charge("FF", 9 * 10**16)),) * 110
    assert "too large" in _refused(invoice_file(_invoice("IN1", "SGD", 0, lines)))


def test_an_invoice_number_too_long_to_be_one_is_refused() -> None:
    line = _line("FK1", _charge("FF", 5_000))
    body = invoice_file(_invoice("I" * 101, "SGD", 5_000, (line,)))
    assert _refused(body) == "an invoice number of 101 characters"
    _one(invoice_file(_invoice("I" * 100, "SGD", 5_000, (line,))))


@given(bill=_invoices())
def test_an_invoice_is_owed_and_unexplained_for_what_its_lines_come_to(
    bill: FakeInvoice,
) -> None:
    decoded = _one(invoice_file(bill))
    now = datetime(2027, 1, 9, 8, 30, tzinfo=UTC)
    rng = random.Random(1)
    carrier = CarrierCode("carrier")
    entry = invoice_entry(
        CarrierAccountId(new_uuid7(now, rng)),
        carrier,
        decoded,
        Actor(ActorKind.SYSTEM, ActorId("test")),
        now,
        rng,
    )
    billed = billed_minor(decoded)
    if entry is None:
        assert billed == 0
        return
    booked = {line.account: line.amount.amount_minor for line in entry.lines}
    assert booked == {
        CarrierSuspense(carrier): billed,
        CarrierPayable(carrier): -billed,
    }
    assert {line.amount.currency for line in entry.lines} == {decoded.currency}
    assert entry.effective_at == datetime(2027, 1, 5, tzinfo=UTC)
