"""What the payment and order fuzzers share (docs/design-architecture.md §10):
the rules that must hold after every action, the rules after a drain, and
the worker steps both machines take (catch up, crash inside a local step,
crash around an effect's call). Each is a plain function on the test
database's worker connection."""

import random
import uuid
from collections.abc import Container, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

import httpx2
import postgresql_kit.connection
from messaging_kit.codec import UndecodableFact
from postgresql_kit.connection import Connect, transaction
from postgresql_kit.rows import fetch_all, one_row, one_value
from psycopg.rows import class_row

from mor.audit import ActorKind
from mor.db.connect import Connection, connect
from mor.ids import (
    BankEntryId,
    BankTransactionId,
    CheckoutSessionId,
    OrderId,
    PaymentAttemptId,
    PspLineId,
    PspPayoutId,
    PspRefundId,
    SettlementPayoutId,
)
from mor.messaging import consumers
from mor.messaging.delivery import (
    Candidate,
)
from mor.messaging.facts import AggregateType, MessageType, decode
from mor.messaging.guard import DuplicateGuard
from mor.messaging.routing import ConsumerName, Local, consumer_kind
from mor.messaging.worker import handle_delivery
from tests.helpers import ENV, TEST_URL, crash, local_consumer, run_all_but


# --- after every action -------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class _SessionCounts:
    id: CheckoutSessionId
    state: str
    open_count: int
    person: int
    orders: int
    ending: int


async def check_sessions_match_their_attempts(conn: Connection) -> None:
    async with conn.cursor(row_factory=class_row(_SessionCounts)) as cur:
        await cur.execute(
            """
            SELECT s.id, s.state::text AS state,
              (SELECT count(*) FROM payment_attempt a WHERE a.session_id = s.id
                 AND a.state IN ('requested', 'action_required', 'authorised',
                                 'cancelling')) AS open_count,
              (SELECT count(*) FROM payment_attempt a WHERE a.session_id = s.id
                 AND a.state = 'needs_person') AS person,
              (SELECT count(*) FROM order_ o WHERE o.session_id = s.id) AS orders,
              (SELECT count(*) FROM outbox_delivery d
                JOIN payment_attempt a ON a.id = d.aggregate_id
                WHERE a.session_id = s.id AND d.handled_at IS NULL
                  AND d.consumer IN ('session_payment_ended', 'order_create'))
                AS ending
            FROM checkout_session s
            ORDER BY s.id
            """
        )
        sessions = await cur.fetchall()
    for counted in sessions:
        session_id = counted.id
        state = counted.state
        open_count = counted.open_count
        person = counted.person
        orders = counted.orders
        ending = counted.ending
        match state:
            case "paying":
                # Or its attempt has ended and the session's own step, back
                # to quoted or on to its order, is still to run.
                assert open_count == 1 or person > 0 or ending > 0, session_id
                assert orders == 0
            case "completed":
                assert orders == 1 and open_count == 0, session_id
            case "quoted" | "quoting" | "refused" | "expired" | "open":
                assert open_count == 0 and orders == 0, (session_id, state)
            case _:
                raise AssertionError(state)


@dataclass(frozen=True)
class _CaptureSums:
    booked: int
    ordered: int


async def check_orders_are_booked(conn: Connection) -> None:
    """Each order has its one capture entry, and the captures put exactly
    the captured amounts into `psp_clearing` (settlement takes them out:
    check_settlement)."""
    unbooked = await one_value(
        conn,
        """
        SELECT count(*) FROM order_ o
        WHERE NOT EXISTS (SELECT 1 FROM journal_entry e
          WHERE e.idempotency_key = 'capture:' || o.attempt_id::text)
        """,
        {},
        int,
    )
    assert unbooked == 0, f"{unbooked} orders without their capture entry"
    sums = await one_row(
        conn,
        """
        SELECT
          (SELECT coalesce(sum(l.amount_minor), 0) FROM journal_line l
            JOIN journal_entry e ON e.id = l.entry_id
            WHERE l.account_kind = 'psp_clearing'
              AND e.idempotency_key LIKE 'capture:%%') AS booked,
          (SELECT coalesce(sum(a.amount_minor), 0) FROM order_ o
            JOIN payment_attempt a ON a.id = o.attempt_id) AS ordered
        """,
        {},
        _CaptureSums,
    )
    assert sums.booked == sums.ordered, sums


@dataclass(frozen=True, kw_only=True)
class _ChargeRow:
    reference: str
    state: str | None
    charged: int
    amount: int | None
    declined_first: bool


