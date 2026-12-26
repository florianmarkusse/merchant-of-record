"""What must hold of the carriers' bills, whatever ran and in whatever order
(docs/design-carrier-invoices.md §9): shared by the flow machine and the concurrent
run. The ledger is compared with the rows each posting came from, and once drained
with what the fake says it billed."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import LiteralString

from postgresql_kit.rows import fetch_all, one_value

from mor.db.connect import Connection
from mor.ids import (
    CarrierInvoiceLineId,
    CarrierInvoiceNo,
    ShipmentId,
    VarianceCaseId,
)
from mor.ledger.account import AccountKind
from mor.money.currency import Currency


# What a run reached, read from its rows; what an action met is its machine's.
INVOICE_REACHED = (
    "a line matched as it was read",
    "a line matched once its label was ours",
    "an extra label's line matched",
    "a line linked",
    "a line taken",
    "a number with other content",
    "a total that does not add up",
    "decided: ours",
    "decided: the merchant's",
    "a decision changed",
    "a credit passed on",
    "a credit capped",
    "a clearing undone",
    "a cancelled label's line matched",
)


# --- after every action -------------------------------------------------------


@dataclass(frozen=True)
class _At:
    scope: str
    currency: Currency


@dataclass(frozen=True)
class _Sum:
    scope: str
    currency: Currency
    amount: int


async def _sums(
    conn: Connection, sql: LiteralString, params: Mapping[str, object]
) -> dict[_At, int]:
    """Those that are not zero."""
    found: dict[_At, int] = {}
    for row in await fetch_all(conn, sql, params, _Sum):
        if row.amount != 0:
            found[_At(row.scope, row.currency)] = row.amount
    return found


async def _ledger(conn: Connection, kind: AccountKind) -> dict[_At, int]:
    """Debit positive."""
    return await _sums(
        conn,
        """
        SELECT account_scope AS scope, currency, sum(amount_minor)::bigint AS amount
        FROM journal_line WHERE account_kind = %(kind)s
        GROUP BY account_scope, currency ORDER BY account_scope, currency
        """,
        {"kind": kind},
    )


async def _check_what_we_owe(conn: Connection) -> None:
    """`carrier_payable` is what the stored invoices' charges come to."""
    billed = await _sums(
        conn,
        """
        SELECT a.carrier AS scope, i.currency, -sum(c.amount_minor)::bigint AS amount
        FROM carrier_invoice_charge c
        JOIN carrier_invoice_line l ON l.id = c.line_id
        JOIN carrier_invoice i ON i.id = l.invoice_id
        JOIN carrier_account a ON a.id = i.account_id
        GROUP BY a.carrier, i.currency ORDER BY a.carrier, i.currency
        """,
        {},
    )
    owed = await _ledger(conn, AccountKind.CARRIER_PAYABLE)
    assert owed == billed, ("owed", owed, billed)


async def _check_what_is_unexplained(conn: Connection) -> None:
    """`carrier_suspense` is the lines neither matched nor taken."""
    waiting = await _sums(
        conn,
        """
        SELECT a.carrier AS scope, i.currency, sum(c.amount_minor)::bigint AS amount
        FROM carrier_invoice_charge c
        JOIN carrier_invoice_line l ON l.id = c.line_id
        JOIN carrier_invoice i ON i.id = l.invoice_id
        JOIN carrier_account a ON a.id = i.account_id
        WHERE NOT EXISTS (SELECT 1 FROM carrier_invoice_line_match m
                          WHERE m.line_id = l.id)
          AND NOT EXISTS (SELECT 1 FROM carrier_invoice_line_taken t
                          WHERE t.line_id = l.id)
        GROUP BY a.carrier, i.currency ORDER BY a.carrier, i.currency
        """,
        {},
    )
    suspense = await _ledger(conn, AccountKind.CARRIER_SUSPENSE)
    assert suspense == waiting, ("unexplained", suspense, waiting)


