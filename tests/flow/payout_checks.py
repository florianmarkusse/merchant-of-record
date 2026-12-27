"""What the serial payout fuzzer and the concurrent payout runs check
(docs/design-payouts.md §11), beside the rules of payment_checks.py, refund_checks.py
and dispute_checks.py: what holds in any snapshot, what holds once drained, and how far
a run went. Each amount is worked out here from the rows and the ledger's lines, not
asked of `mor.payouts`."""

from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime

from postgresql_kit.rows import fetch_all, one_value

from mor.bank.entries import tokens
from mor.db.connect import Connection
from mor.ids import (
    BankEntryId,
    MerchantId,
    MerchantPayoutId,
    OrderId,
    PayoutConversionId,
    PayoutInstructionId,
)
from mor.money.amount import Money, format_major
from mor.money.currency import Currency
from mor.payouts.balance import merchant_balance
from mor.payouts.records import ConversionState, PayoutState
from mor.payouts.review import in_transit
from mor.payouts.store import RETURNS_LOOKED_FOR
from mor.payouts.transfers import TransferState


# --- what a payout may take -----------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class _Released:
    order_id: OrderId
    currency: Currency
    amount_minor: int
    most_minor: int


async def check_released_orders_owed_that_much(
    conn: Connection, since: datetime | None
) -> None:
    """An order counts in its payout for no more than the ledger owed for it then. What
    a refund took counts whenever it was booked, if it is of a return that was asked
    for before: until its refund that return held the order. Read in two statements,
    the amounts and what holds an order come from two moments, and this breaks.

    `since`: when several steps began to run at once, from where on a time says nothing
    about which came first. None: one at a time. A return beside a dispute is left out:
    a loss ends what it holds."""
    released = await fetch_all(
        conn,
        """
        SELECT a.order_id, a.currency, a.amount_minor,
          (SELECT -coalesce(sum(l.amount_minor), 0)::bigint
           FROM journal_entry e JOIN journal_line l ON l.entry_id = e.id
           WHERE e.order_id = a.order_id AND l.account_kind = 'merchant_payable'
             AND l.currency = a.currency
             AND (l.amount_minor < 0
                    AND (%(since)s::timestamptz IS NOT NULL
                         OR e.recorded_at <= p.created_at)
                  OR e.recorded_at < least(p.created_at, %(since)s)
                  OR EXISTS (
                    SELECT 1 FROM refund f JOIN return_request q ON q.id = f.return_id
                    WHERE e.idempotency_key = 'refund:' || f.id::text
                      AND q.requested_at < least(p.created_at, %(since)s)
                      AND NOT EXISTS (SELECT 1 FROM dispute d
                                      WHERE d.attempt_id = f.attempt_id)))
          ) AS most_minor
        FROM merchant_payout_order_amount a
        JOIN merchant_payout_order o ON o.order_id = a.order_id
        JOIN merchant_payout p ON p.id = o.payout_id
        ORDER BY a.order_id, a.currency, p.id
        """,
        {"since": since},
        _Released,
    )
    for each in released:
        assert each.amount_minor <= each.most_minor, each


@dataclass(frozen=True, kw_only=True)
class _Part:
    payout_id: MerchantPayoutId
    currency: Currency
    payable_minor: int
    reserve_minor: int
    reserve_bps: int
    released_minor: int
    rest_minor: int