async def check_the_psp_charged_nothing_twice_or_unseen(conn: Connection) -> None:
    async with conn.cursor(row_factory=class_row(_ChargeRow)) as cur:
        await cur.execute(
            """
            SELECT c.reference, a.state::text AS state, c.amount_minor AS charged,
                   a.amount_minor AS amount,
                   EXISTS (SELECT 1 FROM fake_vendor.psp_fake_payment p
                           JOIN fake_vendor.psp_fake_event v ON v.payment_id = p.id
                           WHERE p.reference = c.reference AND v.kind = 'declined')
                     AS declined_first
            FROM fake_vendor.psp_fake_charge c
            LEFT JOIN payment_attempt a ON a.id::text = c.reference
            ORDER BY c.seq, a.id
            """
        )
        charges = await cur.fetchall()
    references: set[str] = set()
    for charge in charges:
        reference = charge.reference
        state = charge.state
        charged = charge.charged
        amount = charge.amount
        assert reference not in references, f"{reference} charged twice"
        references.add(reference)
        assert state is not None, f"a charge for no attempt: {reference}"
        assert charged == amount, (reference, charged, amount)
        if state == "declined" and charge.declined_first:
            continue  # the PSP took it after all, and we have not heard yet
        # A charge we have not heard of yet leaves the attempt open.
        assert state in (
            "captured",
            "captured_again",
            "needs_person",
            "requested",
            "action_required",
            "authorised",
            "cancelling",
        ), (reference, state)


@dataclass(frozen=True)
class _Reference:
    reference: str


async def check_one_psp_payment_per_attempt(conn: Connection) -> None:
    """A keyed account replays a resent create; on an unkeyed one we never
    resend. Either way one payment per reference, so a buyer can never be
    shown, or pay, a second one."""
    repeated = await fetch_all(
        conn,
        "SELECT reference FROM fake_vendor.psp_fake_payment"
        " GROUP BY reference HAVING count(*) > 1 ORDER BY reference",
        {},
        _Reference,
    )
    assert repeated == [], repeated


@dataclass(frozen=True)
class _Moves:
    attempt_id: PaymentAttemptId
    moves: list[str]


async def check_each_attempt_moves_once(conn: Connection) -> None:
    """The facts of an attempt's moves, in the order they were written: none
    twice, and none after its end but a capture the PSP made all the same, which
    is refunded, or a person's when its amount is another. Two steps that both
    moved it would else go unseen: the order's unique key hides a second capture."""
    attempts = await fetch_all(
        conn,
        """
        SELECT o.aggregate_id AS attempt_id,
               array_agg(o.message_type::text ORDER BY o.seq) AS moves
        FROM outbox o
        WHERE o.message_type IN (
          'payment_action_required', 'payment_authorised', 'payment_cancel_wanted',
          'payment_captured', 'payment_declined', 'payment_expired',
          'payment_cancelled', 'payment_needs_person', 'payment_captured_again')
        GROUP BY o.aggregate_id ORDER BY o.aggregate_id
        """,
        {},
        _Moves,
    )
    for attempt in attempts:
        assert len(set(attempt.moves)) == len(attempt.moves), attempt
        for number, moved in enumerate(attempt.moves):
            after = attempt.moves[number + 1 :]
            match moved:
                case (
                    "payment_captured"
                    | "payment_needs_person"
                    | "payment_captured_again"
                ):
                    assert after == [], attempt
                case "payment_declined" | "payment_expired" | "payment_cancelled":
                    assert after in (
                        [],
                        ["payment_needs_person"],
                        ["payment_captured_again"],
                    ), attempt
                case _:
                    pass


@dataclass(frozen=True)
class _SeriesRow:
    code: str
    next_number: int
    numbers: list[int]


@dataclass(frozen=True)
class _InvoiceNumber:
    number_text: str


async def check_invoice_numbers(conn: Connection) -> None:
    """Per series 1…n, the credit notes' too, no gap and no repeat, and the
    counter one past the last; each invoice for exactly what its payment captured."""
    async with conn.cursor(row_factory=class_row(_SeriesRow)) as series_cur:
        await series_cur.execute(
            """
            SELECT s.code, s.next_number,
              coalesce((SELECT array_agg(i.number ORDER BY i.number)
                        FROM (SELECT series, number FROM invoice
                              UNION ALL SELECT series, number FROM credit_note) i
                        WHERE i.series = s.code), '{}') AS numbers
            FROM invoice_series s
            ORDER BY s.code
            """
        )
        all_series = await series_cur.fetchall()
    for series in all_series:
        numbers = series.numbers
        assert numbers == list(range(1, len(numbers) + 1)), (series.code, numbers)
        assert series.next_number == len(numbers) + 1, series
    wrong = await fetch_all(
        conn,
        """
        SELECT i.number_text FROM invoice i
        JOIN order_ o ON o.id = i.order_id
        JOIN payment_attempt a ON a.id = o.attempt_id
        WHERE i.total_minor <> a.amount_minor
           OR i.currency <> a.currency
           OR i.total_minor <> (SELECT sum(l.amount_minor)
                                FROM invoice_line l WHERE l.invoice_id = i.id)
        ORDER BY i.number_text
        """,
        {},
        _InvoiceNumber,
    )
    assert wrong == [], wrong