async def _check_what_is_ours(conn: Connection) -> None:
    """`carrier_variance` is the differences and the lines taken, less what the
    decisions in force passed on."""
    borne = await _sums(
        conn,
        """
        WITH moved AS (
          SELECT v.line_id, v.difference_minor AS amount FROM variance_case v
          UNION ALL
          SELECT t.line_id, c.amount_minor
          FROM carrier_invoice_line_taken t
          JOIN carrier_invoice_charge c ON c.line_id = t.line_id
          UNION ALL
          SELECT v.line_id, -d.passed_on_minor
          FROM variance_decision d JOIN variance_case v ON v.id = d.case_id
          WHERE d.passed_on_minor IS NOT NULL
            AND NOT EXISTS (SELECT 1 FROM variance_decision later
                            WHERE later.case_id = d.case_id
                              AND later.number > d.number)
        )
        SELECT a.carrier AS scope, i.currency, sum(moved.amount)::bigint AS amount
        FROM moved
        JOIN carrier_invoice_line l ON l.id = moved.line_id
        JOIN carrier_invoice i ON i.id = l.invoice_id
        JOIN carrier_account a ON a.id = i.account_id
        GROUP BY a.carrier, i.currency ORDER BY a.carrier, i.currency
        """,
        {},
    )
    variance = await _ledger(conn, AccountKind.CARRIER_VARIANCE)
    assert variance == borne, ("ours", variance, borne)


async def _check_what_merchants_bear(conn: Connection) -> None:
    """A merchant's balance moved by the decisions in force, and by no other."""
    decided = await _sums(
        conn,
        """
        SELECT o.merchant_id::text AS scope, d.merchant_currency AS currency,
               sum(d.merchant_amount_minor)::bigint AS amount
        FROM variance_decision d
        JOIN variance_case v ON v.id = d.case_id
        JOIN shipment s ON s.id = v.shipment_id
        JOIN order_ o ON o.id = s.order_id
        WHERE d.merchant_amount_minor IS NOT NULL
          AND NOT EXISTS (SELECT 1 FROM variance_decision later
                          WHERE later.case_id = d.case_id
                            AND later.number > d.number)
        GROUP BY o.merchant_id, d.merchant_currency
        ORDER BY o.merchant_id, d.merchant_currency
        """,
        {},
    )
    booked = await _sums(
        conn,
        """
        SELECT l.account_scope AS scope, l.currency,
               sum(l.amount_minor)::bigint AS amount
        FROM journal_line l JOIN journal_entry e ON e.id = l.entry_id
        WHERE l.account_kind = 'merchant_payable'
          AND e.idempotency_key LIKE 'variance:%%'
        GROUP BY l.account_scope, l.currency ORDER BY l.account_scope, l.currency
        """,
        {},
    )
    assert booked == decided, ("the merchant's", booked, decided)


async def _check_what_we_held(conn: Connection) -> None:
    """What the clearings say left `shipping_payable` and `duties_payable` did, those
    undone came back, and neither gave more than the buyers paid in."""
    said = await _sums(
        conn,
        """
        SELECT CASE c.charge_group WHEN 'carriage' THEN 'shipping_payable'
                                   ELSE 'duties_payable' END AS scope,
               c.held_currency AS currency, sum(c.held_minor)::bigint AS amount
        FROM carrier_invoice_clearing c GROUP BY 1, 2 ORDER BY 1, 2
        """,
        {},
    )
    booked = await _sums(
        conn,
        """
        SELECT l.account_kind::text AS scope, l.currency,
               sum(l.amount_minor)::bigint AS amount
        FROM journal_line l JOIN journal_entry e ON e.id = l.entry_id
        WHERE l.account_kind IN ('shipping_payable', 'duties_payable')
          AND e.idempotency_key LIKE 'carrier-line:%%'
        GROUP BY l.account_kind, l.currency ORDER BY l.account_kind, l.currency
        """,
        {},
    )
    assert booked == said, ("held", booked, said)
    back = await _sums(
        conn,
        """
        SELECT CASE c.charge_group WHEN 'carriage' THEN 'shipping_payable'
                                   ELSE 'duties_payable' END AS scope,
               c.held_currency AS currency, -sum(c.held_minor)::bigint AS amount
        FROM carrier_invoice_clearing c
        JOIN carrier_invoice_clearing_undone u
          ON u.shipment_id = c.shipment_id AND u.charge_group = c.charge_group
        GROUP BY 1, 2 ORDER BY 1, 2
        """,
        {},
    )
    undone = await _sums(
        conn,
        """
        SELECT l.account_kind::text AS scope, l.currency,
               sum(l.amount_minor)::bigint AS amount
        FROM journal_line l JOIN journal_entry e ON e.id = l.entry_id
        WHERE l.account_kind IN ('shipping_payable', 'duties_payable')
          AND e.idempotency_key LIKE 'carrier-undone:%%'
        GROUP BY l.account_kind, l.currency ORDER BY l.account_kind, l.currency
        """,
        {},
    )
    assert undone == back, ("held again", undone, back)
    for kind in (AccountKind.SHIPPING_PAYABLE, AccountKind.DUTIES_PAYABLE):
        for at, amount in (await _ledger(conn, kind)).items():
            assert amount <= 0, ("cleared more than was held", kind, at, amount)