async def check_no_payout_exceeds_payable(
    conn: Connection, since: datetime | None
) -> None:
    """What a payout takes of a currency is at most what its own orders were owed and
    what earlier payouts' orders and runs left there. A line that adds counts if it may
    have been there, one that takes off only if it was (`since`, as above); a held
    order whose deductions outgrew it would only lower the limit."""
    parts = await fetch_all(
        conn,
        """
        SELECT t.payout_id, t.currency, t.payable_minor, t.reserve_minor,
          m.reserve_bps,
          (SELECT coalesce(sum(a.amount_minor), 0)::bigint
           FROM merchant_payout_order o
           JOIN merchant_payout_order_amount a ON a.order_id = o.order_id
           WHERE o.payout_id = p.id AND a.currency = t.currency) AS released_minor,
          (SELECT -coalesce(sum(l.amount_minor), 0)::bigint
           FROM journal_line l JOIN journal_entry e ON e.id = l.entry_id
           LEFT JOIN merchant_payout_order o ON o.order_id = e.order_id
           LEFT JOIN merchant_payout w ON w.id = o.payout_id
           WHERE l.account_kind = 'merchant_payable' AND l.currency = t.currency
             AND l.account_scope = r.merchant_id::text
             AND (e.payout_run_id IS NOT NULL
                  OR w.id <> p.id AND w.created_at <= p.created_at)
             AND e.idempotency_key <> 'merchant-payout:' || r.id::text
             AND (l.amount_minor < 0
                    AND (%(since)s::timestamptz IS NOT NULL
                         OR e.recorded_at <= p.created_at)
                  OR e.recorded_at < least(p.created_at, %(since)s))
          ) AS rest_minor
        FROM merchant_payout_part t
        JOIN merchant_payout p ON p.id = t.payout_id
        JOIN merchant_payout_run r ON r.id = p.run_id
        JOIN merchant_payout_terms m ON m.id = p.terms_id
        ORDER BY t.payout_id, t.currency, r.id, m.id
        """,
        {"since": since},
        _Part,
    )
    for part in parts:
        assert part.payable_minor <= part.released_minor + part.rest_minor, part
        most = max(0, part.released_minor) * part.reserve_bps // 10_000
        assert 0 <= part.reserve_minor <= most, part


@dataclass(frozen=True, kw_only=True)
class _PayoutSums:
    id: MerchantPayoutId
    state: PayoutState
    amount_minor: int
    transfer_fee_minor: int
    parts_minor: int
    sent_minor: int  # of its transfers, whatever became of them
    not_ended: int
    paid: int
    returned: int
    transfers: int


async def check_each_payout_adds_up(conn: Connection) -> None:
    """Its amount is its parts, less a fee, and its transfers are its amount, once it is
    sent. It stands as they do."""
    payouts = await fetch_all(
        conn,
        """
        SELECT p.id, p.state, p.amount_minor, p.transfer_fee_minor,
          (SELECT coalesce(sum(t.paid_minor), 0)::bigint FROM merchant_payout_part t
           WHERE t.payout_id = p.id) AS parts_minor,
          coalesce(sum(i.amount_minor), 0)::bigint AS sent_minor,
          count(i.id) FILTER (WHERE i.state IN ('requested', 'pending', 'needs_person'))
            AS not_ended,
          count(i.id) FILTER (WHERE i.state = 'paid') AS paid,
          count(i.id) FILTER (WHERE i.state = 'returned') AS returned,
          count(i.id) AS transfers
        FROM merchant_payout p LEFT JOIN payout_instruction i ON i.payout_id = p.id
        GROUP BY p.id ORDER BY p.id
        """,
        {},
        _PayoutSums,
    )
    for payout in payouts:
        assert payout.amount_minor > 0, payout
        whole = payout.amount_minor + payout.transfer_fee_minor
        assert payout.parts_minor == whole, payout
        match payout.state:
            case (
                PayoutState.AWAITING_APPROVAL
                | PayoutState.FUNDING
                | PayoutState.WITHDRAWN
            ):
                assert payout.transfers == 0, payout
                continue
            case PayoutState.INSTRUCTED:
                assert payout.not_ended > 0, payout
            case PayoutState.PAID:
                assert payout.paid == payout.transfers, payout
            case PayoutState.RETURNED:
                assert payout.not_ended == 0 and payout.returned > 0, payout
                assert payout.paid + payout.returned == payout.transfers, payout
            case PayoutState.FAILED:
                assert payout.not_ended == 0, payout
                assert payout.paid + payout.returned < payout.transfers, payout
        assert payout.sent_minor == payout.amount_minor, payout


# --- the ledger beside the rows -------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class _Account:
    whose: str
    currency: Currency
    ledger_minor: int
    rows_minor: int