@dataclass(frozen=True, kw_only=True)
class _SettlementSumsRow:
    fees_booked: int
    fees_of_lines: int
    in_transit: int
    nets: int
    rounding_booked: int
    rounding_said: int
    open_with_rounding: int


@dataclass(frozen=True)
class _SettledLine:
    vendor_line_id: PspLineId


async def check_settlement_is_booked_once(conn: Connection) -> None:
    """Settlement's rows and the ledger agree (docs/design-payments.md §7,
    design-payments.md §7): a booked line has its order, its second capture
    or its refund, and its one entry unless it moved nothing (a refund's fee and a
    dispute's may be zero), taking its fee out of `psp_clearing`; a booked payout put
    its net on the way to the bank; the rounding entries hold exactly the
    rounding each payout says is booked, and only a balanced payout has
    any; what is in transit is the booked nets less the credits matched to
    them in the bank. A line booked twice, a payout booked without its
    row, or a rounding change lost or doubled breaks one of the sums."""
    unbooked = await fetch_all(
        conn,
        """
        SELECT l.vendor_line_id FROM settlement_line l
        WHERE l.state = 'booked' AND (
          (l.refund_id IS NULL AND NOT EXISTS (
            SELECT 1 FROM order_ o WHERE o.attempt_id = l.attempt_id)
           AND NOT EXISTS (SELECT 1 FROM payment_attempt a
             WHERE a.id = l.attempt_id AND a.state = 'captured_again'))
          OR (l.refund_id IS NULL AND l.provider_dispute_id IS NULL
              OR l.fee_minor <> 0) AND NOT EXISTS (
            SELECT 1 FROM journal_entry e WHERE e.idempotency_key =
              'settlement:' || l.account_id::text || ':' || l.vendor_line_id))
        ORDER BY l.vendor_line_id
        """,
        {},
        _SettledLine,
    )
    assert unbooked == [], unbooked
    sums = await one_row(
        conn,
        """
        SELECT
          (SELECT coalesce(sum(l.amount_minor), 0) FROM journal_line l
            JOIN journal_entry e ON e.id = l.entry_id
            WHERE l.account_kind = 'psp_clearing'
              AND e.idempotency_key LIKE 'settlement:%%') AS fees_booked,
          (SELECT coalesce(-sum(fee_minor), 0) FROM settlement_line
            WHERE state = 'booked') AS fees_of_lines,
          (SELECT coalesce(sum(amount_minor), 0) FROM journal_line
            WHERE account_kind = 'payout_in_transit') AS in_transit,
          (SELECT coalesce(sum(net_minor), 0) FROM settlement_payout
            WHERE booked_at IS NOT NULL)
          - (SELECT coalesce(sum(e.amount_minor), 0) FROM bank_match m
              JOIN bank_entry e ON e.id = m.entry_id
              WHERE m.payout_id IS NOT NULL) AS nets,
          (SELECT coalesce(sum(l.amount_minor), 0) FROM journal_line l
            JOIN journal_entry e ON e.id = l.entry_id
            WHERE l.account_kind = 'psp_clearing'
              AND e.idempotency_key LIKE 'payout-rounding:%%') AS rounding_booked,
          (SELECT coalesce(sum(rounding_minor), 0) FROM settlement_payout)
            AS rounding_said,
          (SELECT count(*) FROM settlement_payout
            WHERE reconciliation = 'open' AND rounding_minor <> 0)
            AS open_with_rounding
        """,
        {},
        _SettlementSumsRow,
    )
    assert sums.fees_booked == sums.fees_of_lines, sums
    assert sums.in_transit == sums.nets, sums
    assert sums.rounding_booked == sums.rounding_said, sums
    assert sums.open_with_rounding == 0, sums


@dataclass(frozen=True, kw_only=True)
class _BankSumsRow:
    entries: int
    entries_booked: int
    matches: int
    entries_matched: int
    sides_matched: int
    carriers_paid: int
    matches_booked: int
    in_bank: int
    shown: int
    in_suspense: int
    unexplained: int


