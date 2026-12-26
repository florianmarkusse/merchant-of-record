"""What the carriers bill us, stored raw and then decoded
(docs/design-carrier-invoices.md §3):

    a file a person uploads ─▶ store_inbox (unique per account and body
        hash) + carrier_invoice_inbox_stored
    carrier_invoice_decode (per account): each invoice in the file once by
        the carrier's number, with its lines, booked in the same transaction
        (`carrier_suspense` against `carrier_payable`), and
        carrier_invoice_line_received for each line

The guard against an invoice booked twice is its number, never the body
hash, which only means "these bytes are stored already". The same number with
other content is a `carrier_invoice_conflict` for a person and books nothing.
"""

import random
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from fractions import Fraction

from messaging_kit.outcome import Applied, ConsumerOutcome
from postgresql_kit.rows import fetch_all, has_row, one_row, one_value

from mor.audit import Actor, ActorKind
from mor.carrier_invoices.entries import invoice_entry
from mor.carriers import registry
from mor.carriers.accounts import read_carrier_account
from mor.carriers.port import (
    CHARGE_ROUNDING,
    CarrierCharge,
    CarrierInvoice,
    CarrierInvoiceLine,
    ChargeGroup,
    total_gap,
)
from mor.carriers.records import CarrierAccount
from mor.db.connect import Connection
from mor.ids import (
    ActorId,
    CarrierAccountId,
    CarrierChargeCode,
    CarrierInvoiceId,
    CarrierInvoiceInboxId,
    CarrierInvoiceLineId,
    CarrierInvoiceNo,
    TrackingNumber,
    new_uuid7,
)
from mor.ledger.store import record_entry
from mor.messaging.facts import (
    CarrierInvoiceInboxStoredV1,
    CarrierInvoiceLineReceivedV1,
)
from mor.messaging.store import append_fact
from mor.money.currency import Currency
from mor.vendor_failures import UndecodableBody
from mor.vendor_inbox import (
    AlreadyStored,
    Stored,
    UndecodableInbox,
    UndecodableKind,
    body_sha256,
)


DECODER = Actor(ActorKind.SYSTEM, ActorId("carrier_invoice_decode"))


