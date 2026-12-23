"""Issuing and reading invoices (docs/design-payments.md §6).

    order_paid ─▶ invoice_issue (local): lock the order; if its invoice
        exists, nothing to do; else lock the series row, take its next
        number, insert the invoice and its lines, and invoice_issued

One transaction, so a rollback gives the number back and the numbers run
without a gap. Locks are taken order first, then series, always. Kept
apart from `order_create` on purpose: a bug here must not hold back the
order and the capture's ledger entry. No ledger entry: the capture booked
the tax as owed already.
"""

import random
from dataclasses import dataclass
from datetime import datetime

from messaging_kit.outcome import Applied, ConsumerOutcome, Stale
from postgresql_kit.rows import has_row, one_value
from psycopg.rows import class_row

from mor.audit import Actor, ActorKind
from mor.checkout.quotes import read_made_quote
from mor.checkout.sessions import read_address, session_by_id
from mor.db.connect import Connection
from mor.entity import ENTITY, registration_for
from mor.ids import (
    ActorId,
    CountryCode,
    InvoiceId,
    InvoiceSeriesCode,
    OrderId,
    TaxNumber,
    new_uuid7,
)
from mor.invoices.lines import invoice_lines
from mor.invoices.numbering import SERIES, number_text, series_for
from mor.invoices.records import (
    BuyerAddress,
    Invoice,
    InvoiceLine,
    Series,
)
from mor.merchants.store import read_merchant
from mor.messaging.facts import InvoiceIssuedV1
from mor.messaging.store import append_fact
from mor.money.currency import Currency
from mor.orders.store import LockedOrder


ACTOR = Actor(ActorKind.SYSTEM, ActorId("invoice_issue"))


async def _take_number(conn: Connection, series: Series) -> int:
    """The series' next number, under its counter row's lock until the
    caller's transaction ends: a rollback gives the number back. The row is
    made on the series' first use; a conflict means it exists already."""
    await conn.execute(
        """
        INSERT INTO invoice_series (code, next_number) VALUES (%(code)s, 1)
        ON CONFLICT (code) DO NOTHING
        """,
        {"code": series.code},
    )
    number = await one_value(
        conn,
        "SELECT next_number FROM invoice_series WHERE code = %(code)s FOR UPDATE",
        {"code": series.code},
        int,
    )
    await conn.execute(
        "UPDATE invoice_series SET next_number = next_number + 1 WHERE code = %(code)s",
        {"code": series.code},
    )
    return number


async def issue_invoice(
    conn: Connection, order: LockedOrder, now: datetime, rng: random.Random
) -> ConsumerOutcome:
    """Consumer `invoice_issue`, on order_paid, the order locked."""
    issued = await has_row(
        conn, "SELECT 1 FROM invoice WHERE order_id = %(order)s", {"order": order.id}
    )
    if issued:
        return Stale()  # issued already
    quote = await read_made_quote(conn, order.quote_id)
    session = await session_by_id(conn, order.session_id)
    assert session is not None
    address = await read_address(conn, order.address_id)
    assert address is not None
    seller = await read_merchant(conn, order.merchant_id)
    assert seller is not None
    lines = invoice_lines(quote, order.option_no, session.lines)
    total = 0
    for line in lines:
        total += line.amount_minor
    option = quote.options[order.option_no]
    assert total == option.total_minor, (total, option.total_minor)
    series = SERIES[series_for(ENTITY, address.country)]
    number = await _take_number(conn, series)
    registration = registration_for(ENTITY, address.country)
    invoice_id = InvoiceId(new_uuid7(now, rng))
    await conn.execute(
        """
        INSERT INTO invoice
          (id, order_id, series, number, number_text, issued_at, paid_at,
           currency, total_minor, seller_name, seller_address, seller_tax_label,
           seller_tax_id, merchant_legal_name, buyer_name, buyer_line1,
           buyer_line2, buyer_city, buyer_region, buyer_postcode, buyer_country)
        VALUES (%(id)s, %(order_id)s, %(series)s, %(number)s, %(number_text)s,
                %(issued_at)s, %(paid_at)s, %(currency)s, %(total_minor)s,
                %(seller_name)s, %(seller_address)s, %(seller_tax_label)s,
                %(seller_tax_id)s, %(merchant_legal_name)s, %(buyer_name)s,
                %(buyer_line1)s, %(buyer_line2)s, %(buyer_city)s, %(buyer_region)s,
                %(buyer_postcode)s, %(buyer_country)s)
        """,
        {
            "id": invoice_id,
            "order_id": order.id,
            "series": series.code,
            "number": number,
            "number_text": number_text(series, number, now),
            "issued_at": now,
            "paid_at": order.paid_at,
            "currency": quote.currency.value,
            "total_minor": total,
            "seller_name": ENTITY.legal_name,
            "seller_address": ENTITY.address,
            "seller_tax_label": None if registration is None else registration.label,
            "seller_tax_id": None if registration is None else registration.number,
            "merchant_legal_name": seller.legal_name,
            "buyer_name": address.name,
            "buyer_line1": address.line1,
            "buyer_line2": address.line2,
            "buyer_city": address.city,
            "buyer_region": address.region,
            "buyer_postcode": address.postcode,
            "buyer_country": address.country,
        },
    )
    for line_no, line in enumerate(lines):
        await conn.execute(
            """
            INSERT INTO invoice_line
              (invoice_id, line_no, section, description, quantity, amount_minor,
               rule_text, source)
            VALUES (%(invoice_id)s, %(line_no)s, %(section)s, %(description)s,
                    %(quantity)s, %(amount_minor)s, %(rule_text)s, %(source)s)
            """,
            {
                "invoice_id": invoice_id,
                "line_no": line_no,
                "section": line.section.value,
                "description": line.description,
                "quantity": line.quantity,
                "amount_minor": line.amount_minor,
                "rule_text": line.rule_text,
                "source": line.source,
            },
        )
    await append_fact(
        conn,
        InvoiceIssuedV1(
            invoice_id=invoice_id, order_id=order.id, merchant_id=order.merchant_id
        ),
        ACTOR,
        now,
        rng,
    )
    return Applied()