async def check_bank_is_booked_once(conn: Connection) -> None:
    """The bank's rows and the ledger agree (docs/design-payments.md §7, the
    bank statement): every stored entry has its one entry in `bank`, every
    match its one entry out of suspense, no entry is matched twice, nor a side of a
    payout, a transfer or a conversion (a carrier is paid many times), and suspense
    holds exactly the entries that nothing explains. An
    entry booked twice or a match lost or doubled breaks one of the sums."""
    sums = await one_row(
        conn,
        """
        SELECT
          (SELECT count(*) FROM bank_entry) AS entries,
          (SELECT count(*) FROM journal_entry
            WHERE idempotency_key LIKE 'bank-entry:%%') AS entries_booked,
          (SELECT count(*) FROM bank_match) AS matches,
          (SELECT count(DISTINCT entry_id) FROM bank_match) AS entries_matched,
          (SELECT count(DISTINCT (payout_id, instruction_id, conversion_id, side))
            FROM bank_match WHERE carrier IS NULL) AS sides_matched,
          (SELECT count(*) FROM bank_match WHERE carrier IS NOT NULL)
            AS carriers_paid,
          (SELECT count(*) FROM journal_entry
            WHERE idempotency_key LIKE 'bank-match:%%') AS matches_booked,
          (SELECT coalesce(sum(amount_minor), 0) FROM journal_line
            WHERE account_kind = 'bank') AS in_bank,
          (SELECT coalesce(sum(amount_minor), 0) FROM bank_entry) AS shown,
          (SELECT coalesce(sum(amount_minor), 0) FROM journal_line
            WHERE account_kind = 'bank_suspense') AS in_suspense,
          (SELECT coalesce(-sum(e.amount_minor), 0) FROM bank_entry e
            WHERE NOT EXISTS (SELECT 1 FROM bank_match m
                              WHERE m.entry_id = e.id)) AS unexplained
        """,
        {},
        _BankSumsRow,
    )
    assert sums.entries == sums.entries_booked, sums
    assert sums.matches == sums.entries_matched, sums
    assert sums.matches == sums.sides_matched + sums.carriers_paid, sums
    assert sums.matches == sums.matches_booked, sums
    assert sums.in_bank == sums.shown, sums
    assert sums.in_suspense == sums.unexplained, sums


@dataclass(frozen=True, kw_only=True)
class _MatchRow:
    entry_id: BankEntryId
    payout_id: SettlementPayoutId
    actor_kind: ActorKind
    own_payout: bool


@dataclass(frozen=True)
class CreditLink:
    """A bank credit that is a PSP's payout."""

    entry_id: BankEntryId
    payout_id: SettlementPayoutId


async def check_bank_matches(
    conn: Connection, links: Mapping[BankEntryId, SettlementPayoutId]
) -> None:
    """Every match is one the model knows: a person's is a link the machine
    sent and saw accepted (`links`), each of those still stands, and the
    rule's own pairs a credit with the payout the fake sent it for."""
    async with conn.cursor(row_factory=class_row(_MatchRow)) as cur:
        await cur.execute(
            """
            SELECT m.entry_id, m.payout_id, m.actor_kind,
              EXISTS (SELECT 1 FROM fake_vendor.bank_fake_transaction t
                      WHERE t.transaction_id = e.vendor_entry_id
                        AND t.payout_id = p.vendor_payout_id) AS own_payout
            FROM bank_match m
            JOIN bank_entry e ON e.id = m.entry_id
            JOIN settlement_payout p ON p.id = m.payout_id
            ORDER BY m.entry_id, m.payout_id
            """
        )
        matches = await cur.fetchall()
    by_a_person: dict[BankEntryId, SettlementPayoutId] = {}
    for match_seen in matches:
        if match_seen.actor_kind == ActorKind.STAFF:
            by_a_person[match_seen.entry_id] = match_seen.payout_id
        else:
            assert match_seen.own_payout, match_seen
    assert by_a_person == links


@dataclass(frozen=True, kw_only=True)
class _BankCreditRow:
    faults: list[str]
    entry_id: BankEntryId | None
    payout_id: SettlementPayoutId
    matched_entry_id: BankEntryId | None


@dataclass(frozen=True)
class _BankTransaction:
    transaction_id: BankTransactionId
    amount_minor: int
    description: str


@dataclass(frozen=True)
class _BankAccountName:
    name: str