@dataclass(frozen=True)
class _Line:
    id: CarrierInvoiceLineId


@dataclass(frozen=True)
class _Shipment:
    id: ShipmentId


@dataclass(frozen=True)
class _Case:
    id: VarianceCaseId


async def _check_each_once(conn: Connection) -> None:
    """These read the rows, not the keys that should make them impossible."""
    twice = await fetch_all(
        conn,
        """
        SELECT l.id FROM carrier_invoice_line l
        WHERE (SELECT count(*) FROM carrier_invoice_line_match m
               WHERE m.line_id = l.id)
            + (SELECT count(*) FROM carrier_invoice_line_taken t
               WHERE t.line_id = l.id) > 1
        ORDER BY l.id
        """,
        {},
        _Line,
    )
    assert twice == [], f"left suspense twice: {twice}"
    unsaid = await fetch_all(
        conn,
        """
        SELECT l.id FROM carrier_invoice_line l
        WHERE (SELECT count(*) FROM carrier_invoice_line_match m
               WHERE m.line_id = l.id)
           <> (SELECT count(*) FROM outbox o
               WHERE o.message_type = 'carrier_invoice_line_matched'
                 AND o.payload ->> 'carrier_invoice_line_id' = l.id::text)
        ORDER BY l.id
        """,
        {},
        _Line,
    )
    assert unsaid == [], f"matched without its one fact: {unsaid}"
    cleared = await fetch_all(
        conn,
        """
        SELECT s.id FROM shipment s
        WHERE EXISTS (SELECT 1 FROM carrier_invoice_clearing c
                      WHERE c.shipment_id = s.id
                      GROUP BY c.charge_group HAVING count(*) > 1)
        ORDER BY s.id
        """,
        {},
        _Shipment,
    )
    assert cleared == [], f"a group cleared twice: {cleared}"
    uncleared = await fetch_all(
        conn,
        """
        SELECT s.id FROM shipment s
        WHERE s.booking_state <> 'cancelled'  -- its line clears nothing
          AND EXISTS (
            SELECT 1 FROM carrier_invoice_line_match m
            JOIN carrier_invoice_line l ON l.id = m.line_id
            WHERE m.shipment_id = s.id AND l.tracking_number = s.tracking_number
              AND (SELECT sum(c.amount_minor) FROM carrier_invoice_charge c
                   WHERE c.line_id = l.id AND c.charge_group = 'carriage') > 0)
          AND NOT EXISTS (
            SELECT 1 FROM carrier_invoice_clearing c
            WHERE c.shipment_id = s.id AND c.charge_group = 'carriage')
        ORDER BY s.id
        """,
        {},
        _Shipment,
    )
    assert uncleared == [], f"carriage billed and not cleared: {uncleared}"


async def _check_decisions(conn: Connection) -> None:
    skipped = await fetch_all(
        conn,
        """
        SELECT v.id FROM variance_case v
        WHERE (SELECT count(*) FROM variance_decision d WHERE d.case_id = v.id)
           <> (SELECT coalesce(max(d.number), 0) FROM variance_decision d
               WHERE d.case_id = v.id)
        ORDER BY v.id
        """,
        {},
        _Case,
    )
    assert skipped == [], f"decisions not numbered 1 to n: {skipped}"
    gained = await fetch_all(
        conn,
        """
        SELECT s.id FROM shipment s
        WHERE (SELECT sum(d.merchant_amount_minor)
               FROM variance_case v JOIN variance_decision d ON d.case_id = v.id
               WHERE v.shipment_id = s.id
                 AND NOT EXISTS (SELECT 1 FROM variance_decision later
                                 WHERE later.case_id = d.case_id
                                   AND later.number > d.number)) < 0
        ORDER BY s.id
        """,
        {},
        _Shipment,
    )
    assert gained == [], f"a merchant gained on a shipment: {gained}"


