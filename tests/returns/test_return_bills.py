"""What the carrier bills for a return is the merchant's, decided as it is matched
(docs/design-refunds.md §8); what cannot be passed on waits for a person."""

import random
from dataclasses import dataclass

from postgresql_kit.rows import fetch_all, has_row

from mor.carrier_invoices.records import VarianceBearer, VarianceCause
from mor.db.connect import connect
from mor.ids import ShipmentId
from mor.money.currency import Currency
from tests.carrier_invoices.support import (
    cut,
    desk_at,
    fake_charge,
    fake_invoice,
    fake_line,
    one_file,
    take,
)
from tests.payments.support import Setup
from tests.returns.support import Sold, asked, depot, sent_parcel, with_sold
from tests.shipments.support import shipment_of_session


@dataclass(frozen=True, kw_only=True)
class _Case:
    difference: int
    bearer: VarianceBearer | None
    cause: VarianceCause | None
    merchants: int | None
    currency: Currency | None


async def _cases(setup: Setup, shipment_id: ShipmentId) -> list[_Case]:
    async with await connect(setup.url) as conn:
        return await fetch_all(
            conn,
            """
            SELECT c.difference_minor AS difference, d.bearer, d.cause,
                   d.merchant_amount_minor AS merchants,
                   d.merchant_currency AS currency
            FROM variance_case c
            LEFT JOIN variance_decision d ON d.case_id = c.id
            WHERE c.shipment_id = %(shipment)s
            ORDER BY c.id, d.number
            """,
            {"shipment": shipment_id},
            _Case,
        )


def test_a_returns_bill_is_charged_to_the_merchant(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        return_id = await asked(setup, sold)
        parcel = await sent_parcel(setup, return_id)
        desk = desk_at(setup, sold.carrier)
        for file in await cut(desk, base=sold.carrier.base):
            await take(desk, file)
        cases = await _cases(setup, parcel.id)
        assert cases
        for case in cases:
            assert case.difference > 0
            assert case.bearer == VarianceBearer.MERCHANT
            assert case.cause == VarianceCause.RETURN_LABEL
            assert case.merchants is not None
            assert case.merchants > 0
        # The bill of the parcel to the buyer clears what the buyer paid, as ever.
        outbound = await shipment_of_session(setup)
        async with await connect(setup.url) as conn:
            assert await has_row(
                conn,
                "SELECT 1 FROM carrier_invoice_line_match"
                " WHERE shipment_id = %(shipment)s",
                {"shipment": outbound.id},
            )
        for case in await _cases(setup, outbound.id):
            assert case.cause != VarianceCause.RETURN_LABEL

    with_sold(database_url, depot(), body, rng)


def test_a_credit_above_what_the_merchant_was_charged_waits_for_a_person(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup, sold: Sold) -> None:
        return_id = await asked(setup, sold)
        parcel = await sent_parcel(setup, return_id)
        credit = fake_invoice(
            "R-1",
            fake_line(parcel.tracking_number, fake_charge("freight", -5_000_000)),
        )
        await take(desk_at(setup, sold.carrier), one_file([credit]))
        cases = await _cases(setup, parcel.id)
        assert [(case.difference, case.bearer) for case in cases] == [(-50_000, None)]

    with_sold(database_url, depot(), body, rng)