async def check_bank_drained(
    conn: Connection, links: Mapping[BankEntryId, SettlementPayoutId]
) -> None:
    """Every transaction the fake bank booked is stored once, our `bank`
    equals each fake account's balance, and each payout's credit is matched
    unless its fault hid the reference: a clean, short or twice-listed
    credit matched, one with no or a cut reference left for a person, one
    that never arrived never stored. What a person linked first (`links`)
    stands: that payout keeps the credit they gave it, and a payout whose
    own credit they gave to another stays unmatched."""
    unread = await fetch_all(
        conn,
        """
        SELECT t.transaction_id, t.amount_minor, t.description
        FROM fake_vendor.bank_fake_transaction t
        WHERE t.state = 'booked' AND NOT EXISTS (
          SELECT 1 FROM bank_entry e WHERE e.vendor_entry_id = t.transaction_id)
        ORDER BY t.seq
        """,
        {},
        _BankTransaction,
    )
    assert unread == [], f"bank transactions never stored: {unread}"
    off = await fetch_all(
        conn,
        """
        SELECT f.name FROM fake_vendor.bank_fake_account f
        JOIN bank_account a ON a.name = f.name
        WHERE f.balance_minor <> (
          SELECT coalesce(sum(l.amount_minor), 0) FROM journal_line l
          WHERE l.account_kind = 'bank' AND l.account_scope = a.id::text)
        ORDER BY f.name
        """,
        {},
        _BankAccountName,
    )
    assert off == [], f"accounts whose balance is not our `bank`: {off}"
    async with conn.cursor(row_factory=class_row(_BankCreditRow)) as credits_cur:
        await credits_cur.execute(
            """
            SELECT DISTINCT ON (t.payout_id) t.faults, e.id AS entry_id,
              p.id AS payout_id, m.entry_id AS matched_entry_id
            FROM fake_vendor.bank_fake_transaction t
            LEFT JOIN bank_entry e ON e.vendor_entry_id = t.transaction_id
            LEFT JOIN settlement_payout p ON p.vendor_payout_id = t.payout_id
            LEFT JOIN bank_match m ON m.payout_id = p.id
            WHERE t.payout_id IS NOT NULL
            ORDER BY t.payout_id, t.seq, e.id, p.id, m.entry_id
            """
        )
        credits_seen = await credits_cur.fetchall()
    linked_payouts = set(links.values())
    for credit_seen in credits_seen:
        faults = set(credit_seen.faults)
        arrived = "never_arrives" not in faults
        assert (credit_seen.entry_id is not None) == arrived, credit_seen
        if credit_seen.payout_id in linked_payouts:
            # check_bank_matches holds which credit the person gave it.
            assert credit_seen.matched_entry_id in links, credit_seen
        elif (
            not arrived
            or faults & {"no_reference", "reference_cut"}
            or credit_seen.entry_id in links
        ):
            assert credit_seen.matched_entry_id is None, credit_seen
        else:
            assert credit_seen.matched_entry_id == credit_seen.entry_id, credit_seen


async def check_no_advisory_lock_is_held(conn: Connection) -> None:
    held = await one_value(
        conn,
        "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory'"
        " AND database = (SELECT oid FROM pg_database"
        " WHERE datname = current_database())",
        {},
        int,
    )
    assert held == 0, f"{held} advisory locks held"


async def check_every_moment(conn: Connection) -> None:
    """The rules that hold in any snapshot, also while workers run
    (tests/concurrent/)."""
    await check_sessions_match_their_attempts(conn)
    await check_orders_are_booked(conn)
    await check_the_psp_charged_nothing_twice_or_unseen(conn)
    await check_one_psp_payment_per_attempt(conn)
    await check_each_attempt_moves_once(conn)
    await check_invoice_numbers(conn)
    await check_settlement_is_booked_once(conn)
    await check_bank_is_booked_once(conn)


async def check_every_action(conn: Connection) -> None:
    """Between two serial actions, when no worker is mid-step: also no
    advisory lock held."""
    await check_every_moment(conn)
    await check_no_advisory_lock_is_held(conn)


# --- after draining with faults off ---------------------------------------------


@dataclass(frozen=True)
class _StuckAttempt:
    id: PaymentAttemptId
    state: str


@dataclass(frozen=True)
class _UninvoicedOrder:
    id: OrderId


async def check_drained(conn: Connection) -> None:
    """No attempt stuck; every charge the PSP made is booked, refunded or
    waits on a person; every order has its invoice."""
    stuck = await fetch_all(
        conn,
        "SELECT id, state::text AS state FROM payment_attempt"
        " WHERE state IN ('requested', 'authorised', 'cancelling') ORDER BY id",
        {},
        _StuckAttempt,
    )
    assert stuck == [], f"attempts stuck after the drain: {stuck}"
    unbooked = await fetch_all(
        conn,
        """
        SELECT c.reference FROM fake_vendor.psp_fake_charge c
        JOIN payment_attempt a ON a.id::text = c.reference
        WHERE a.state NOT IN ('captured', 'captured_again', 'needs_person')
        ORDER BY c.reference
        """,
        {},
        _Reference,
    )
    assert unbooked == [], f"charges neither booked nor with a person: {unbooked}"
    uninvoiced = await fetch_all(
        conn,
        "SELECT o.id FROM order_ o"
        " WHERE NOT EXISTS (SELECT 1 FROM invoice i WHERE i.order_id = o.id)"
        " ORDER BY o.id",
        {},
        _UninvoicedOrder,
    )
    assert uninvoiced == [], f"orders without an invoice after the drain: {uninvoiced}"


