"""Matching a carrier's lines to our shipments (docs/design-carrier-invoices.md
§5, §6): an order is paid and its label booked, the carrier's bill is uploaded,
and the ledger, the clearings and the open cases come out."""

import asyncio
import random
import uuid
from dataclasses import dataclass
from fractions import Fraction

import pytest
from messaging_kit.outcome import Failed, RunResult
from postgresql_kit.connection import transaction
from postgresql_kit.rows import fetch_all, one_value

from mor.carrier_invoices.matching import NotLinked, link_line
from mor.carriers.port import ChargeGroup
from mor.carriers.prices import request_shipping_price
from mor.carriers.records import CarrierTrackingMode, PriceQuestion
from mor.db.connect import connect
from mor.dev_vendors.carrier_invoices import invoice_file
from mor.ids import CarrierInvoiceLineId, CarrierInvoiceNo, CountryCode, ServiceCode
from mor.ledger.account import AccountKind
from mor.markets.store import load_market
from mor.messaging.guard import DuplicateGuard
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.shipments.cancelling import ask_cancel, carrier_has_it, confirm_cancelled
from mor.shipments.records import BookingState
from mor.shipments.store import lock_shipment
from tests.carrier_invoices.support import (
    ECONOMY_VND,
    VND_PER_SGD,
    At,
    Desk,
    balances,
    cut,
    desk_at,
    fake_charge,
    fake_invoice,
    fake_line,
    take,
    upload,
    work,
)
from tests.helpers import count_rows
from tests.payments.support import (
    ACTOR,
    FAT_SALE_KEYED,
    NOW,
    PARCEL,
    Setup,
    approve_at_the_psp,
    drain,
    quoted_session,
    with_setup,
)
from tests.quote.fixtures import live_market
from tests.races import (
    Race,
    new_race,
    run_race,
    turns_from,
    waited_at_a_lock,
    work_until_idle,
)
from tests.shipments.support import (
    CARRIER,
    fault,
    labelled_shipment,
    make_carrier,
    shipment_of_session,
)


# Two of these are above Singapore's limit: tax and the fee for paying it are due
# at the border.
DUTIABLE = Money(30_000, Currency.SGD)
# What the set's express card charges for the parcel: 30.00 freight, 1.00 demand
# surcharge and half as much again for fuel; and its least fee for paying duties.
CARRIAGE = 4_650
DUTY_PAID_FEE = 1_000


def _in_vnd(held_cents: int) -> int:
    return round(Fraction(held_cents, 100) * VND_PER_SGD)


@dataclass(frozen=True, kw_only=True)
class _Case:
    vendor_invoice_no: CarrierInvoiceNo
    charge_group: ChargeGroup
    difference_minor: int
    currency: Currency


async def _cases(desk: Desk) -> list[_Case]:
    async with await connect(desk.url) as conn:
        return await fetch_all(
            conn,
            """
            SELECT i.vendor_invoice_no, v.charge_group, v.difference_minor,
                   v.currency
            FROM variance_case v
            JOIN carrier_invoice_line l ON l.id = v.line_id
            JOIN carrier_invoice i ON i.id = l.invoice_id
            ORDER BY i.vendor_invoice_no, l.line_no, v.charge_group, v.id, l.id, i.id
            """,
            {},
            _Case,
        )


async def _matches(desk: Desk) -> int:
    return await count_rows(desk.url, "SELECT count(*) FROM carrier_invoice_line_match")


async def _clearings(desk: Desk) -> int:
    return await count_rows(desk.url, "SELECT count(*) FROM carrier_invoice_clearing")


async def _matched_facts(desk: Desk) -> int:
    return await count_rows(
        desk.url,
        "SELECT count(*) FROM outbox"
        " WHERE message_type = 'carrier_invoice_line_matched'",
    )


