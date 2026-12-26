"""What a person reviews of the carriers' invoices
(docs/design-carrier-invoices.md §7): the newest ones with what they come to and
how much of it nothing explains, the numbers that came again with other content,
what we owe each carrier; one invoice's lines; the differences nobody decided and
one of them; and what buyers paid that no carrier billed.

Persistence functions take the connection first and never commit.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime

from postgresql_kit.rows import fetch_all, fetch_one, one_value

from mor.carrier_invoices.clearing import held_group_of
from mor.carrier_invoices.records import VarianceBearer, VarianceCause
from mor.carriers.port import ChargeGroup
from mor.db.connect import Connection
from mor.ids import (
    ActorId,
    CarrierAccountId,
    CarrierCode,
    CarrierInvoiceId,
    CarrierInvoiceLineId,
    CarrierInvoiceNo,
    ShipmentId,
    TrackingNumber,
    VarianceCaseId,
)
from mor.markets.records import Collector
from mor.money.currency import Currency
from mor.quote.groups import PartKind
from mor.shipments.records import BookingState, ShipmentMilestone, TrackingStatus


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
    """`billed_minor`: what its lines come to, as booked; `unexplained_minor`: what
    those still in suspense do. The gap is the stated
    total less their exact sum, in minor units (`mor.carriers.port.total_gap`)."""

    id: CarrierInvoiceId
    carrier: CarrierCode
    vendor_invoice_no: CarrierInvoiceNo
    original_invoice_no: CarrierInvoiceNo | None
    currency: Currency
    billed_minor: int
    unexplained_minor: int
    unexplained_lines: int
    gap_numerator: int
    gap_denominator: int
    lines: int
    invoiced_on: date
    due_on: date
    recorded_at: datetime


# A line is in suspense until it is matched or taken.
_SUMMARY = """
SELECT i.id, a.carrier, i.vendor_invoice_no, i.original_invoice_no, i.currency,
       t.billed_minor, t.unexplained_minor, t.unexplained_lines,
       i.gap_numerator, i.gap_denominator, t.lines, i.invoiced_on, i.due_on,
       i.recorded_at
FROM carrier_invoice i
JOIN carrier_account a ON a.id = i.account_id
CROSS JOIN LATERAL (
  SELECT count(*) AS lines,
         coalesce(sum(b.billed_minor), 0)::bigint AS billed_minor,
         count(*) FILTER (WHERE b.unexplained) AS unexplained_lines,
         coalesce(sum(b.billed_minor) FILTER (WHERE b.unexplained), 0)::bigint
           AS unexplained_minor
  FROM (
    SELECT (SELECT coalesce(sum(c.amount_minor), 0)
            FROM carrier_invoice_charge c WHERE c.line_id = l.id) AS billed_minor,
           NOT EXISTS (SELECT 1 FROM carrier_invoice_line_match m
                       WHERE m.line_id = l.id)
           AND NOT EXISTS (SELECT 1 FROM carrier_invoice_line_taken x
                           WHERE x.line_id = l.id) AS unexplained
    FROM carrier_invoice_line l WHERE l.invoice_id = i.id
  ) b
) t
"""


async def recent_invoices(conn: Connection, limit: int) -> list[InvoiceSummary]:
    """The newest by the carrier's date first."""
    return await fetch_all(
        conn,
        f"""
        {_SUMMARY}
        ORDER BY i.invoiced_on DESC, i.recorded_at DESC, i.id DESC
        LIMIT %(limit)s
        """,
        {"limit": limit},
        InvoiceSummary,
    )


