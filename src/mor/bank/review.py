"""What a person reviews of our bank accounts (docs/design-payments.md §7,
the bank statement): per account its `bank` balance beside the bank's own,
what sits in suspense, and its entries, unmatched ones first with what a person may
link them to.

Persistence functions take the connection first and never commit.
"""

from dataclasses import dataclass
from datetime import date, datetime

from postgresql_kit.rows import fetch_all
from psycopg.rows import class_row

from mor.bank.entries import Carrier, Conversion, Linkable, PspPayout, Transfer
from mor.bank.port import BankSide
from mor.db.connect import Connection
from mor.ids import (
    BankAccountId,
    BankEntryId,
    BankTransactionId,
    CarrierCode,
    MerchantPayoutId,
    PayoutConversionId,
    PayoutInstructionId,
    PspPayoutId,
    SettlementPayoutId,
)
from mor.money.currency import Currency
from mor.payouts.records import ConversionState
from mor.payouts.transfers import TransferState


@dataclass(frozen=True, kw_only=True)
class BankSummary:
    """`bank_balance_minor`: the bank's balance after the last transaction
    of the newest page decoded, None before the first. Our `bank` must
    equal it once every page read is decoded."""

    id: BankAccountId
    name: str
    currency: Currency
    external_ref: str
    ledger_minor: int
    bank_balance_minor: int | None
    suspense_minor: int
    unexplained: int


async def bank_summaries(conn: Connection) -> list[BankSummary]:
    async with conn.cursor(row_factory=class_row(BankSummary)) as cur:
        await cur.execute(
            """
            SELECT a.id, a.name, a.currency, a.external_ref,
              (SELECT coalesce(sum(l.amount_minor), 0)::bigint FROM journal_line l
               WHERE l.account_kind = 'bank' AND l.account_scope = a.id::text
                 AND l.currency = a.currency) AS ledger_minor,
              (SELECT s.balance_minor FROM bank_balance_shown s
               WHERE s.bank_account_id = a.id) AS bank_balance_minor,
              (SELECT coalesce(sum(l.amount_minor), 0)::bigint FROM journal_line l
               WHERE l.account_kind = 'bank_suspense'
                 AND l.account_scope = a.id::text
                 AND l.currency = a.currency) AS suspense_minor,
              (SELECT count(*) FROM bank_entry e
               WHERE e.bank_account_id = a.id
                 AND NOT EXISTS (SELECT 1 FROM bank_match m WHERE m.entry_id = e.id)
                 AND NOT EXISTS (SELECT 1 FROM bank_entry_note n
                                 WHERE n.entry_id = e.id)) AS unexplained
            FROM bank_account a
            ORDER BY a.name COLLATE "und-x-icu"
            """
        )
        return await cur.fetchall()


async def bank_summary(
    conn: Connection, account_id: BankAccountId
) -> BankSummary | None:
    for summary in await bank_summaries(conn):
        if summary.id == account_id:
            return summary
    return None


@dataclass(frozen=True, kw_only=True)
class EntryRow:
    """An entry and what explains it: one of the four things it can be (by rule or by a
    person), a note, or nothing yet."""

    id: BankEntryId
    vendor_entry_id: BankTransactionId
    amount_minor: int
    currency: Currency
    remittance: str
    counterparty: str
    booked_on: date
    psp_payout: PspPayoutId | None
    transfer: int | None  # its number in `merchant_payout`
    conversion: int | None  # likewise
    merchant_payout: MerchantPayoutId | None
    carrier: CarrierCode | None
    matched_by: str | None
    note: str | None
    noted_by: str | None
    noted_at: datetime | None


async def entries_of(
    conn: Connection, account_id: BankAccountId, limit: int
) -> list[EntryRow]:
    """Unexplained ones first, then the newest."""
    async with conn.cursor(row_factory=class_row(EntryRow)) as cur:
        await cur.execute(
            """
            SELECT e.id, e.vendor_entry_id, e.amount_minor, e.currency,
                   e.remittance, e.counterparty, e.booked_on,
                   p.vendor_payout_id AS psp_payout, i.number AS transfer,
                   c.number AS conversion,
                   coalesce(i.payout_id, c.payout_id) AS merchant_payout,
                   m.carrier, m.actor_id AS matched_by,
                   n.note, n.actor_id AS noted_by, n.noted_at
            FROM bank_entry e
            LEFT JOIN bank_match m ON m.entry_id = e.id
            LEFT JOIN settlement_payout p ON p.id = m.payout_id
            LEFT JOIN payout_instruction i ON i.id = m.instruction_id
            LEFT JOIN payout_conversion c ON c.id = m.conversion_id
            LEFT JOIN bank_entry_note n ON n.entry_id = e.id
            WHERE e.bank_account_id = %(account)s
            ORDER BY (m.entry_id IS NULL AND n.entry_id IS NULL) DESC,
                     e.booked_on DESC, e.recorded_at DESC, e.vendor_entry_id DESC,
                     e.id DESC
            LIMIT %(limit)s
            """,
            {"account": account_id, "limit": limit},
        )
        return await cur.fetchall()


# --- what a person may say an entry is ------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class PspPayoutFacts:
    id: SettlementPayoutId
    vendor_payout_id: PspPayoutId
    psp_account: str
    net_minor: int
    paid_out_at: datetime


@dataclass(frozen=True, kw_only=True)
class TransferFacts:
    id: PayoutInstructionId
    number: int  # of its payout
    merchant_name: str
    amount_minor: int
    state: TransferState
    created_at: datetime
    comes_in: bool