def test_a_bill_in_another_currency_clears_what_the_buyer_paid(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup) -> None:
        desk = desk_at(setup, await make_carrier(setup, CarrierTrackingMode.POLL))
        number = (await labelled_shipment(setup)).tracking_number
        held = await balances(desk)
        assert held[At(AccountKind.SHIPPING_PAYABLE, Currency.SGD)] == -CARRIAGE
        border = -held[At(AccountKind.DUTIES_PAYABLE, Currency.SGD)] - DUTY_PAID_FEE
        assert border > 0

        bill = fake_invoice(
            "IN1",
            fake_line(
                number,
                fake_charge("Weight Charge", 90_000_000),
                fake_charge("FF", 10_000_000),
                fake_charge("DD", 20_000_000),
            ),
            fake_line(number, fake_charge("XX", 100_000_000)),
        )
        await take(desk, invoice_file(bill))

        differences = {
            ChargeGroup.CARRIAGE: 1_000_000 - _in_vnd(CARRIAGE),
            ChargeGroup.DUTY_PAID_FEE: 200_000 - _in_vnd(DUTY_PAID_FEE),
        }
        cases = await _cases(desk)
        assert len(cases) == 3
        for case in cases[:2]:
            assert case.difference_minor == differences[case.charge_group]
            assert case.currency == Currency.VND
        # The tax's exact amount has a part of a cent, which its booked one lacks.
        assert cases[2].charge_group == ChargeGroup.BORDER
        assert abs(cases[2].difference_minor - (1_000_000 - _in_vnd(border))) <= 100
        variance = sum(case.difference_minor for case in cases)

        after = await balances(desk)
        assert At(AccountKind.SHIPPING_PAYABLE, Currency.SGD) not in after
        assert At(AccountKind.DUTIES_PAYABLE, Currency.SGD) not in after
        assert At(AccountKind.CARRIER_SUSPENSE, Currency.VND) not in after
        assert after[At(AccountKind.CARRIER_PAYABLE, Currency.VND)] == -2_200_000
        assert after[At(AccountKind.CARRIER_VARIANCE, Currency.VND)] == variance
        assert after[At(AccountKind.FX_POSITION, Currency.VND)] == 2_200_000 - variance
        assert after[At(AccountKind.FX_POSITION, Currency.SGD)] == -(
            CARRIAGE + DUTY_PAID_FEE + border
        )
        assert await _matches(desk) == await _matched_facts(desk) == 2

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng, price=DUTIABLE))


def test_a_bill_in_the_buyers_currency_clears_without_an_exchange(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup) -> None:
        desk = desk_at(setup, await make_carrier(setup, CarrierTrackingMode.POLL))
        number = (await labelled_shipment(setup)).tracking_number
        exact = fake_line(number, fake_charge("Weight Charge", CARRIAGE))
        bill = fake_invoice("IN1", exact, currency=Currency.SGD)
        await take(desk, invoice_file(bill))
        after = await balances(desk)
        assert At(AccountKind.SHIPPING_PAYABLE, Currency.SGD) not in after
        assert At(AccountKind.CARRIER_SUSPENSE, Currency.SGD) not in after
        assert At(AccountKind.CARRIER_VARIANCE, Currency.SGD) not in after
        assert At(AccountKind.FX_POSITION, Currency.SGD) not in after
        assert await _cases(desk) == []
        assert await _clearings(desk) == 1

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng, price=DUTIABLE))