async def read_invoice(
    conn: Connection, invoice_id: CarrierInvoiceId
) -> InvoiceSummary | None:
    return await fetch_one(
        conn,
        f"{_SUMMARY} WHERE i.id = %(invoice)s",
        {"invoice": invoice_id},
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


@dataclass(frozen=True, kw_only=True)
class CarrierBalance:
    """Debit positive: what we owe is negative."""

    carrier: CarrierCode
    currency: Currency
    payable_minor: int
    suspense_minor: int
    variance_minor: int


async def carrier_balances(conn: Connection) -> list[CarrierBalance]:
    return await fetch_all(
        conn,
        """
        SELECT l.account_scope AS carrier, l.currency,
               coalesce(sum(l.amount_minor)
                 FILTER (WHERE l.account_kind = 'carrier_payable'), 0)::bigint
                 AS payable_minor,
               coalesce(sum(l.amount_minor)
                 FILTER (WHERE l.account_kind = 'carrier_suspense'), 0)::bigint
                 AS suspense_minor,
               coalesce(sum(l.amount_minor)
                 FILTER (WHERE l.account_kind = 'carrier_variance'), 0)::bigint
                 AS variance_minor
        FROM journal_line l
        WHERE l.account_kind IN
              ('carrier_payable', 'carrier_suspense', 'carrier_variance')
        GROUP BY l.account_scope, l.currency
        ORDER BY l.account_scope, l.currency
        """,
        {},
        CarrierBalance,
    )


# --- one invoice --------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class LineRow:
    """A line, and what explains it: its shipment, or a person who took it as
    ours, or nothing yet."""

    id: CarrierInvoiceLineId
    line_no: int
    tracking_number: TrackingNumber | None
    description: str
    billed_weight_g: int | None
    shipment_id: ShipmentId | None
    our_weight_g: int | None
    matched_by: ActorId | None
    taken_cause: VarianceCause | None
    taken_note: str | None
    taken_by: ActorId | None


async def invoice_lines(
    conn: Connection, invoice_id: CarrierInvoiceId, limit: int
) -> list[LineRow]:
    """Unexplained ones first, then in the invoice's order."""
    return await fetch_all(
        conn,
        """
        SELECT l.id, l.line_no, l.tracking_number, l.description, l.billed_weight_g,
               m.shipment_id, s.weight_g AS our_weight_g, m.actor_id AS matched_by,
               t.cause AS taken_cause, t.note AS taken_note, t.actor_id AS taken_by
        FROM carrier_invoice_line l
        LEFT JOIN carrier_invoice_line_match m ON m.line_id = l.id
        LEFT JOIN shipment s ON s.id = m.shipment_id
        LEFT JOIN carrier_invoice_line_taken t ON t.line_id = l.id
        WHERE l.invoice_id = %(invoice)s
        ORDER BY (m.line_id IS NULL AND t.line_id IS NULL) DESC, l.line_no, l.id
        LIMIT %(limit)s
        """,
        {"invoice": invoice_id, "limit": limit},
        LineRow,
    )


@dataclass(frozen=True, kw_only=True)
class GroupRow:
    """What a line bills for one group; what it cleared of what the buyer paid,
    as held and in the invoice's currency; and the case its difference opened,
    with who bears it by the decision in force."""

    line_id: CarrierInvoiceLineId
    charge_group: ChargeGroup
    billed_minor: int
    held_minor: int | None
    held_currency: Currency | None
    cleared_minor: int | None
    case_id: VarianceCaseId | None
    difference_minor: int | None
    bearer: VarianceBearer | None
    undone_case_id: VarianceCaseId | None  # what it cleared, its label cancelled since


async def line_groups(
    conn: Connection, line_ids: Sequence[CarrierInvoiceLineId]
) -> list[GroupRow]:
    return await fetch_all(
        conn,
        """
        WITH billed AS (
          SELECT c.line_id, c.charge_group,
                 sum(c.amount_minor)::bigint AS billed_minor
          FROM carrier_invoice_charge c WHERE c.line_id = ANY(%(lines)s)
          GROUP BY c.line_id, c.charge_group
        )
        SELECT b.line_id, b.charge_group, b.billed_minor, k.held_minor,
               k.held_currency, k.cleared_minor, v.id AS case_id,
               v.difference_minor,
               (SELECT d.bearer FROM variance_decision d WHERE d.case_id = v.id
                ORDER BY d.number DESC LIMIT 1) AS bearer,
               u.id AS undone_case_id
        FROM billed b
        LEFT JOIN carrier_invoice_line_match m ON m.line_id = b.line_id
        LEFT JOIN carrier_invoice_clearing k
          ON k.shipment_id = m.shipment_id AND k.charge_group = b.charge_group
         AND k.line_id = b.line_id
        LEFT JOIN variance_case v
          ON v.line_id = b.line_id AND v.charge_group = b.charge_group
         AND NOT v.of_cancelled
        LEFT JOIN variance_case u
          ON u.line_id = b.line_id AND u.charge_group = b.charge_group
         AND u.of_cancelled
        ORDER BY b.line_id, b.charge_group
        """,
        {"lines": list(line_ids)},
        GroupRow,
    )


# --- differences --------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class CaseRow:
    """A case beside its line, its shipment and its merchant."""

    id: VarianceCaseId
    invoice_id: CarrierInvoiceId
    carrier: CarrierCode
    vendor_invoice_no: CarrierInvoiceNo
    line_no: int
    description: str
    charge_group: ChargeGroup
    difference_minor: int
    currency: Currency
    shipment_id: ShipmentId
    merchant_name: str
    our_weight_g: int
    billed_weight_g: int | None
    opened_at: datetime


_CASE = """
SELECT v.id, i.id AS invoice_id, a.carrier, i.vendor_invoice_no, l.line_no,
       l.description, v.charge_group, v.difference_minor, v.currency,
       v.shipment_id, m.display_name AS merchant_name, s.weight_g AS our_weight_g,
       l.billed_weight_g, v.opened_at
FROM variance_case v
JOIN carrier_invoice_line l ON l.id = v.line_id
JOIN carrier_invoice i ON i.id = l.invoice_id
JOIN carrier_account a ON a.id = i.account_id
JOIN shipment s ON s.id = v.shipment_id
JOIN order_ o ON o.id = s.order_id
JOIN merchant m ON m.id = o.merchant_id
"""


async def open_cases(conn: Connection, limit: int) -> list[CaseRow]:
    """Those nobody decided, the largest first in each currency."""
    return await fetch_all(
        conn,
        f"""
        {_CASE}
        WHERE NOT EXISTS (SELECT 1 FROM variance_decision d WHERE d.case_id = v.id)
        ORDER BY v.currency, abs(v.difference_minor) DESC, v.id
        LIMIT %(limit)s
        """,
        {"limit": limit},
        CaseRow,
    )


async def read_case(conn: Connection, case_id: VarianceCaseId) -> CaseRow | None:
    return await fetch_one(
        conn, f"{_CASE} WHERE v.id = %(case)s", {"case": case_id}, CaseRow
    )


async def count_open_cases(conn: Connection) -> int:
    return await one_value(
        conn,
        """
        SELECT count(*) FROM variance_case v
        WHERE NOT EXISTS (SELECT 1 FROM variance_decision d WHERE d.case_id = v.id)
        """,
        {},
        int,
    )


@dataclass(frozen=True, kw_only=True)
class OpenGroup:
    """An invoice's open cases of one group, for the form that decides the small
    ones together."""

    invoice_id: CarrierInvoiceId
    carrier: CarrierCode
    vendor_invoice_no: CarrierInvoiceNo
    currency: Currency
    charge_group: ChargeGroup
    cases: int


async def open_groups(conn: Connection, limit: int) -> list[OpenGroup]:
    """The newest invoices first."""
    return await fetch_all(
        conn,
        """
        SELECT i.id AS invoice_id, a.carrier, i.vendor_invoice_no, i.currency,
               v.charge_group, count(*) AS cases
        FROM variance_case v
        JOIN carrier_invoice_line l ON l.id = v.line_id
        JOIN carrier_invoice i ON i.id = l.invoice_id
        JOIN carrier_account a ON a.id = i.account_id
        WHERE NOT EXISTS (SELECT 1 FROM variance_decision d WHERE d.case_id = v.id)
        GROUP BY i.id, a.carrier, v.charge_group
        ORDER BY i.invoiced_on DESC, i.id DESC, v.charge_group, a.carrier
        LIMIT %(limit)s
        """,
        {"limit": limit},
        OpenGroup,
    )


@dataclass(frozen=True, kw_only=True)
class DecisionRow:
    number: int
    bearer: VarianceBearer
    cause: VarianceCause
    note: str
    merchant_amount_minor: int | None
    merchant_currency: Currency | None
    actor_id: ActorId
    decided_at: datetime


async def case_decisions(
    conn: Connection, case_id: VarianceCaseId
) -> list[DecisionRow]:
    """The one in force first."""
    return await fetch_all(
        conn,
        """
        SELECT number, bearer, cause, note, merchant_amount_minor,
               merchant_currency, actor_id, decided_at
        FROM variance_decision WHERE case_id = %(case)s ORDER BY number DESC
        """,
        {"case": case_id},
        DecisionRow,
    )


# --- held and never billed ----------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class HeldRow:
    shipment_id: ShipmentId
    merchant_name: str
    carrier: CarrierCode
    charge_group: ChargeGroup
    held_minor: int
    currency: Currency
    delivered_at: datetime


async def held_unbilled(
    conn: Connection, delivered_before: datetime, limit: int
) -> list[HeldRow]:
    """What the buyers of parcels delivered before then paid for a group that no
    line has cleared, the longest ago first. Not of a cancelled order, whose buyer
    got it back, nor of a return, for which nobody paid us."""
    kinds: list[str] = []
    collectors: list[str | None] = []
    groups: list[str] = []
    for kind in PartKind:
        for collector in (*Collector, None):
            group = held_group_of(kind, collector)
            if group is not None:
                kinds.append(kind.value)
                collectors.append(None if collector is None else collector.value)
                groups.append(group.value)
    return await fetch_all(
        conn,
        """
        WITH held_for AS (
          SELECT g.kind, g.collector, g.charge_group
          FROM unnest(%(kinds)s::quote_part_kind[],
                      %(collectors)s::landed_collector[],
                      %(groups)s::carrier_charge_group[])
            AS g (kind, collector, charge_group)
        ), delivered AS (
          SELECT s.id, s.order_id, s.carrier, max(e.occurred_at) AS delivered_at
          FROM shipment s
          JOIN shipment_milestone e
            ON e.shipment_id = s.id AND e.milestone = %(milestone)s
          WHERE s.tracking_status = %(status)s
            AND s.booking_state <> %(cancelled)s AND s.return_id IS NULL
          GROUP BY s.id
        )
        SELECT d.id AS shipment_id, m.display_name AS merchant_name, d.carrier,
               h.charge_group, sum(p.amount_minor)::bigint AS held_minor,
               q.currency, d.delivered_at
        FROM delivered d
        JOIN order_ o ON o.id = d.order_id
        JOIN merchant m ON m.id = o.merchant_id
        JOIN quote q ON q.id = o.quote_id
        JOIN quote_part p ON p.quote_id = o.quote_id AND p.option_no = o.option_no
        JOIN held_for h ON h.kind = p.kind
                       AND h.collector IS NOT DISTINCT FROM p.collector
        WHERE d.delivered_at < %(before)s
          AND NOT EXISTS (SELECT 1 FROM carrier_invoice_clearing c
                          WHERE c.shipment_id = d.id
                            AND c.charge_group = h.charge_group)
        GROUP BY d.id, m.display_name, d.carrier, h.charge_group, q.currency,
                 d.delivered_at
        HAVING sum(p.amount_minor) <> 0
        ORDER BY d.delivered_at, d.id, h.charge_group, m.display_name, d.carrier,
                 q.currency
        LIMIT %(limit)s
        """,
        {
            "kinds": kinds,
            "collectors": collectors,
            "groups": groups,
            "milestone": ShipmentMilestone.DELIVERED,
            "status": TrackingStatus.DELIVERED,
            "cancelled": BookingState.CANCELLED,
            "before": delivered_before,
            "limit": limit,
        },
        HeldRow,
    )
