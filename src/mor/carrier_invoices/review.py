"""What a person reviews of the carriers' invoices
(docs/design-carrier-invoices.md §7): the newest ones with what they come to,
and the numbers that came again with other content.

Persistence functions take the connection first and never commit.
"""

from dataclasses import dataclass
from datetime import date, datetime

from postgresql_kit.rows import fetch_all

from mor.db.connect import Connection
from mor.ids import (
    CarrierAccountId,
    CarrierCode,
    CarrierInvoiceId,
    CarrierInvoiceNo,
)
from mor.money.currency import Currency


@dataclass(frozen=True)
class AccountChoice:
    """A carrier account whose invoices can be uploaded."""

    id: CarrierAccountId
    carrier: CarrierCode


async def invoicing_accounts(conn: Connection) -> list[AccountChoice]:
    return await fetch_all(
        conn,
        "SELECT id, carrier FROM carrier_account ORDER BY carrier",
        {},
        AccountChoice,
    )


@dataclass(frozen=True, kw_only=True)
class InvoiceSummary:
    """`billed_minor`: what its lines come to, as booked. The gap is the stated
    total less their exact sum, in minor units (`mor.carriers.port.total_gap`)."""

    id: CarrierInvoiceId
    carrier: CarrierCode
    vendor_invoice_no: CarrierInvoiceNo
    original_invoice_no: CarrierInvoiceNo | None
    currency: Currency
    billed_minor: int
    gap_numerator: int
    gap_denominator: int
    lines: int
    invoiced_on: date
    due_on: date
    recorded_at: datetime


async def recent_invoices(conn: Connection, limit: int) -> list[InvoiceSummary]:
    """The newest by the carrier's date first."""
    return await fetch_all(
        conn,
        """
        SELECT i.id, a.carrier, i.vendor_invoice_no, i.original_invoice_no,
               i.currency,
               (SELECT coalesce(sum(c.amount_minor), 0)::bigint
                FROM carrier_invoice_line l
                JOIN carrier_invoice_charge c ON c.line_id = l.id
                WHERE l.invoice_id = i.id) AS billed_minor,
               i.gap_numerator, i.gap_denominator,
               (SELECT count(*) FROM carrier_invoice_line l
                WHERE l.invoice_id = i.id) AS lines,
               i.invoiced_on, i.due_on, i.recorded_at
        FROM carrier_invoice i
        JOIN carrier_account a ON a.id = i.account_id
        ORDER BY i.invoiced_on DESC, i.recorded_at DESC, i.id DESC
        LIMIT %(limit)s
        """,
        {"limit": limit},
        InvoiceSummary,
    )


@dataclass(frozen=True, kw_only=True)
class ConflictRow:
    """An invoice we have that a later file gives otherwise."""

    carrier: CarrierCode
    vendor_invoice_no: CarrierInvoiceNo
    detail: str
    uploaded_by: str
    received_at: datetime  # the later file


async def recent_conflicts(conn: Connection, limit: int) -> list[ConflictRow]:
    return await fetch_all(
        conn,
        """
        SELECT a.carrier, i.vendor_invoice_no, x.detail, b.actor_id AS uploaded_by,
               b.received_at
        FROM carrier_invoice_conflict x
        JOIN carrier_invoice i ON i.id = x.invoice_id
        JOIN carrier_account a ON a.id = i.account_id
        JOIN carrier_invoice_inbox b ON b.id = x.inbox_id
        ORDER BY x.recorded_at DESC, x.invoice_id DESC, x.inbox_id DESC
        LIMIT %(limit)s
        """,
        {"limit": limit},
        ConflictRow,
    )