def test_only_the_first_positive_bill_for_a_group_clears_it(
    database_url: str, rng: random.Random
) -> None:
    """A credit first, then a line that bills nothing, the bill, and a second
    one: weeks later and for the same parcel."""

    async def body(setup: Setup) -> None:
        desk = desk_at(setup, await make_carrier(setup, CarrierTrackingMode.POLL))
        number = (await labelled_shipment(setup)).tracking_number
        for invoice_no, hundredths in (
            ("IN1", -500_000),
            ("IN2", 0),
            ("IN3", 100_000_000),
            ("IN4", 3_000_000),
        ):
            line = fake_line(number, fake_charge("FF", hundredths))
            await take(desk, invoice_file(fake_invoice(invoice_no, line)))
        await take(desk, invoice_file(fake_invoice("IN5", fake_line(number))))
        assert await _cases(desk) == [
            _Case(
                vendor_invoice_no=CarrierInvoiceNo("IN1"),
                charge_group=ChargeGroup.CARRIAGE,
                difference_minor=-5_000,
                currency=Currency.VND,
            ),
            _Case(
                vendor_invoice_no=CarrierInvoiceNo("IN3"),
                charge_group=ChargeGroup.CARRIAGE,
                difference_minor=1_000_000 - ECONOMY_VND,
                currency=Currency.VND,
            ),
            _Case(
                vendor_invoice_no=CarrierInvoiceNo("IN4"),
                charge_group=ChargeGroup.CARRIAGE,
                difference_minor=30_000,
                currency=Currency.VND,
            ),
        ]
        assert await _clearings(desk) == 1
        assert await _matches(desk) == 5
        entries = await count_rows(
            desk.url,
            "SELECT count(*) FROM journal_entry"
            " WHERE idempotency_key LIKE 'carrier-line:%%'",
        )
        assert entries == 3
        after = await balances(desk)
        assert At(AccountKind.CARRIER_SUSPENSE, Currency.VND) not in after

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