@dataclass(frozen=True, kw_only=True)
class ConversionFacts:
    """Its amount is the rail's, absent until it told us."""

    id: PayoutConversionId
    number: int  # of its payout
    merchant_name: str
    amount_minor: int | None
    state: ConversionState
    created_at: datetime
    comes_in: bool


@dataclass(frozen=True, kw_only=True)
class CarrierFacts:
    carrier: CarrierCode
    owed_minor: int


type LinkFacts = PspPayoutFacts | TransferFacts | ConversionFacts | CarrierFacts


@dataclass(frozen=True)
class Choice:
    """What an unmatched entry of this side may be."""

    named: Linkable
    side: BankSide
    facts: LinkFacts


async def linkable(conn: Connection, account_id: BankAccountId) -> list[Choice]:
    """All that a person may link an entry of this account to: what the page offers is
    what the handler takes. A transfer's money comes back where the rail said so."""
    choices: list[Choice] = []
    for payout in await fetch_all(
        conn,
        """
        SELECT p.id, p.vendor_payout_id, a.name AS psp_account, p.net_minor,
               p.paid_out_at
        FROM settlement_payout p
        JOIN psp_account a ON a.id = p.account_id
        JOIN psp_payout_destination d
          ON d.psp_account_id = p.account_id AND d.currency = p.currency
        WHERE d.bank_account_id = %(account_id)s
          AND NOT EXISTS (SELECT 1 FROM bank_match m WHERE m.payout_id = p.id)
        ORDER BY p.paid_out_at, p.id
        """,
        {"account_id": account_id},
        PspPayoutFacts,
    ):
        choices.append(Choice(PspPayout(payout.id), BankSide.IN, payout))
    for transfer in await fetch_all(
        conn,
        """
        WITH open_side AS (
          SELECT i.id, false AS comes_in
          FROM payout_instruction i
          WHERE i.state <> 'failed' AND i.request_state <> 'not_sent'
            AND NOT EXISTS (SELECT 1 FROM bank_match m
                            WHERE m.instruction_id = i.id AND m.side = 'out')
          UNION ALL
          SELECT i.id, true AS comes_in
          FROM payout_instruction i
          WHERE (i.state = 'returned'
                 OR (i.state = 'failed'
                     AND EXISTS (SELECT 1 FROM bank_match m
                                 WHERE m.instruction_id = i.id AND m.side = 'out')))
            AND NOT EXISTS (SELECT 1 FROM bank_match m
                            WHERE m.instruction_id = i.id AND m.side = 'in')
        )
        SELECT i.id, i.number, s.display_name AS merchant_name, i.amount_minor,
               i.state, i.created_at, o.comes_in
        FROM open_side o
        JOIN payout_instruction i ON i.id = o.id
        JOIN rail_bank_account b
          ON b.rail_account_id = i.rail_account_id AND b.currency = i.currency
        JOIN merchant_payout p ON p.id = i.payout_id
        JOIN merchant_payout_run r ON r.id = p.run_id
        JOIN merchant s ON s.id = r.merchant_id
        WHERE b.bank_account_id = %(account_id)s
        ORDER BY i.created_at, i.id, o.comes_in
        """,
        {"account_id": account_id},
        TransferFacts,
    ):
        side = BankSide.IN if transfer.comes_in else BankSide.OUT
        choices.append(Choice(Transfer(transfer.id), side, transfer))
    for conversion in await fetch_all(
        conn,
        """
        SELECT c.id, c.number, s.display_name AS merchant_name,
               CASE WHEN b.currency = c.buy_currency THEN c.bought_minor
                    ELSE c.sold_minor END AS amount_minor,
               c.state, c.created_at, b.currency = c.buy_currency AS comes_in
        FROM payout_conversion c
        JOIN rail_bank_account b
          ON b.rail_account_id = c.rail_account_id
         AND b.currency IN (c.sell_currency, c.buy_currency)
        JOIN merchant_payout p ON p.id = c.payout_id
        JOIN merchant_payout_run r ON r.id = p.run_id
        JOIN merchant s ON s.id = r.merchant_id
        WHERE b.bank_account_id = %(account_id)s
          AND c.state IN ('booked', 'settled', 'needs_person', 'given_up')
          AND NOT EXISTS (SELECT 1 FROM bank_match m
                          WHERE m.conversion_id = c.id
                            AND (m.side = 'in') = (b.currency = c.buy_currency))
        ORDER BY c.created_at, c.id, b.rail_account_id, b.currency
        """,
        {"account_id": account_id},
        ConversionFacts,
    ):
        side = BankSide.IN if conversion.comes_in else BankSide.OUT
        choices.append(Choice(Conversion(conversion.id), side, conversion))
    for carrier in await fetch_all(
        conn,
        """
        SELECT a.carrier,
               (SELECT -coalesce(sum(l.amount_minor), 0)::bigint
                FROM journal_line l JOIN bank_account b ON b.currency = l.currency
                WHERE b.id = %(account_id)s AND l.account_kind = 'carrier_payable'
                  AND l.account_scope = a.carrier) AS owed_minor
        FROM carrier_account a
        ORDER BY a.carrier
        """,
        {"account_id": account_id},
        CarrierFacts,
    ):
        choices.append(Choice(Carrier(carrier.carrier), BankSide.OUT, carrier))
    return choices