async def check_reserves(conn: Connection) -> None:
    """What the ledger holds back of a merchant is what its holds have left, and none
    gave back more than it held."""
    off = await fetch_all(
        conn,
        """
        WITH moved AS (
          SELECT l.account_scope AS whose, l.currency, -l.amount_minor AS ledger,
                 0::bigint AS held
          FROM journal_line l WHERE l.account_kind = 'reserve'
          UNION ALL
          SELECT r.merchant_id::text AS whose, h.currency, 0::bigint AS ledger,
                 h.amount_minor - coalesce((SELECT sum(u.amount_minor)
                   FROM reserve_use u WHERE u.hold_id = h.id), 0)::bigint AS held
          FROM reserve_hold h JOIN merchant_payout p ON p.id = h.payout_id
          JOIN merchant_payout_run r ON r.id = p.run_id
        )
        SELECT m.whose, m.currency, sum(m.ledger)::bigint AS ledger_minor,
               sum(m.held)::bigint AS rows_minor
        FROM moved m GROUP BY m.whose, m.currency
        HAVING sum(m.ledger) <> sum(m.held) OR min(m.held) < 0
        ORDER BY m.whose, m.currency
        """,
        {},
        _Account,
    )
    assert off == [], off


async def check_in_transit(conn: Connection) -> None:
    """To each merchant: what its payouts sent, less what did not arrive and what the
    bank showed. At each rail: what conversions moved, less the same."""
    merchants = await fetch_all(
        conn,
        """
        WITH moved AS (
          SELECT l.account_scope AS whose, l.currency, l.amount_minor AS ledger,
                 0::bigint AS due
          FROM journal_line l WHERE l.account_kind = 'merchant_payout_in_transit'
          UNION ALL
          SELECT r.merchant_id::text AS whose, p.currency, 0::bigint AS ledger,
                 -p.amount_minor AS due
          FROM merchant_payout p JOIN merchant_payout_run r ON r.id = p.run_id
          WHERE p.state <> 'withdrawn'
          UNION ALL
          SELECT r.merchant_id::text AS whose, i.currency, 0::bigint AS ledger,
                 CASE WHEN i.state IN ('failed', 'returned', 'given_up')
                      THEN i.amount_minor ELSE 0 END
                 - coalesce((SELECT sum(e.amount_minor) FROM bank_match m
                             JOIN bank_entry e ON e.id = m.entry_id
                             WHERE m.instruction_id = i.id), 0)::bigint AS due
          FROM payout_instruction i JOIN merchant_payout p ON p.id = i.payout_id
          JOIN merchant_payout_run r ON r.id = p.run_id
        )
        SELECT m.whose, m.currency, sum(m.ledger)::bigint AS ledger_minor,
               sum(m.due)::bigint AS rows_minor
        FROM moved m GROUP BY m.whose, m.currency
        HAVING sum(m.ledger) <> sum(m.due) ORDER BY m.whose, m.currency
        """,
        {},
        _Account,
    )
    assert merchants == [], merchants
    rails = await fetch_all(
        conn,
        """
        WITH moved AS (
          SELECT l.account_scope AS whose, l.currency, l.amount_minor AS ledger,
                 0::bigint AS due
          FROM journal_line l WHERE l.account_kind = 'funds_in_transit'
          UNION ALL
          SELECT c.rail_account_id::text AS whose, c.sell_currency AS currency,
                 0::bigint AS ledger, -c.sold_minor AS due
          FROM payout_conversion c WHERE c.state IN ('booked', 'settled')
          UNION ALL
          SELECT c.rail_account_id::text AS whose, c.buy_currency AS currency,
                 0::bigint AS ledger, c.bought_minor AS due
          FROM payout_conversion c WHERE c.state IN ('booked', 'settled')
          UNION ALL
          SELECT c.rail_account_id::text AS whose, e.currency, 0::bigint AS ledger,
                 -e.amount_minor AS due
          FROM payout_conversion c JOIN bank_match m ON m.conversion_id = c.id
          JOIN bank_entry e ON e.id = m.entry_id
        )
        SELECT m.whose, m.currency, sum(m.ledger)::bigint AS ledger_minor,
               sum(m.due)::bigint AS rows_minor
        FROM moved m GROUP BY m.whose, m.currency
        HAVING sum(m.ledger) <> sum(m.due) ORDER BY m.whose, m.currency
        """,
        {},
        _Account,
    )
    assert rails == [], rails