def test_a_charge_we_do_not_know_and_a_line_that_is_nobodys(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        desk = desk_at(setup, await make_carrier(setup, CarrierTrackingMode.POLL))
        number = (await labelled_shipment(setup)).tracking_number
        bill = fake_invoice(
            "IN1",
            fake_line(number, fake_charge("ZQ", 700_000)),
            fake_line("FK-not-ours", fake_charge("FF", 200_000)),
            fake_line(None, fake_charge("FF", 100_000)),
        )
        await take(desk, invoice_file(bill))
        assert await _cases(desk) == [
            _Case(
                vendor_invoice_no=CarrierInvoiceNo("IN1"),
                charge_group=ChargeGroup.OTHER,
                difference_minor=7_000,
                currency=Currency.VND,
            )
        ]
        assert await _clearings(desk) == 0
        assert await _matches(desk) == 1
        after = await balances(desk)
        assert after[At(AccountKind.CARRIER_SUSPENSE, Currency.VND)] == 3_000
        assert after[At(AccountKind.CARRIER_VARIANCE, Currency.VND)] == 7_000

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


def test_a_bill_in_a_currency_the_quote_has_no_rate_for_waits_for_a_person(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup) -> None:
        desk = desk_at(setup, await make_carrier(setup, CarrierTrackingMode.POLL))
        number = (await labelled_shipment(setup)).tracking_number
        line = fake_line(number, fake_charge("FF", 100_000))
        bill = fake_invoice("IN1", line, currency=Currency.KRW)
        await take(desk, invoice_file(bill))
        assert await _matches(desk) == 0
        after = await balances(desk)
        assert after[At(AccountKind.CARRIER_SUSPENSE, Currency.KRW)] == 1_000
        # And the shipment's other lines are matched as ever.
        await take(desk, invoice_file(fake_invoice("IN2", line)))
        assert await _matches(desk) == 1

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


@pytest.mark.parametrize(
    "guard", [DuplicateGuard.VENDOR_CONSTRAINT, DuplicateGuard.COMPENSABLE]
)
def test_a_bill_read_before_its_label_is_ours_is_matched_once_it_is(
    database_url: str, guard: DuplicateGuard, rng: random.Random
) -> None:
    """The answer to the booking is lost, and the carrier bills the label it
    made. Sent again, that label is ours, or one of two and the one we cancel:
    then its line is the shipment's and clears nothing."""

    async def body(setup: Setup) -> None:
        carrier = await make_carrier(setup, CarrierTrackingMode.POLL, guard)
        desk = desk_at(setup, carrier)
        await fault(setup, "timeout_after_work")
        await approve_at_the_psp(setup)
        await work(desk)
        assert (await shipment_of_session(setup)).booking_state == BookingState.BOOKING
        (early,) = await cut(desk, base=carrier.base)
        await take(desk, early)
        assert await _matches(desk) == 0

        await drain(setup)
        shipment = await shipment_of_session(setup)
        assert shipment.booking_state == BookingState.LABELLED
        assert await _matches(desk) == 1
        (case,) = await _cases(desk)
        billed = -(await balances(desk))[At(AccountKind.CARRIER_PAYABLE, Currency.VND)]
        match guard:
            case DuplicateGuard.VENDOR_CONSTRAINT:
                assert await _clearings(desk) == 1
                assert case.difference_minor == billed - ECONOMY_VND
            case DuplicateGuard.COMPENSABLE:
                assert await _clearings(desk) == 0
                assert case.difference_minor == billed
                # The kept label's own bill clears it.
                for file in await cut(desk, base=carrier.base):
                    await take(desk, file)
                assert await _clearings(desk) == 1
            case DuplicateGuard.NONE:
                raise AssertionError("not among the cases")
        after = await balances(desk)
        assert At(AccountKind.CARRIER_SUSPENSE, Currency.VND) not in after

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


def test_a_bill_as_the_carrier_priced_it_leaves_no_carriage_difference(
    database_url: str,
    rng: random.Random,
) -> None:
    """The buyer paid in Singapore dollars, each part rounded up to a cent."""

    async def body(setup: Setup) -> None:
        carrier = await make_carrier(setup, CarrierTrackingMode.POLL)
        desk = desk_at(setup, carrier)
        service = ServiceCode("exp")
        async with await connect(setup.url) as conn, transaction(conn):
            await load_market(conn, live_market(), "test", ACTOR, NOW, setup.rng)
            await request_shipping_price(
                conn,
                PriceQuestion(
                    carrier=CARRIER,
                    service=service,
                    origin=CountryCode("VN"),
                    destination=CountryCode("SG"),
                    parcel=PARCEL,
                ),
                ACTOR,
                NOW,
                setup.rng,
            )
        await work(desk)
        quoted = await quoted_session(
            setup.url, setup.shop.merchant_id, DUTIABLE, setup.rng, service=service
        )
        setup.session_id = quoted.session_id
        setup.option = quoted.option
        assert quoted.option == "live:exp"
        await labelled_shipment(setup)
        for file in await cut(desk, base=carrier.base):
            await take(desk, file)
        groups = [case.charge_group for case in await _cases(desk)]
        assert groups
        assert ChargeGroup.CARRIAGE not in groups
        assert await _clearings(desk) == 3

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


async def _worker(setup: Setup, race: Race, results: list[RunResult]) -> None:
    async with await connect(setup.url, open_connection=race.open_connection) as conn:
        http = setup.wired.http
        await work_until_idle(conn, http, setup.clock[0], setup.rng, results)


def test_two_workers_matching_one_shipments_lines_clear_it_once(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup) -> None:
        desk = desk_at(setup, await make_carrier(setup, CarrierTrackingMode.POLL))
        number = (await labelled_shipment(setup)).tracking_number
        waited = 0
        for turn in range(6):
            for part in range(2):
                line = fake_line(number, fake_charge("FF", 100_000_000))
                bill = fake_invoice(f"IN{turn}-{part}", line)
                assert (await upload(desk, invoice_file(bill))).status_code == 303
            race = new_race(turns_from(setup.rng))

            results: list[RunResult] = []
            await run_race(
                desk.url,
                race,
                [_worker(setup, race, results), _worker(setup, race, results)],
            )
            for result in results:
                assert not isinstance(result, Failed), result
            waited += waited_at_a_lock(race)
            await work(desk)
            assert await _clearings(desk) == 1
            assert await _matches(desk) == await _matched_facts(desk) == 2 * turn + 2
        assert waited > 0, "the two never met"
        after = await balances(desk)
        assert At(AccountKind.CARRIER_SUSPENSE, Currency.VND) not in after

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


# --- a label cancelled ----------------------------------------------------------


async def _ask_to_cancel(setup: Setup) -> None:
    shipment = await shipment_of_session(setup)
    async with await connect(setup.url) as conn, transaction(conn):
        await ask_cancel(conn, shipment.id, ACTOR, setup.clock[0], setup.rng)


def _nothing_held(after: dict[At, int]) -> bool:
    return (
        At(AccountKind.SHIPPING_PAYABLE, Currency.SGD) not in after
        and At(AccountKind.DUTIES_PAYABLE, Currency.SGD) not in after
        and At(AccountKind.REFUND_PAYABLE, Currency.SGD) not in after
    )


@pytest.mark.parametrize("cancelled_first", [True, False])
def test_the_bill_of_a_cancelled_label_clears_nothing_and_is_ours_to_dispute(
    database_url: str, cancelled_first: bool, rng: random.Random
) -> None:
    """Billed before it was cancelled, what the line cleared is held again, for the
    buyer, and becomes a case beside the difference's."""

    async def body(setup: Setup) -> None:
        carrier = await make_carrier(setup, CarrierTrackingMode.PUSH_FAT)
        desk = desk_at(setup, carrier)
        number = (await labelled_shipment(setup)).tracking_number
        charges = (fake_charge("FF", 100_000_000), fake_charge("DD", 20_000_000))
        body_of = invoice_file(fake_invoice("IN1", fake_line(number, *charges)))
        if cancelled_first:
            await _ask_to_cancel(setup)
            await drain(setup)
            await take(desk, body_of)
        else:
            await take(desk, body_of)
            assert await _clearings(desk) == 2
            await _ask_to_cancel(setup)
        await drain(setup)
        ended = await shipment_of_session(setup)
        assert ended.booking_state == BookingState.CANCELLED

        after = await balances(desk)
        assert _nothing_held(after)
        assert after[At(AccountKind.CARRIER_PAYABLE, Currency.VND)] == -1_200_000
        assert after[At(AccountKind.CARRIER_VARIANCE, Currency.VND)] == 1_200_000
        assert At(AccountKind.FX_POSITION, Currency.VND) not in after
        assert At(AccountKind.FX_POSITION, Currency.SGD) not in after
        billed: dict[ChargeGroup, int] = {}
        for case in await _cases(desk):
            billed[case.charge_group] = (
                billed.get(case.charge_group, 0) + case.difference_minor
            )
        assert billed == {
            ChargeGroup.CARRIAGE: 1_000_000,
            ChargeGroup.DUTY_PAID_FEE: 200_000,
        }
        assert await _clearings(desk) == (0 if cancelled_first else 2)

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng, price=DUTIABLE))


