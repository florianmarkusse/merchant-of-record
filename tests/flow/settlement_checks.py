"""What the serial settlement fuzzer and the concurrent settlement runs share
beside the rules of payment_checks.py: the moments and the ends a run reached,
and the read faults taken back (docs/design-architecture.md §10)."""

from dataclasses import dataclass

from postgresql_kit.rows import fetch_all, has_row, one_row

from mor.db.connect import Connection
from mor.messaging.routing import ConsumerName


SETTLEMENT_STEPS = (
    ConsumerName.SETTLEMENT_LINE_BOOK,
    ConsumerName.SETTLEMENT_PAYOUT_BOOK,
    ConsumerName.SETTLEMENT_PAYOUT_RECONCILE,
    ConsumerName.BANK_INBOX_DECODE,
    ConsumerName.BANK_ENTRY_MATCH,
)


async def lines_waiting(conn: Connection) -> bool:
    """A settled line whose order our books have not made yet."""
    return await has_row(
        conn,
        "SELECT 1 FROM settlement_line WHERE state = 'waiting' LIMIT 1",
        {},
    )


async def credit_before_payout(conn: Connection) -> bool:
    """A stored credit whose payout the fake made but our books have
    not read yet."""
    return await has_row(
        conn,
        """
        SELECT 1 FROM bank_entry e
        JOIN fake_vendor.bank_fake_transaction t
          ON t.transaction_id = e.vendor_entry_id
        WHERE t.payout_id IS NOT NULL
          AND NOT EXISTS (SELECT 1 FROM settlement_payout p
                          WHERE p.vendor_payout_id = t.payout_id)
        LIMIT 1
        """,
        {},
    )


@dataclass(frozen=True, kw_only=True)
class _Reached:
    booked_lines: int
    payout_booked: bool
    balanced: bool
    net_off: bool
    counted: bool
    credit_matched: bool
    credit_unmatched: bool


@dataclass(frozen=True)
class _ExceptionKind:
    kind: str


async def settlement_reached(conn: Connection) -> set[str]:
    """The settlement and bank milestones that stay in the tables."""
    reached: set[str] = set()
    found = await one_row(
        conn,
        """
        SELECT
          (SELECT count(*) FROM settlement_line WHERE state = 'booked')
            AS booked_lines,
          EXISTS (SELECT 1 FROM settlement_payout WHERE booked_at IS NOT NULL)
            AS payout_booked,
          EXISTS (SELECT 1 FROM settlement_payout
                  WHERE reconciliation = 'balanced') AS balanced,
          EXISTS (SELECT 1 FROM settlement_payout p
                  JOIN fake_vendor.psp_fake_settlement_batch f
                    ON f.id = p.vendor_payout_id
                  WHERE p.reconciliation = 'open' AND f.fault = 'net_differs')
            AS net_off,
          EXISTS (SELECT 1 FROM settlement_line WHERE state = 'counted')
            AS counted,
          EXISTS (SELECT 1 FROM bank_match) AS credit_matched,
          EXISTS (SELECT 1 FROM bank_entry e WHERE e.amount_minor > 0
                  AND NOT EXISTS (SELECT 1 FROM bank_match m
                                  WHERE m.entry_id = e.id))
            AS credit_unmatched
        """,
        {},
        _Reached,
    )
    if found.booked_lines >= 1:
        reached.add("a settled line booked")
    if found.booked_lines >= 2:
        reached.add("several lines booked")
    if found.payout_booked:
        reached.add("a payout booked")
    if found.balanced:
        reached.add("a payout balanced")
    if found.net_off:
        reached.add("a payout open: its net is off")
    if found.counted:
        reached.add("a balance transfer counted")
    if found.credit_matched:
        reached.add("a credit matched to its payout")
    if found.credit_unmatched:
        reached.add("a credit left for a person")
    exceptions = await fetch_all(
        conn,
        "SELECT DISTINCT kind::text AS kind FROM settlement_exception ORDER BY kind",
        {},
        _ExceptionKind,
    )
    for exception in exceptions:
        reached.add(f"exception: {exception.kind}")
    return reached


async def read_faults_off(conn: Connection) -> None:
    """A settlement or bank read scripted to fail and not yet tried goes, each
    locked first in its order (the row-order check, `tests/row_order/`)."""
    await conn.execute(
        """
        WITH faults AS (
          SELECT seq FROM fake_vendor.psp_fake_fault_next
          ORDER BY seq FOR UPDATE
        )
        DELETE FROM fake_vendor.psp_fake_fault_next f
        USING faults WHERE f.seq = faults.seq
        """
    )
    await conn.execute(
        """
        WITH scripted AS (
          SELECT account FROM fake_vendor.bank_fake_scripted
          ORDER BY account FOR UPDATE
        )
        DELETE FROM fake_vendor.bank_fake_scripted s
        USING scripted WHERE s.account = scripted.account
        """
    )