@dataclass(frozen=True, kw_only=True)
class _InvoiceRow:
    id: InvoiceId
    order_id: OrderId
    series: InvoiceSeriesCode
    number: int
    number_text: str
    issued_at: datetime
    paid_at: datetime
    currency: Currency
    total_minor: int
    seller_name: str
    seller_address: str
    seller_tax_label: str | None
    seller_tax_id: TaxNumber | None
    merchant_legal_name: str
    buyer_name: str
    buyer_line1: str
    buyer_line2: str | None
    buyer_city: str
    buyer_region: str | None
    buyer_postcode: str | None
    buyer_country: CountryCode


async def invoice_for_order(conn: Connection, order_id: OrderId) -> Invoice | None:
    """The order's invoice, once issued."""
    async with conn.cursor(row_factory=class_row(_InvoiceRow)) as cur:
        await cur.execute(
            """
            SELECT id, order_id, series, number, number_text, issued_at, paid_at,
                   currency, total_minor, seller_name, seller_address,
                   seller_tax_label, seller_tax_id, merchant_legal_name,
                   buyer_name, buyer_line1, buyer_line2, buyer_city, buyer_region,
                   buyer_postcode, buyer_country
            FROM invoice WHERE order_id = %(order_id)s
            """,
            {"order_id": order_id},
        )
        row = await cur.fetchone()
    if row is None:
        return None
    async with conn.cursor(row_factory=class_row(InvoiceLine)) as cur:
        await cur.execute(
            """
            SELECT section, description, quantity, amount_minor, rule_text,
                   source
            FROM invoice_line WHERE invoice_id = %(invoice_id)s ORDER BY line_no
            """,
            {"invoice_id": row.id},
        )
        lines = await cur.fetchall()
    return Invoice(
        id=row.id,
        order_id=row.order_id,
        series=row.series,
        number=row.number,
        number_text=row.number_text,
        issued_at=row.issued_at,
        paid_at=row.paid_at,
        currency=row.currency,
        total_minor=row.total_minor,
        seller_name=row.seller_name,
        seller_address=row.seller_address,
        seller_tax_label=row.seller_tax_label,
        seller_tax_id=row.seller_tax_id,
        merchant_legal_name=row.merchant_legal_name,
        buyer=BuyerAddress(
            name=row.buyer_name,
            line1=row.buyer_line1,
            line2=row.buyer_line2,
            city=row.buyer_city,
            region=row.buyer_region,
            postcode=row.buyer_postcode,
            country=row.buyer_country,
        ),
        lines=tuple(lines),
    )