async def store_inbox(
    conn: Connection,
    account_id: CarrierAccountId,
    body: bytes,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> Stored[CarrierInvoiceInboxId] | AlreadyStored:
    """Keep the raw file and who uploaded it, with the fact that starts the
    decoding. Insert, and a conflict means stored already. Never commits."""
    inbox_id = CarrierInvoiceInboxId(new_uuid7(now, rng))
    inserted = await has_row(
        conn,
        """
        INSERT INTO carrier_invoice_inbox
          (id, account_id, body_sha256, body, actor_kind, actor_id, received_at)
        VALUES (%(id)s, %(account)s, %(body_sha256)s, %(body)s, %(actor_kind)s,
                %(actor_id)s, %(now)s)
        ON CONFLICT (account_id, body_sha256) DO NOTHING
        RETURNING id
        """,
        {
            "id": inbox_id,
            "account": account_id,
            "body_sha256": body_sha256(body),
            "body": body,
            "actor_kind": actor.kind,
            "actor_id": actor.id,
            "now": now,
        },
    )
    if not inserted:
        return AlreadyStored()
    await append_fact(
        conn,
        CarrierInvoiceInboxStoredV1(carrier_account_id=account_id, inbox_id=inbox_id),
        actor,
        now,
        rng,
    )
    return Stored(inbox_id)


# --- the invoice we have ------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class _InvoiceRow:
    id: CarrierInvoiceId
    original_invoice_no: CarrierInvoiceNo | None
    currency: Currency
    stated_numerator: int
    stated_denominator: int
    invoiced_on: date
    due_on: date


@dataclass(frozen=True, kw_only=True)
class _LineRow:
    line_no: int
    tracking_number: TrackingNumber | None
    billed_weight_g: int | None
    description: str


@dataclass(frozen=True, kw_only=True)
class _ChargeRow:
    line_no: int
    charge_group: ChargeGroup
    charge_code: CarrierChargeCode
    name: str
    amount_minor: int
    exact_numerator: int
    exact_denominator: int
    tax_minor: int


@dataclass(frozen=True)
class StoredInvoice:
    id: CarrierInvoiceId
    bill: CarrierInvoice


async def read_invoice(
    conn: Connection, account_id: CarrierAccountId, vendor_invoice_no: CarrierInvoiceNo
) -> StoredInvoice:
    """The invoice stored under this number, as it was decoded."""
    head = await one_row(
        conn,
        """
        SELECT id, original_invoice_no, currency, stated_numerator,
               stated_denominator, invoiced_on, due_on
        FROM carrier_invoice
        WHERE account_id = %(account)s AND vendor_invoice_no = %(number)s
        """,
        {"account": account_id, "number": vendor_invoice_no},
        _InvoiceRow,
    )
    line_rows = await fetch_all(
        conn,
        """
        SELECT line_no, tracking_number, billed_weight_g, description
        FROM carrier_invoice_line WHERE invoice_id = %(invoice)s
        ORDER BY line_no
        """,
        {"invoice": head.id},
        _LineRow,
    )
    charge_rows = await fetch_all(
        conn,
        """
        SELECT l.line_no, c.charge_group, c.charge_code, c.name, c.amount_minor,
               c.exact_numerator, c.exact_denominator, c.tax_minor
        FROM carrier_invoice_charge c
        JOIN carrier_invoice_line l ON l.id = c.line_id
        WHERE l.invoice_id = %(invoice)s
        ORDER BY l.line_no, c.charge_no
        """,
        {"invoice": head.id},
        _ChargeRow,
    )
    charges: dict[int, list[CarrierCharge]] = {}
    for row in charge_rows:
        charges.setdefault(row.line_no, []).append(
            CarrierCharge(
                group=row.charge_group,
                charge_code=row.charge_code,
                name=row.name,
                exact=Fraction(row.exact_numerator, row.exact_denominator),
                amount_minor=row.amount_minor,
                tax_minor=row.tax_minor,
            )
        )
    lines: list[CarrierInvoiceLine] = []
    for row in line_rows:
        lines.append(
            CarrierInvoiceLine(
                line_no=row.line_no,
                tracking_number=row.tracking_number,
                billed_weight_g=row.billed_weight_g,
                description=row.description,
                charges=tuple(charges.get(row.line_no, [])),
            )
        )
    return StoredInvoice(
        head.id,
        CarrierInvoice(
            vendor_invoice_no=vendor_invoice_no,
            original_invoice_no=head.original_invoice_no,
            currency=head.currency,
            stated_total=Fraction(head.stated_numerator, head.stated_denominator),
            invoiced_on=head.invoiced_on,
            due_on=head.due_on,
            lines=tuple(lines),
        ),
    )


def what_differs(ours: CarrierInvoice, sent: CarrierInvoice) -> str:
    """Which parts of an invoice another file gives otherwise, for a person who
    then opens both. Empty only when the two are equal."""
    parts: list[str] = []
    if sent.currency != ours.currency:
        parts.append("the currency")
    if sent.stated_total != ours.stated_total:
        parts.append("the total")
    if sent.invoiced_on != ours.invoiced_on:
        parts.append("the invoice date")
    if sent.due_on != ours.due_on:
        parts.append("the due date")
    if sent.original_invoice_no != ours.original_invoice_no:
        parts.append("the invoice it corrects")
    if len(sent.lines) != len(ours.lines):
        parts.append(f"the number of lines ({len(ours.lines)}, now {len(sent.lines)})")
    # Lines of one place; what one side has more is in the count above.
    for our_line, sent_line in zip(ours.lines, sent.lines, strict=False):
        if our_line != sent_line:
            parts.append(f"line {our_line.line_no}")
    return ", ".join(parts)


# --- storing one --------------------------------------------------------------


async def _insert_invoice(
    conn: Connection,
    account_id: CarrierAccountId,
    bill: CarrierInvoice,
    inbox_id: CarrierInvoiceInboxId,
    now: datetime,
    rng: random.Random,
) -> CarrierInvoiceId | None:
    """None when the number is stored already. Another worker storing the same
    number is waited for, so its whole invoice is there to compare with."""
    invoice_id = CarrierInvoiceId(new_uuid7(now, rng))
    gap = total_gap(bill)
    inserted = await has_row(
        conn,
        """
        INSERT INTO carrier_invoice
          (id, account_id, vendor_invoice_no, original_invoice_no, currency,
           stated_numerator, stated_denominator, gap_numerator, gap_denominator,
           invoiced_on, due_on, inbox_id, recorded_at)
        VALUES (%(id)s, %(account)s, %(vendor_invoice_no)s, %(original_invoice_no)s,
                %(currency)s, %(stated_numerator)s, %(stated_denominator)s,
                %(gap_numerator)s, %(gap_denominator)s, %(invoiced_on)s,
                %(due_on)s, %(inbox)s, %(now)s)
        ON CONFLICT (account_id, vendor_invoice_no) DO NOTHING
        RETURNING id
        """,
        {
            "id": invoice_id,
            "account": account_id,
            "vendor_invoice_no": bill.vendor_invoice_no,
            "original_invoice_no": bill.original_invoice_no,
            "currency": bill.currency,
            "stated_numerator": bill.stated_total.numerator,
            "stated_denominator": bill.stated_total.denominator,
            "gap_numerator": gap.numerator,
            "gap_denominator": gap.denominator,
            "invoiced_on": bill.invoiced_on,
            "due_on": bill.due_on,
            "inbox": inbox_id,
            "now": now,
        },
    )
    return invoice_id if inserted else None


async def _insert_lines(
    conn: Connection,
    account_id: CarrierAccountId,
    invoice_id: CarrierInvoiceId,
    lines: Sequence[CarrierInvoiceLine],
    now: datetime,
    rng: random.Random,
) -> None:
    """Every line with its charges, and the fact that matches it."""
    line_params: list[dict[str, object]] = []
    charge_params: list[dict[str, object]] = []
    line_ids: list[CarrierInvoiceLineId] = []
    for line in lines:
        line_id = CarrierInvoiceLineId(new_uuid7(now, rng))
        line_ids.append(line_id)
        line_params.append(
            {
                "id": line_id,
                "invoice": invoice_id,
                "line_no": line.line_no,
                "tracking_number": line.tracking_number,
                "billed_weight_g": line.billed_weight_g,
                "description": line.description,
            }
        )
        for charge_no, charge in enumerate(line.charges, start=1):
            charge_params.append(
                {
                    "line": line_id,
                    "charge_no": charge_no,
                    "charge_group": charge.group,
                    "charge_code": charge.charge_code,
                    "name": charge.name,
                    "amount_minor": charge.amount_minor,
                    "exact_numerator": charge.exact.numerator,
                    "exact_denominator": charge.exact.denominator,
                    "rounding": CHARGE_ROUNDING,
                    "tax_minor": charge.tax_minor,
                }
            )
    async with conn.cursor() as cur:
        await cur.executemany(
            """
            INSERT INTO carrier_invoice_line
              (id, invoice_id, line_no, tracking_number, billed_weight_g, description)
            VALUES (%(id)s, %(invoice)s, %(line_no)s, %(tracking_number)s,
                    %(billed_weight_g)s, %(description)s)
            """,
            line_params,
        )
        await cur.executemany(
            """
            INSERT INTO carrier_invoice_charge
              (line_id, charge_no, charge_group, charge_code, name, amount_minor,
               exact_numerator, exact_denominator, rounding, tax_minor)
            VALUES (%(line)s, %(charge_no)s, %(charge_group)s, %(charge_code)s,
                    %(name)s, %(amount_minor)s, %(exact_numerator)s,
                    %(exact_denominator)s, %(rounding)s, %(tax_minor)s)
            """,
            charge_params,
        )
    for line_id in line_ids:
        await append_fact(
            conn,
            CarrierInvoiceLineReceivedV1(
                carrier_account_id=account_id, carrier_invoice_line_id=line_id
            ),
            DECODER,
            now,
            rng,
        )


async def _record_conflict(
    conn: Connection,
    account_id: CarrierAccountId,
    sent: CarrierInvoice,
    inbox_id: CarrierInvoiceInboxId,
    now: datetime,
) -> None:
    """A number we have: nothing when it is the same invoice, and otherwise a
    row for a person, once however often the file is read."""
    ours = await read_invoice(conn, account_id, sent.vendor_invoice_no)
    if ours.bill == sent:
        return
    await conn.execute(
        """
        INSERT INTO carrier_invoice_conflict (invoice_id, inbox_id, detail, recorded_at)
        VALUES (%(invoice)s, %(inbox)s, %(detail)s, %(now)s)
        ON CONFLICT (invoice_id, inbox_id) DO NOTHING
        """,
        {
            "invoice": ours.id,
            "inbox": inbox_id,
            "detail": what_differs(ours.bill, sent),
            "now": now,
        },
    )


async def _store_invoice(
    conn: Connection,
    account: CarrierAccount,
    bill: CarrierInvoice,
    inbox_id: CarrierInvoiceInboxId,
    now: datetime,
    rng: random.Random,
) -> None:
    invoice_id = await _insert_invoice(conn, account.id, bill, inbox_id, now, rng)
    if invoice_id is None:
        await _record_conflict(conn, account.id, bill, inbox_id, now)
        return
    await _insert_lines(conn, account.id, invoice_id, bill.lines, now, rng)
    entry = invoice_entry(account.id, account.carrier, bill, DECODER, now, rng)
    if entry is not None:
        await record_entry(conn, entry)


def _number(bill: CarrierInvoice) -> CarrierInvoiceNo:
    return bill.vendor_invoice_no


async def decode_inbox(
    conn: Connection,
    stored_fact: CarrierInvoiceInboxStoredV1,
    now: datetime,
    rng: random.Random,
) -> ConsumerOutcome:
    """Consumer `carrier_invoice_decode`, per account: each invoice in the file
    once, booked as it is stored. Locks nothing: an inbox row never changes,
    and an invoice's insert is its own guard. By number, whatever the file's
    order: two files with the same invoices in another order would otherwise
    each wait for the other's."""
    inbox_id = stored_fact.inbox_id
    body = await one_value(
        conn,
        "SELECT body FROM carrier_invoice_inbox WHERE id = %(id)s",
        {"id": inbox_id},
        bytes,
    )
    account = await read_carrier_account(conn, stored_fact.carrier_account_id)
    assert account is not None, f"no carrier account {stored_fact.carrier_account_id}"
    bills = registry.decode_invoices(account, body)
    if isinstance(bills, UndecodableBody):
        raise UndecodableInbox(UndecodableKind.CARRIER_INVOICES, inbox_id, bills.detail)
    for bill in sorted(bills, key=_number):
        await _store_invoice(conn, account, bill, inbox_id, now, rng)
    return Applied()