@dataclass(frozen=True, kw_only=True)
class _SessionEnd:
    state: str
    orders: int
    invoices: int
    attempts: str | None


@dataclass(frozen=True)
class _IssuedNumber:
    number: int


async def check_each_approval_ended(
    conn: Connection, sessions: int, guard: DuplicateGuard
) -> None:
    """After a drain, where each of the run's sessions had one payment, which
    its buyer approved: each ends in its order and invoice, the invoices
    numbered 1…n, or, on an account with no duplicate guard whose call may or
    may not have gone out, with a person (design-architecture §5)."""
    ends = await fetch_all(
        conn,
        """
        SELECT s.state::text AS state,
          (SELECT count(*) FROM order_ o WHERE o.session_id = s.id) AS orders,
          (SELECT count(*) FROM order_ o JOIN invoice i ON i.order_id = o.id
            WHERE o.session_id = s.id) AS invoices,
          (SELECT string_agg(a.state::text, ',' ORDER BY a.number)
            FROM payment_attempt a WHERE a.session_id = s.id) AS attempts
        FROM checkout_session s
        ORDER BY s.id
        """,
        {},
        _SessionEnd,
    )
    assert len(ends) == sessions, ends
    invoiced = 0
    for end in ends:
        if end.state == "completed":
            assert end.orders == 1 and end.invoices == 1, ends
            assert end.attempts == "captured", ends
            invoiced += 1
        else:
            assert end.state == "paying" and end.orders == 0, ends
            assert end.attempts == "needs_person", ends
            assert guard == DuplicateGuard.NONE, ends
    issued = await fetch_all(
        conn, "SELECT number FROM invoice ORDER BY number", {}, _IssuedNumber
    )
    numbers = [one.number for one in issued]
    assert numbers == list(range(1, invoiced + 1)), numbers


# The exception each fault the fake cut a line with must give.
EXCEPTION_OF_FAULT = {
    "unknown_reference": "unknown_reference",
    "gross_differs": "amount_differs",
    "unknown_type": "unknown_type",
}


@dataclass(frozen=True, kw_only=True)
class _SettledLineRow:
    id: PspLineId
    fault: str | None
    type: str
    reference: str
    settled_again: bool
    state: str | None
    kind: str | None
    attempt_state: str | None
    refund_id: PspRefundId | None
    asked: bool  # a try of ours is that refund


@dataclass(frozen=True, kw_only=True)
class _BatchRow:
    id: PspPayoutId
    fault: str | None
    booked: bool
    reconciliation: str | None
    numerator: int | None
    denominator: int | None


@dataclass(frozen=True)
class _ClearingRow:
    booked: int
    expected: int