@pytest.mark.parametrize("in_time", [True, False])
def test_a_line_waits_until_the_carrier_answers_the_cancelling(
    database_url: str, in_time: bool, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        carrier = await make_carrier(
            setup, CarrierTrackingMode.PUSH_FAT, DuplicateGuard.NONE
        )
        desk = desk_at(setup, carrier)
        shipment = await labelled_shipment(setup)
        await _ask_to_cancel(setup)
        line = fake_line(shipment.tracking_number, fake_charge("FF", 100_000_000))
        unnamed = fake_line(None, fake_charge("FF", 100_000))
        await take(desk, invoice_file(fake_invoice("IN1", line, unnamed)))
        assert await _matches(desk) == 0
        async with await connect(setup.url) as conn, transaction(conn):
            line_id = await one_value(
                conn,
                "SELECT id FROM carrier_invoice_line WHERE tracking_number IS NULL",
                {},
                uuid.UUID,
            )
            linked = await link_line(
                conn,
                await lock_shipment(conn, shipment.id),
                CarrierInvoiceLineId(line_id),
                ACTOR,
                setup.clock[0],
                setup.rng,
            )
        assert linked == NotLinked("being_cancelled")

        step = confirm_cancelled if in_time else carrier_has_it
        async with await connect(setup.url) as conn, transaction(conn):
            await step(conn, shipment.id, ACTOR, setup.clock[0], setup.rng)
        await drain(setup)
        assert await _matches(desk) == 1
        assert await _clearings(desk) == (0 if in_time else 1)

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))