async def check_carrier_invoices(conn: Connection) -> None:
    """At any one moment. The rows first: they name what went wrong."""
    await _check_each_once(conn)
    await _check_decisions(conn)
    await _check_what_we_owe(conn)
    await _check_what_is_unexplained(conn)
    await _check_what_is_ours(conn)
    await _check_what_merchants_bear(conn)
    await _check_what_we_held(conn)


# --- once drained -------------------------------------------------------------


@dataclass(frozen=True)
class Uploaded:
    """One invoice of a file that was uploaded. `body`: as the carrier sent it."""

    number: str
    body: bytes


@dataclass(frozen=True)
class _Number:
    vendor_invoice_no: CarrierInvoiceNo


async def check_invoices_drained(
    conn: Connection, uploaded: Sequence[Uploaded]
) -> None:
    """Every invoice uploaded is stored once, as the carrier billed it; one that
    came with two contents is a conflict; and every line of a label of ours has
    left suspense, but for those in won, which no quote has a rate for."""
    contents: dict[str, set[bytes]] = {}
    for bill in uploaded:
        contents.setdefault(bill.number, set()).add(bill.body)
    stored = await fetch_all(
        conn,
        "SELECT vendor_invoice_no FROM carrier_invoice ORDER BY vendor_invoice_no, id",
        {},
        _Number,
    )
    numbers = [str(row.vendor_invoice_no) for row in stored]
    assert numbers == sorted(contents), (numbers, sorted(contents))
    conflicts = await fetch_all(
        conn,
        """
        SELECT i.vendor_invoice_no FROM carrier_invoice i
        WHERE EXISTS (SELECT 1 FROM carrier_invoice_conflict c
                      WHERE c.invoice_id = i.id)
        ORDER BY i.vendor_invoice_no, i.id
        """,
        {},
        _Number,
    )
    changed: list[str] = []
    for number in sorted(contents):
        if len(contents[number]) > 1:
            changed.append(number)
    assert [str(row.vendor_invoice_no) for row in conflicts] == changed
    # Half a unit for each charge is what rounding can move.
    other = await fetch_all(
        conn,
        """
        SELECT i.vendor_invoice_no FROM carrier_invoice i
        WHERE EXISTS (SELECT 1 FROM fake_vendor.carrier_bill b
                      WHERE b.number = i.vendor_invoice_no)
          AND NOT EXISTS (
            SELECT 1 FROM fake_vendor.carrier_bill b
            WHERE b.number = i.vendor_invoice_no AND b.currency = i.currency::text
              AND (SELECT count(*) FROM fake_vendor.carrier_bill_line f
                   WHERE f.bill_seq = b.seq)
                = (SELECT count(*) FROM carrier_invoice_line l
                   WHERE l.invoice_id = i.id)
              AND abs(
                (SELECT coalesce(sum(f.net_hundredths + f.tax_hundredths), 0)
                 FROM fake_vendor.carrier_bill_charge f WHERE f.bill_seq = b.seq)
                - (SELECT coalesce(sum(c.amount_minor), 0)
                   FROM carrier_invoice_charge c
                   JOIN carrier_invoice_line l ON l.id = c.line_id
                   WHERE l.invoice_id = i.id)
                  * CASE i.currency WHEN 'VND' THEN 100 ELSE 1 END)
                <= 50 * (SELECT count(*) FROM fake_vendor.carrier_bill_charge f
                         WHERE f.bill_seq = b.seq))
        ORDER BY i.vendor_invoice_no, i.id
        """,
        {},
        _Number,
    )
    assert other == [], f"not what the carrier billed: {other}"
    left = await fetch_all(
        conn,
        """
        SELECT l.id FROM carrier_invoice_line l
        JOIN carrier_invoice i ON i.id = l.invoice_id
        WHERE i.currency <> 'KRW'
          AND EXISTS (
            SELECT 1 FROM shipment s
            WHERE s.carrier_account_id = i.account_id
              AND s.booking_state IN ('labelled', 'cancelled')
              AND (s.tracking_number = l.tracking_number
                   OR EXISTS (SELECT 1 FROM carrier_request r
                              WHERE r.shipment_id = s.id
                                AND r.target_tracking_number = l.tracking_number)))
          AND NOT EXISTS (SELECT 1 FROM carrier_invoice_line_match m
                          WHERE m.line_id = l.id)
          AND NOT EXISTS (SELECT 1 FROM carrier_invoice_line_taken t
                          WHERE t.line_id = l.id)
        ORDER BY l.id, i.id
        """,
        {},
        _Line,
    )
    assert left == [], f"a line of our label left in suspense: {left}"