async def check_settlement_drained(conn: Connection) -> None:
    """Everything the fake settled is in our books, each line once and as
    its fault says (docs/design-payments.md §7): a clean line booked, a
    faulty one its exception, a payment settled again booked by exactly one
    of its lines, a line whose payment went to a person (no
    guard) `not_captured`, a second capture booked unless its line came before we
    heard of the capture, a refund's line booked if a try of ours is that refund
    and `unknown_reference` if none is, a balance transfer counted;
    every batch's payout booked, and open exactly where the fake cut its net off, by
    that much (design-payments.md §7). `psp_clearing` then
    holds what the orders put in, less the fees booked and the nets the
    fake paid out, plus the rounding booked, plus second captures less what
    refunds paid and disputes took (in SGD, where the fake's
    units are ours)."""
    async with conn.cursor(row_factory=class_row(_SettledLineRow)) as lines_cur:
        await lines_cur.execute(
            """
            SELECT f.id, f.fault, f.type, f.reference,
                   EXISTS (SELECT 1 FROM fake_vendor.psp_fake_settlement_line again
                           WHERE again.reference = f.reference
                             AND again.fault = 'settled_again') AS settled_again,
                   l.state::text AS state,
                   x.kind::text AS kind, a.state::text AS attempt_state,
                   f.refund_id, EXISTS (SELECT 1 FROM refund_request t
                     WHERE t.provider_refund_id = f.refund_id) AS asked
            FROM fake_vendor.psp_fake_settlement_line f
            LEFT JOIN settlement_line l ON l.vendor_line_id = f.id
            LEFT JOIN settlement_exception x ON x.line_id = l.id
            LEFT JOIN payment_attempt a ON a.id::text = f.reference
            ORDER BY f.seq, l.id, a.id
            """
        )
        settled_lines = await lines_cur.fetchall()
    booked_of_settled_again: dict[str, int] = {}
    for settled in settled_lines:
        line_id = settled.id
        fault = settled.fault
        line_type = settled.type
        state = settled.state
        kind = settled.kind
        attempt_state = settled.attempt_state
        assert state is not None, f"settled line {line_id} never stored"
        if attempt_state == "needs_person":
            assert (state, kind) == ("exception", "not_captured"), line_id
        elif attempt_state == "captured_again" and kind == "not_captured":
            assert state == "exception", line_id
        elif line_type == "balance_transfer":
            assert (state, kind) == ("counted", None), (line_id, state, kind)
        elif settled.settled_again:
            # Which of its lines is booked depends on what was stored when the
            # first of them was booked; the others are the exception.
            booked_so_far = booked_of_settled_again.setdefault(settled.reference, 0)
            if state == "booked":
                booked_of_settled_again[settled.reference] = booked_so_far + 1
            else:
                assert (state, kind) == ("exception", "settled_twice"), line_id
        elif settled.refund_id is not None and not settled.asked:
            assert (state, kind) == ("exception", "unknown_reference"), line_id
        elif fault is None:
            assert (state, kind) == ("booked", None), (line_id, state, kind)
        else:
            assert (state, kind) == ("exception", EXCEPTION_OF_FAULT[fault]), (
                line_id,
                fault,
                state,
                kind,
            )
    for reference, booked_lines in booked_of_settled_again.items():
        assert booked_lines == 1, (reference, booked_lines)
    async with conn.cursor(row_factory=class_row(_BatchRow)) as batches_cur:
        await batches_cur.execute(
            """
            SELECT f.id, f.fault, p.booked_at IS NOT NULL AS booked,
                   p.reconciliation::text AS reconciliation,
                   p.difference_numerator AS numerator,
                   p.difference_denominator AS denominator
            FROM fake_vendor.psp_fake_settlement_batch f
            LEFT JOIN settlement_payout p ON p.vendor_payout_id = f.id
            ORDER BY f.seq, p.id
            """
        )
        batches = await batches_cur.fetchall()
    for batch in batches:
        assert batch.booked, f"payout {batch.id} not booked after the drain"
        if batch.fault == "net_differs":
            # The fake paid one dollar less than its lines.
            difference = (batch.reconciliation, batch.numerator, batch.denominator)
            assert difference == ("open", -100, 1), batch
        else:
            assert batch.reconciliation == "balanced", batch
    unsettled = await one_value(
        conn,
        "SELECT count(*) FROM settlement_line WHERE state IN ('received', 'waiting')",
        {},
        int,
    )
    assert unsettled == 0, f"{unsettled} settlement lines left unsettled"
    clearing = await one_row(
        conn,
        """
        SELECT
          (SELECT coalesce(sum(amount_minor), 0) FROM journal_line
            WHERE account_kind = 'psp_clearing') AS booked,
          (SELECT coalesce(sum(a.amount_minor), 0) FROM order_ o
            JOIN payment_attempt a ON a.id = o.attempt_id)
          - (SELECT coalesce(sum(fee_minor), 0) FROM settlement_line
              WHERE state = 'booked')
          - (SELECT coalesce(sum(net_minor), 0)
              FROM fake_vendor.psp_fake_settlement_batch)
          + (SELECT coalesce(sum(rounding_minor), 0) FROM settlement_payout)
          + (SELECT coalesce(sum(amount_minor), 0) FROM refund
              WHERE reason = 'second_capture')
          - (SELECT coalesce(sum(r.amount_minor), 0) FROM refund_request t
              JOIN refund r ON r.id = t.refund_id WHERE t.outcome = 'succeeded')
          + (SELECT coalesce(sum(CASE v.kind WHEN 'funds_returned' THEN v.amount_minor
                                 ELSE -v.amount_minor END), 0)
              FROM dispute_event v WHERE v.kind IN ('funds_taken', 'funds_returned'))
            AS expected
        """,
        {},
        _ClearingRow,
    )
    assert clearing.booked == clearing.expected, clearing


# --- worker steps -----------------------------------------------------------------


async def catch_up(
    worker: Connection, http: httpx2.AsyncClient, now: datetime, rng: random.Random
) -> None:
    await run_all_but(worker, http, (), now, rng)


class _CrashBeforeCommit(Exception):
    """Ends a local step's transaction the way a crash would: unfinished."""