# --- the rail -------------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class _Made:
    reference: str
    times: int
    amount: str
    currency: Currency
    instruction_id: PayoutInstructionId | None
    asked_minor: int | None
    asked_currency: Currency | None
    sends: int | None


@dataclass(frozen=True)
class _Converted:
    reference: str
    times: int
    known: bool


@dataclass(frozen=True)
class _Refused:
    id: PayoutInstructionId
    detail: str | None


async def check_the_rail_paid_each_once(
    conn: Connection, late: Collection[str]
) -> None:
    """Everything the rail made is one we asked for, as we asked it, and once, whether
    or not the rail keeps keys. It never lacked the money for a transfer: we count what
    other payouts were promised (`late`: but for what it made once we had given up)."""
    made = await fetch_all(
        conn,
        """
        SELECT f.reference,
               (SELECT count(*) FROM fake_vendor.rail_fake_transfer t
                WHERE t.reference = f.reference) AS times,
               f.amount, f.currency::public.currency AS currency,
               i.id AS instruction_id, i.amount_minor AS asked_minor,
               i.currency AS asked_currency, i.sends
        FROM fake_vendor.rail_fake_transfer f
        LEFT JOIN payout_instruction i ON i.id::text = f.reference
        ORDER BY f.id, i.id
        """,
        {},
        _Made,
    )
    for transfer in made:
        assert transfer.times == 1, transfer
        assert transfer.asked_minor is not None, transfer
        assert transfer.asked_currency == transfer.currency, transfer
        asked = Money(transfer.asked_minor, transfer.currency)
        assert transfer.amount == format_major(asked), transfer
        assert transfer.sends is not None and transfer.sends > 0, transfer
    converted = await fetch_all(
        conn,
        """
        SELECT f.reference, count(*) AS times,
               EXISTS (SELECT 1 FROM payout_conversion c
                       WHERE c.id::text = f.reference) AS known
        FROM fake_vendor.rail_fake_conversion f GROUP BY f.reference
        ORDER BY f.reference
        """,
        {},
        _Converted,
    )
    for conversion in converted:
        assert conversion.times == 1 and conversion.known, conversion
    refused = await fetch_all(
        conn,
        """
        SELECT i.id, s.detail FROM payout_instruction_step s
        JOIN payout_instruction i ON i.id = s.instruction_id
        WHERE s.detail = 'insufficient_funds'
        ORDER BY i.id, s.instruction_id, s.number
        """,
        {},
        _Refused,
    )
    assert late or refused == [], refused


@dataclass(frozen=True)
class _Unpaired:
    entry_id: BankEntryId
    names: str


async def check_no_match_is_forgotten(conn: Connection) -> None:
    """An entry that names what the rail did, by the rail's id, unmatched on both sides:
    then a fact that runs the match still waits. Whichever of the two came second has
    to send it. Two entries of one name are for a person."""
    found = await fetch_all(
        conn,
        """
        WITH named AS (
            SELECT i.provider_transfer_id AS theirs, i.id AS instruction_id,
                   NULL::uuid AS conversion_id, i.currency, i.rail_account_id,
                   side.side
            FROM payout_instruction i
            CROSS JOIN (VALUES ('out'), ('in')) AS side (side)
            WHERE i.provider_transfer_id IS NOT NULL
            UNION ALL
            SELECT c.provider_conversion_id, NULL, c.id, leg.currency,
                   c.rail_account_id, leg.side
            FROM payout_conversion c
            CROSS JOIN LATERAL (
                VALUES (c.sell_currency, 'out'), (c.buy_currency, 'in')
            ) AS leg (currency, side)
            WHERE c.provider_conversion_id IS NOT NULL
        ),
        open_entry AS (
            SELECT e.id, e.bank_account_id, e.remittance,
                   CASE WHEN e.amount_minor < 0 THEN 'out' ELSE 'in' END AS side
            FROM bank_entry e
            WHERE NOT EXISTS (SELECT 1 FROM bank_match m WHERE m.entry_id = e.id)
        ),
        pair AS (
            SELECT e.id AS entry_id, n.theirs AS names, e.side
            FROM open_entry e
            JOIN rail_bank_account b ON b.bank_account_id = e.bank_account_id
            JOIN named n ON n.rail_account_id = b.rail_account_id
                        AND n.currency = b.currency AND n.side = e.side
            WHERE n.theirs = ANY(string_to_array(e.remittance, ' '))
              AND NOT EXISTS (
                SELECT 1 FROM bank_match m
                WHERE m.side::text = n.side
                  AND (m.instruction_id = n.instruction_id
                       OR m.conversion_id = n.conversion_id)
              )
        )
        SELECT p.entry_id, p.names FROM pair p
        WHERE NOT EXISTS (SELECT 1 FROM pair other
                          WHERE other.names = p.names AND other.side = p.side
                            AND other.entry_id <> p.entry_id)
          AND NOT EXISTS (
            SELECT 1 FROM outbox_delivery d
            WHERE d.consumer = 'bank_entry_match' AND d.handled_at IS NULL
          )
        ORDER BY p.entry_id, p.names
        """,
        {},
        _Unpaired,
    )
    assert found == [], found