# --- how far a run came -------------------------------------------------------


async def _any(conn: Connection, sql: LiteralString) -> bool:
    return await one_value(conn, sql, {}, bool)


async def invoices_reached(conn: Connection) -> set[str]:
    reached: set[str] = set()
    if await _any(
        conn,
        "SELECT EXISTS (SELECT 1 FROM carrier_invoice_line_match m"
        " JOIN outbox o ON o.message_type = 'carrier_invoice_line_received'"
        "  AND o.payload ->> 'carrier_invoice_line_id' = m.line_id::text"
        " JOIN outbox_delivery d ON d.message_id = o.id"
        " WHERE d.handled_at = m.matched_at AND m.actor_kind = 'system')",
    ):
        reached.add("a line matched as it was read")
    if await _any(
        conn,
        "SELECT EXISTS (SELECT 1 FROM carrier_invoice_line_match m"
        " JOIN outbox o ON o.message_type = 'carrier_invoice_line_received'"
        "  AND o.payload ->> 'carrier_invoice_line_id' = m.line_id::text"
        " JOIN outbox_delivery d ON d.message_id = o.id"
        " WHERE d.handled_at < m.matched_at"
        "   AND m.actor_id = 'carrier_invoice_line_match')",
    ):
        reached.add("a line matched once its label was ours")
    if await _any(
        conn,
        "SELECT EXISTS (SELECT 1 FROM carrier_invoice_line_match m"
        " JOIN carrier_invoice_line l ON l.id = m.line_id"
        " JOIN carrier_request r ON r.shipment_id = m.shipment_id"
        "  AND r.target_tracking_number = l.tracking_number)",
    ):
        reached.add("an extra label's line matched")
    if await _any(
        conn,
        "SELECT EXISTS (SELECT 1 FROM carrier_invoice_line_match"
        " WHERE actor_id <> 'carrier_invoice_line_match')",
    ):
        reached.add("a line linked")
    if await _any(conn, "SELECT EXISTS (SELECT 1 FROM carrier_invoice_line_taken)"):
        reached.add("a line taken")
    if await _any(conn, "SELECT EXISTS (SELECT 1 FROM carrier_invoice_conflict)"):
        reached.add("a number with other content")
    if await _any(
        conn, "SELECT EXISTS (SELECT 1 FROM carrier_invoice WHERE gap_numerator <> 0)"
    ):
        reached.add("a total that does not add up")
    if await _any(
        conn, "SELECT EXISTS (SELECT 1 FROM variance_decision WHERE bearer = 'ours')"
    ):
        reached.add("decided: ours")
    if await _any(
        conn,
        "SELECT EXISTS (SELECT 1 FROM variance_decision WHERE bearer = 'merchant')",
    ):
        reached.add("decided: the merchant's")
    if await _any(
        conn, "SELECT EXISTS (SELECT 1 FROM variance_decision WHERE number > 1)"
    ):
        reached.add("a decision changed")
    if await _any(
        conn,
        "SELECT EXISTS (SELECT 1 FROM variance_decision"
        " WHERE merchant_amount_minor < 0)",
    ):
        reached.add("a credit passed on")
    if await _any(
        conn,
        "SELECT EXISTS (SELECT 1 FROM carrier_invoice_clearing_undone)",
    ):
        reached.add("a clearing undone")
    if await _any(
        conn,
        "SELECT EXISTS (SELECT 1 FROM carrier_invoice_line_match m"
        " JOIN shipment_cancellation c ON c.shipment_id = m.shipment_id"
        " WHERE c.state = 'cancelled' AND m.matched_at >= c.ended_at)",
    ):
        reached.add("a cancelled label's line matched")
    if await _any(
        conn,
        "SELECT EXISTS (SELECT 1 FROM variance_decision d"
        " JOIN variance_case v ON v.id = d.case_id"
        " WHERE d.merchant_amount_minor < 0"
        "   AND d.passed_on_minor > v.difference_minor)",
    ):
        reached.add("a credit capped")
    return reached