@dataclass(frozen=True)
class PlannedFault:
    """A fault waiting at a fake for its operation's next call."""

    operation: str
    fault: str


async def psp_faults_off(conn: Connection) -> None:
    """Every fault scripted at the fake PSP and not yet met goes, locked first
    in their order (the row-order check, `tests/row_order/`)."""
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


async def psp_faults_waiting(conn: Connection) -> int:
    return await one_value(
        conn, "SELECT count(*)::int FROM fake_vendor.psp_fake_fault_next", {}, int
    )


async def crash_in_a_local_step(
    candidate: Candidate,
    now: datetime,
    rng: random.Random,
    *,
    open_connection: Connect = postgresql_kit.connection.connect,
) -> None:
    """A local consumer's work done, and the worker gone before its one
    commit: nothing of it may stay (an invoice number taken, say)."""
    crashing = await connect(TEST_URL, open_connection=open_connection)
    try:
        try:
            async with transaction(crashing):
                await handle_delivery(
                    crashing, candidate, local_consumer(candidate), ENV, now, rng
                )
                raise _CrashBeforeCommit
        except _CrashBeforeCommit:
            pass
    finally:
        await crash(crashing)


@dataclass(frozen=True, kw_only=True)
class StoredDelivery:
    """A delivery and its fact, as stored."""

    message_id: uuid.UUID
    consumer: str
    aggregate_type: str
    aggregate_id: uuid.UUID
    message_type: str
    schema_version: int
    payload: str


def _local_ones(deliveries: Sequence[StoredDelivery]) -> list[StoredDelivery]:
    found: list[StoredDelivery] = []
    for delivery in deliveries:
        if isinstance(consumer_kind(ConsumerName(delivery.consumer)), Local):
            found.append(delivery)
    return found


async def handled_locally(worker: Connection) -> list[StoredDelivery]:
    """Every handled delivery of a local consumer, oldest first."""
    async with worker.cursor(row_factory=class_row(StoredDelivery)) as cur:
        await cur.execute(
            """
            SELECT d.message_id, d.consumer::text AS consumer,
                   o.aggregate_type::text AS aggregate_type, o.aggregate_id,
                   o.message_type::text AS message_type, o.schema_version,
                   o.payload::text AS payload
            FROM outbox_delivery d JOIN outbox o ON o.id = d.message_id
            WHERE d.handled_at IS NOT NULL ORDER BY o.seq, d.consumer
            """
        )
        return _local_ones(await cur.fetchall())


async def handled_of(
    conn: Connection, among: Container[ConsumerName]
) -> list[StoredDelivery]:
    found: list[StoredDelivery] = []
    for handled in await handled_locally(conn):
        if ConsumerName(handled.consumer) in among:
            found.append(handled)
    return found


async def due_locally(conn: Connection, now: datetime) -> list[StoredDelivery]:
    """Every delivery of a local consumer that is due and not handled yet,
    oldest first: also one a worker is at."""
    async with conn.cursor(row_factory=class_row(StoredDelivery)) as cur:
        await cur.execute(
            """
            SELECT d.message_id, d.consumer::text AS consumer,
                   o.aggregate_type::text AS aggregate_type, o.aggregate_id,
                   o.message_type::text AS message_type, o.schema_version,
                   o.payload::text AS payload
            FROM outbox_delivery d JOIN outbox o ON o.id = d.message_id
            WHERE d.handled_at IS NULL AND d.not_before <= %(now)s
            ORDER BY o.seq, d.consumer
            """,
            {"now": now},
        )
        return _local_ones(await cur.fetchall())


async def meet_again(
    chosen: StoredDelivery,
    now: datetime,
    rng: random.Random,
    *,
    open_connection: Connect = postgresql_kit.connection.connect,
) -> None:
    """A fact handed to its local consumer once more, past the inbox, and
    committed, as a broker's redelivery could: one handled already, or one a
    worker may be at. A consumer may
    emit its facts again (decoding a stored webhook does, by design); the
    guard downstream must hold, which the rules and the drain check."""
    fact = decode(
        MessageType(chosen.message_type),
        chosen.schema_version,
        chosen.payload.encode(),
    )
    assert not isinstance(fact, UndecodableFact), fact
    candidate = Candidate(
        message_id=chosen.message_id,
        consumer=ConsumerName(chosen.consumer),
        aggregate_type=AggregateType(chosen.aggregate_type),
        aggregate_id=chosen.aggregate_id,
    )
    conn = await connect(TEST_URL, open_connection=open_connection)
    try:
        async with transaction(conn):
            await consumers.run_local(
                conn, local_consumer(candidate), fact, ENV, now, rng
            )
    finally:
        await crash(conn)