async def check_payouts(
    conn: Connection, late: Collection[str], since: datetime | None = None
) -> None:
    """The rules that hold in any snapshot, also while workers run."""
    await check_released_orders_owed_that_much(conn, since)
    await check_no_payout_exceeds_payable(conn, since)
    await check_each_payout_adds_up(conn)
    await check_reserves(conn)
    await check_in_transit(conn)
    await check_no_match_is_forgotten(conn)
    await check_the_rail_paid_each_once(conn, late)


async def check_runs_took_all_that_was_payable(
    conn: Connection, merchants: list[MerchantId], now: datetime
) -> None:
    """Right after the runs of `now` and nothing else: a payout leaves nothing payable
    and no debt."""
    for merchant_id in merchants:
        made = await one_value(
            conn,
            """
            SELECT count(*) FROM merchant_payout_run
            WHERE merchant_id = %(merchant)s AND state = 'payout_made'
              AND updated_at = %(now)s
            """,
            {"merchant": merchant_id, "now": now},
            int,
        )
        if made == 0:
            continue
        balance = await merchant_balance(conn, merchant_id, now)
        for each in balance.currencies:
            assert each.payable_minor == 0, (merchant_id, each)


# --- once drained ---------------------------------------------------------------------


@dataclass(frozen=True)
class _InCurrency:
    currency: Currency


@dataclass(frozen=True, kw_only=True)
class _BothSides:
    id: PayoutInstructionId
    state: TransferState
    currency: Currency
    theirs: str | None
    shown: bool  # by our bank
    unasked: bool  # it came back after a polled rail was last asked


@dataclass(frozen=True, kw_only=True)
class _BothConversions:
    id: PayoutConversionId
    state: ConversionState
    sell_currency: Currency
    settled: bool | None
    shown: bool


async def _said_by_people(conn: Connection) -> set[Currency]:
    """Where a person said what an entry of a rail is, right or wrong."""
    found = await fetch_all(
        conn,
        """
        SELECT DISTINCT e.currency
        FROM bank_match m JOIN bank_entry e ON e.id = m.entry_id
        WHERE m.actor_kind = 'staff' ORDER BY e.currency
        """,
        {},
        _InCurrency,
    )
    return {each.currency for each in found}


async def _check_as_the_rail_has_them(conn: Connection, unclear: set[Currency]) -> None:
    """One given up was never made, or a person said that its entry is another's: once
    our bank showed it, we asked the rail. One that came back too late for a poll is
    known only from the bank, unless that hid it (`unclear`; docs/design-payouts.md
    §10, open)."""
    said = await _said_by_people(conn)
    transfers = await fetch_all(
        conn,
        """
        SELECT i.id, i.state, i.currency, f.status::text AS theirs,
               EXISTS (SELECT 1 FROM bank_match m
                       WHERE m.instruction_id = i.id AND m.side = 'out') AS shown,
               a.status_mode = 'poll' AND EXISTS (
                 SELECT 1 FROM fake_vendor.rail_fake_event e
                 WHERE e.transfer_id = f.id AND e.kind = 'returned'
                   AND e.occurred_at >= i.updated_at + %(looked_for)s) AS unasked
        FROM payout_instruction i
        JOIN rail_account a ON a.id = i.rail_account_id
        LEFT JOIN fake_vendor.rail_fake_transfer f ON f.reference = i.id::text
        ORDER BY i.id, f.id, a.id
        """,
        {"looked_for": RETURNS_LOOKED_FOR},
        _BothSides,
    )
    for each in transfers:
        match each.state:
            case (
                TransferState.REQUESTED
                | TransferState.PENDING
                | TransferState.NEEDS_PERSON
            ):
                raise AssertionError(f"never ended: {each}")
            case TransferState.PAID:
                hidden = each.unasked and each.currency in unclear
                assert each.theirs == "paid" or hidden, each
            case TransferState.RETURNED:
                assert each.theirs == "returned", each
            case TransferState.FAILED:  # refused, and never made
                assert each.theirs in (None, "failed"), each
            case TransferState.GIVEN_UP:
                assert each.theirs is None or each.currency in said, each
                assert each.theirs is None or not each.shown, each
    conversions = await fetch_all(
        conn,
        """
        SELECT c.id, c.state, c.sell_currency, f.settled,
               EXISTS (SELECT 1 FROM bank_match m WHERE m.conversion_id = c.id) AS shown
        FROM payout_conversion c
        LEFT JOIN fake_vendor.rail_fake_conversion f ON f.reference = c.id::text
        ORDER BY c.id, f.id
        """,
        {},
        _BothConversions,
    )
    for conversion in conversions:
        match conversion.state:
            case (
                ConversionState.REQUESTED
                | ConversionState.BOOKED
                | ConversionState.NEEDS_PERSON
            ):
                raise AssertionError(f"never ended: {conversion}")
            case ConversionState.SETTLED:
                assert conversion.settled is True, conversion
            case ConversionState.REFUSED:
                assert conversion.settled is None, conversion
            case ConversionState.GIVEN_UP:
                made = conversion.settled is not None
                assert not made or conversion.sell_currency in said, conversion
                assert not made or not conversion.shown, conversion


@dataclass(frozen=True, kw_only=True)
class _RailEntry:
    remittance: str
    currency: Currency
    faults: list[str]
    by_a_person: bool
    matched_to: str | None
    also_named: str | None  # by the rail's own id


async def _unclear_currencies(conn: Connection) -> set[Currency]:
    """Where the bank named nothing or took a charge, or a person said what an entry
    is. Every other entry of a rail's is matched to the one thing it names."""
    entries = await fetch_all(
        conn,
        """
        SELECT e.remittance, e.currency, t.faults,
          coalesce(m.actor_kind = 'staff', false) AS by_a_person,
          coalesce(m.instruction_id, m.conversion_id)::text AS matched_to,
          coalesce(i.provider_transfer_id, c.provider_conversion_id) AS also_named
        FROM bank_entry e
        JOIN bank_account b ON b.id = e.bank_account_id
        JOIN fake_vendor.bank_fake_transaction t
          ON t.account = b.name AND t.transaction_id = e.vendor_entry_id
        LEFT JOIN bank_match m ON m.entry_id = e.id
        LEFT JOIN payout_instruction i ON i.id = m.instruction_id
        LEFT JOIN payout_conversion c ON c.id = m.conversion_id
        WHERE t.counterparty = 'Fake Rail Ltd'
        ORDER BY e.id, t.seq, i.id, c.id
        """,
        {},
        _RailEntry,
    )
    unclear: set[Currency] = set()
    for entry in entries:
        if entry.by_a_person or {"no_reference", "short"} & set(entry.faults):
            unclear.add(entry.currency)
    for entry in entries:
        if entry.currency in unclear:
            continue
        assert entry.matched_to is not None, entry
        names = {entry.matched_to, entry.also_named}
        assert not names.isdisjoint(tokens(entry.remittance)), entry
    return unclear


async def check_payouts_drained(conn: Connection) -> None:
    """Every payout ended, as the rail has it, and nothing is in transit: our bank
    showed all of it, unless it hid what an entry was or a person said so."""
    open_ones = await one_value(
        conn,
        "SELECT count(*) FROM merchant_payout"
        " WHERE state IN ('awaiting_approval', 'funding', 'instructed')",
        {},
        int,
    )
    assert open_ones == 0, f"{open_ones} payouts never ended"
    unclear = await _unclear_currencies(conn)
    await _check_as_the_rail_has_them(conn, unclear)
    left = [row for row in await in_transit(conn) if row.currency not in unclear]
    assert left == [], left


@dataclass(frozen=True)
class _Chain:
    merchant_id: MerchantId
    scheduled: int


async def check_one_run_is_scheduled(conn: Connection) -> None:
    """Each merchant's chain of months neither ended nor split."""
    chains = await fetch_all(
        conn,
        """
        SELECT s.merchant_id,
          (SELECT count(*) FROM outbox o JOIN outbox_delivery d ON d.message_id = o.id
           WHERE o.message_type = 'merchant_payout_due' AND d.handled_at IS NULL
             AND o.payload ->> 'merchant_id' = s.merchant_id::text) AS scheduled
        FROM (SELECT DISTINCT merchant_id FROM merchant_payout_destination) s
        ORDER BY s.merchant_id
        """,
        {},
        _Chain,
    )
    for chain in chains:
        assert chain.scheduled == 1, chain


# --- how far a run went ---------------------------------------------------------------


PAYOUT_REACHED = (
    "a payout paid",
    "a payout failed",
    "a payout returned",
    "a payout withdrawn: refused",
    "a payout withdrawn: balance_changed",
    "a payout withdrawn: currency_changed",
    "a payout in more than one transfer",
    "a payout of two currencies",
    "a reserve given back",
    "a month carried over",
    "a conversion settled",
    "a conversion given up",
    "a transfer given up",
    "a transfer made after it was given up",
    "a transfer matched as it left",
    "a transfer matched as it came back",
    "a conversion matched on both sides",
    "two merchants' payouts sent",
    "a return's order held, then released",
    "a transit account cleared",
)


@dataclass(frozen=True)
class _Name:
    name: str


async def payouts_reached(conn: Connection) -> set[str]:
    found = await fetch_all(
        conn,
        """
        SELECT 'a payout ' || state::text AS name FROM merchant_payout
        UNION SELECT 'a payout withdrawn: ' || reason::text
          FROM merchant_payout_decision
          WHERE reason IS NOT NULL
        UNION SELECT 'a payout in more than one transfer' FROM payout_instruction
          WHERE number > 1
        UNION SELECT 'a payout of two currencies' FROM merchant_payout_part
          GROUP BY payout_id HAVING count(*) > 1
        UNION SELECT 'a reserve given back' FROM reserve_use
        UNION SELECT 'a month carried over' FROM merchant_payout_run
          WHERE state = 'carried_over'
        UNION SELECT 'a conversion ' || replace(state::text, '_', ' ')
          FROM payout_conversion_step
        UNION SELECT 'a transfer ' || replace(state::text, '_', ' ')
          FROM payout_instruction_step
        UNION SELECT 'a transfer made after it was given up'
          FROM payout_instruction_step s JOIN payout_instruction_step later
            ON later.instruction_id = s.instruction_id AND later.number > s.number
          WHERE s.state = 'given_up'
        UNION SELECT CASE m.side WHEN 'out' THEN 'a transfer matched as it left'
                     ELSE 'a transfer matched as it came back' END
          FROM bank_match m WHERE m.instruction_id IS NOT NULL
        UNION SELECT 'a conversion matched on both sides' FROM bank_match
          WHERE conversion_id IS NOT NULL
          GROUP BY conversion_id HAVING count(DISTINCT side) = 2
        UNION SELECT 'two merchants'' payouts sent' FROM payout_instruction i
          JOIN merchant_payout p ON p.id = i.payout_id
          JOIN merchant_payout_run r ON r.id = p.run_id
          HAVING count(DISTINCT r.merchant_id) > 1
        UNION SELECT 'a return''s order held, then released'
          FROM return_request q JOIN merchant_payout_order o ON o.order_id = q.order_id
          JOIN merchant_payout p ON p.id = o.payout_id
          WHERE q.requested_at < p.created_at
        UNION SELECT 'a transit account cleared' FROM journal_line
          WHERE account_kind = 'merchant_payout_in_transit'
          GROUP BY account_scope, currency HAVING sum(amount_minor) = 0
        ORDER BY name
        """,
        {},
        _Name,
    )
    return {each.name for each in found} & set(PAYOUT_REACHED)
