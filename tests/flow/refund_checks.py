"""What the serial refund fuzzer and the concurrent refund runs check
(docs/design-refunds.md §11), beside the rules of payment_checks.py: what holds in
any snapshot, what holds once drained, and how far a run went.

`late`: the refunds one of whose calls reached the PSP after we had given up on its
answer, and which no key held to the refund of its try. Only they may be paid twice."""

from collections.abc import Container
from dataclasses import dataclass

from postgresql_kit.rows import fetch_all, one_row

from mor.db.connect import Connection
from mor.ids import (
    CreditNoteId,
    OrderId,
    PaymentAttemptId,
    PspRefundId,
    RefundId,
    SettlementLineId,
)
from mor.refunds.records import RefundReason, RefundState, refund_state


# --- in any snapshot --------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class _GivenBack:
    attempt_id: PaymentAttemptId
    captured: int
    refunded: int
    without_order: int


@dataclass(frozen=True, kw_only=True)
class _UnitsBack:
    order_id: OrderId
    line_no: int
    sold: int
    refunded: int


async def check_refunds_stay_within_the_capture(conn: Connection) -> None:
    """No unit back twice, and an order whose units all went back gave back exactly
    what was captured, one with units left less. A second capture goes back once."""
    given_back = await fetch_all(
        conn,
        """
        SELECT a.id AS attempt_id, a.amount_minor AS captured,
               sum(r.amount_minor)::bigint AS refunded,
               count(*) FILTER (WHERE r.order_id IS NULL) AS without_order
        FROM payment_attempt a JOIN refund r ON r.attempt_id = a.id
        GROUP BY a.id ORDER BY a.id
        """,
        {},
        _GivenBack,
    )
    for given in given_back:
        assert given.refunded <= given.captured, given
        if given.without_order > 0:
            assert given.without_order == 1, given
            assert given.refunded == given.captured, given
    units = await fetch_all(
        conn,
        """
        SELECT o.id AS order_id, s.line_no, s.quantity AS sold,
               (SELECT coalesce(sum(l.quantity), 0)::bigint
                FROM refund r JOIN refund_line l ON l.refund_id = r.id
                WHERE r.order_id = o.id AND l.line_no = s.line_no) AS refunded
        FROM order_ o JOIN checkout_session_line s ON s.session_id = o.session_id
        ORDER BY o.id, s.session_id, s.line_no
        """,
        {},
        _UnitsBack,
    )
    left: dict[OrderId, int] = {}
    for line in units:
        assert line.refunded <= line.sold, line
        left[line.order_id] = left.get(line.order_id, 0) + line.sold - line.refunded
    orders = await fetch_all(
        conn,
        """
        SELECT o.id AS order_id, a.amount_minor AS captured,
               sum(r.amount_minor)::bigint AS refunded
        FROM order_ o JOIN payment_attempt a ON a.id = o.attempt_id
        JOIN refund r ON r.order_id = o.id
        GROUP BY o.id, a.id ORDER BY o.id, a.id
        """,
        {},
        _OrderBack,
    )
    for order in orders:
        everything = order.refunded == order.captured
        assert everything == (left[order.order_id] == 0), (order, left)


@dataclass(frozen=True, kw_only=True)
class _OrderBack:
    order_id: OrderId
    captured: int
    refunded: int


@dataclass(frozen=True, kw_only=True)
class _TryRow:
    """One try beside what the ledger and the PSP hold of it."""

    refund_id: RefundId
    reason: RefundReason
    state: RefundState
    amount_minor: int
    lines_minor: int
    asked_booked: int
    number: int
    outcome: RefundState
    sends: int
    paid_booked: int
    provider_refund_id: PspRefundId | None
    their_reference: str | None
    their_amount: int | None
    their_status: str | None
    they_paid: bool


async def _tries(conn: Connection) -> list[_TryRow]:
    return await fetch_all(
        conn,
        """
        SELECT r.id AS refund_id, r.reason, r.state, r.amount_minor,
          (SELECT coalesce(sum(l.goods_minor + l.fees_minor + l.conversion_fee_minor
              + l.shipping_minor + l.duty_paid_fee_minor + l.border_minor
              + l.tax_minor), 0)::bigint
            FROM refund_line l WHERE l.refund_id = r.id) AS lines_minor,
          (SELECT coalesce(sum(l.amount_minor), 0)::bigint
            FROM journal_entry e JOIN journal_line l ON l.entry_id = e.id
            WHERE e.idempotency_key = 'refund:' || r.id::text
              AND l.account_kind = 'refund_payable') AS asked_booked,
          t.number, t.outcome, t.sends,
          (SELECT coalesce(sum(l.amount_minor), 0)::bigint
            FROM journal_entry e JOIN journal_line l ON l.entry_id = e.id
            WHERE e.idempotency_key IN (
                'refund-paid:' || r.id::text || ':' || t.number::text,
                'refund-returned:' || r.id::text || ':' || t.number::text)
              AND l.account_kind = 'refund_payable') AS paid_booked,
          t.provider_refund_id, f.reference AS their_reference,
          f.amount_minor AS their_amount, f.status::text AS their_status,
          EXISTS (SELECT 1 FROM fake_vendor.psp_fake_event v
                  WHERE v.refund_id = f.id AND v.kind = 'refund_succeeded')
            AS they_paid
        FROM refund r JOIN refund_request t ON t.refund_id = r.id
        LEFT JOIN fake_vendor.psp_fake_refund f ON f.id = t.provider_refund_id
        ORDER BY r.id, t.number, f.id
        """,
        {},
        _TryRow,
    )


def _check_try(tried: _TryRow) -> None:
    """Its money is booked as its outcome says, and we never say more of it than the
    PSP did."""
    assert tried.asked_booked == -tried.amount_minor, tried
    if tried.reason != RefundReason.SECOND_CAPTURE:
        assert tried.lines_minor == tried.amount_minor, tried
    owed_less = tried.amount_minor if tried.outcome == RefundState.SUCCEEDED else 0
    assert tried.paid_booked == owed_less, tried
    if tried.provider_refund_id is None:
        assert tried.outcome not in (RefundState.PENDING, RefundState.SUCCEEDED), tried
        return
    assert tried.their_reference == str(tried.refund_id), tried
    assert tried.their_amount == tried.amount_minor, tried
    match tried.outcome:
        case RefundState.SUCCEEDED:
            assert tried.they_paid, tried
        case RefundState.FAILED:
            assert tried.their_status == "failed", tried
        case RefundState.REQUESTED | RefundState.PENDING | RefundState.NEEDS_PERSON:
            pass


async def check_each_try_is_what_the_psp_said(conn: Connection) -> None:
    """Every try's money, and each refund's state by all its tries: two steps that
    each saw only their own try would leave it wrong."""
    outcomes: dict[RefundId, list[RefundState]] = {}
    states: dict[RefundId, RefundState] = {}
    for tried in await _tries(conn):
        _check_try(tried)
        of_refund = outcomes.setdefault(tried.refund_id, [])
        of_refund.append(tried.outcome)
        assert tried.number == len(of_refund), tried
        states[tried.refund_id] = tried.state
    for refund_id, state in states.items():
        assert state == refund_state(outcomes[refund_id]), (refund_id, outcomes)


@dataclass(frozen=True, kw_only=True)
class _Owed:
    booked: int
    owed: int


async def check_what_buyers_are_owed(conn: Connection) -> None:
    """`refund_payable` is every refund less the tries that paid: an entry under a
    key no check above asks for would show here."""
    sums = await one_row(
        conn,
        """
        SELECT
          (SELECT coalesce(-sum(amount_minor), 0)::bigint FROM journal_line
            WHERE account_kind = 'refund_payable') AS booked,
          (SELECT coalesce(sum(amount_minor), 0)::bigint FROM refund)
          - (SELECT coalesce(sum(r.amount_minor), 0)::bigint FROM refund_request t
              JOIN refund r ON r.id = t.refund_id WHERE t.outcome = 'succeeded')
            AS owed
        """,
        {},
        _Owed,
    )
    assert sums.booked == sums.owed, sums


@dataclass(frozen=True, kw_only=True)
class _AtThePsp:
    reference: str
    made: int
    standing: int
    sent: int


async def check_the_psp_was_asked_once_per_try(
    conn: Connection, late: Container[str]
) -> None:
    """At most one refund at the PSP for each try sent, and one that stands for each
    refund: a next try goes out only once the last gave nothing."""
    asked = await fetch_all(
        conn,
        """
        SELECT f.reference, count(*) AS made,
               count(*) FILTER (WHERE f.status <> 'failed') AS standing,
               (SELECT count(*) FROM refund_request t
                WHERE t.refund_id::text = f.reference AND t.sends > 0) AS sent
        FROM fake_vendor.psp_fake_refund f
        WHERE f.reference <> f.id  -- one made on its dashboard names itself
        GROUP BY f.reference ORDER BY f.reference
        """,
        {},
        _AtThePsp,
    )
    for refund in asked:
        assert refund.made <= refund.sent, refund
        if refund.reference not in late:
            assert refund.standing <= 1, refund


@dataclass(frozen=True)
class _WrongNote:
    id: CreditNoteId


@dataclass(frozen=True)
class _WrongLine:
    id: SettlementLineId


async def check_credit_notes(conn: Connection) -> None:
    """Each for its refund's amount, on its order's invoice, its lines adding up; none
    for a second capture. One per refund is a key; the numbers are in
    check_invoice_numbers."""
    wrong = await fetch_all(
        conn,
        """
        SELECT n.id FROM credit_note n
        JOIN refund r ON r.id = n.refund_id
        JOIN invoice i ON i.id = n.invoice_id
        WHERE n.total_minor <> r.amount_minor OR n.currency <> r.currency
           OR r.order_id IS DISTINCT FROM i.order_id
           OR n.total_minor <> (SELECT sum(l.amount_minor) FROM credit_note_line l
                                WHERE l.credit_note_id = n.id)
        ORDER BY n.id
        """,
        {},
        _WrongNote,
    )
    assert wrong == [], f"credit notes that are not their refund's: {wrong}"


async def check_refund_lines(conn: Connection) -> None:
    """A booked line of a refund is of a try that stands as it says."""
    wrong = await fetch_all(
        conn,
        """
        SELECT l.id FROM settlement_line l
        WHERE l.refund_id IS NOT NULL AND l.state = 'booked' AND NOT EXISTS (
          SELECT 1 FROM refund_request t
          WHERE t.refund_id = l.refund_id
            AND t.provider_refund_id = l.provider_refund_id
            AND (t.outcome = 'failed'
                 OR t.outcome = 'succeeded' AND l.type = 'refund'))
        ORDER BY l.id
        """,
        {},
        _WrongLine,
    )
    assert wrong == [], f"refund lines booked for no such try: {wrong}"


async def check_refunds(conn: Connection, late: Container[str]) -> None:
    """The rules that hold in any snapshot."""
    await check_refunds_stay_within_the_capture(conn)
    await check_each_try_is_what_the_psp_said(conn)
    await check_what_buyers_are_owed(conn)
    await check_the_psp_was_asked_once_per_try(conn, late)
    await check_credit_notes(conn)
    await check_refund_lines(conn)


# --- once drained -----------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class _TheirRefund:
    id: PspRefundId
    reference: str
    status: str
    outcome: RefundState | None  # of the try that is it
    unmatched: bool


async def _check_the_psp_s_refunds_are_known(
    conn: Connection, late: Container[str]
) -> dict[str, int]:
    """Every refund at the PSP is a try of ours that stands as it does there. One we
    cannot tell a try for is a person's: made on its dashboard, or one too many after
    a late call. How many of each of ours stand there."""
    theirs = await fetch_all(
        conn,
        """
        SELECT f.id, f.reference, f.status::text AS status, t.outcome,
               EXISTS (SELECT 1 FROM settlement_line l
                 JOIN settlement_exception x ON x.line_id = l.id
                 WHERE l.provider_refund_id = f.id AND x.kind = 'unknown_reference')
                 AS unmatched
        FROM fake_vendor.psp_fake_refund f
        LEFT JOIN refund_request t ON t.provider_refund_id = f.id
        ORDER BY f.id, t.id
        """,
        {},
        _TheirRefund,
    )
    standing: dict[str, int] = {}
    for refund in theirs:
        ours = refund.reference != refund.id
        if ours and refund.status == "succeeded":
            standing[refund.reference] = standing.get(refund.reference, 0) + 1
        if refund.outcome is not None:
            assert refund.outcome.value == refund.status, refund
            continue
        assert not ours or refund.reference in late, refund
        # One that never paid has no line.
        assert refund.unmatched or refund.status == "failed", refund
    return standing


@dataclass(frozen=True, kw_only=True)
class _Ended:
    id: RefundId
    state: RefundState
    amount_minor: int
    order_id: OrderId | None
    noted: bool
    room: int  # what the PSP can still give back of the payment


async def check_refunds_drained(conn: Connection, late: Container[str]) -> None:
    """With every payment settled too."""
    await check_refunds_ended(conn, late)
    await _check_clearing_clears(conn)


async def check_refunds_ended(conn: Connection, late: Container[str]) -> None:
    """Each buyer has their money once, unless the PSP has no more of it to give (some
    went back on its dashboard, by a late call or through the buyer's bank), and each
    refund of an order its credit note."""
    standing = await _check_the_psp_s_refunds_are_known(conn, late)
    refunds = await fetch_all(
        conn,
        """
        SELECT r.id, r.state, r.amount_minor, r.order_id,
          EXISTS (SELECT 1 FROM credit_note n WHERE n.refund_id = r.id) AS noted,
          a.amount_minor - (SELECT coalesce(sum(f.amount_minor), 0)::bigint
            FROM fake_vendor.psp_fake_refund f
            WHERE f.payment_id = a.provider_payment_id AND f.status <> 'failed')
          - (SELECT coalesce(sum(d.amount_minor), 0)::bigint
            FROM fake_vendor.psp_fake_dispute d
            WHERE d.payment_id = a.provider_payment_id
              AND d.status IN ('lost', 'accepted'))
            AS room
        FROM refund r JOIN payment_attempt a ON a.id = r.attempt_id
        ORDER BY r.id, a.id
        """,
        {},
        _Ended,
    )
    for refund in refunds:
        paid = standing.get(str(refund.id), 0)
        if refund.state == RefundState.SUCCEEDED:
            assert paid == 1 or (paid > 1 and str(refund.id) in late), (refund, paid)
        else:
            assert refund.state in (RefundState.FAILED, RefundState.NEEDS_PERSON), (
                refund
            )
            # Paid all the same: the one too many, which its line gives a person.
            assert paid == 0 or str(refund.id) in late, (refund, paid)
            assert paid > 0 or refund.room < refund.amount_minor, refund
        assert refund.noted == (refund.order_id is not None), refund


@dataclass(frozen=True)
class _Clearing:
    booked: int
    unexplained: int


async def _check_clearing_clears(conn: Connection) -> None:
    """After a last cut with no fault, `psp_clearing` holds nothing but what settled
    lines a person has to look at took out of it."""
    clearing = await one_row(
        conn,
        """
        SELECT
          (SELECT coalesce(sum(amount_minor), 0)::bigint FROM journal_line
            WHERE account_kind = 'psp_clearing') AS booked,
          (SELECT coalesce(sum(CASE
              -- Its capture is booked, only its fee is not.
              WHEN x.kind = 'not_captured' THEN f.fee_minor
              ELSE f.fee_minor - f.gross_minor END), 0)::bigint
            FROM settlement_exception x
            JOIN settlement_line l ON l.id = x.line_id
            JOIN fake_vendor.psp_fake_settlement_line f ON f.id = l.vendor_line_id)
            AS unexplained
        """,
        {},
        _Clearing,
    )
    assert clearing.booked == clearing.unexplained, clearing


# --- how far a run went -----------------------------------------------------------


REFUND_REACHED = (
    "an order refunded in parts",
    "an order refunded whole",
    "a refund ours to bear",
    "a second capture refunded",
    "a try refused by the psp",
    "a try's money came back",
    "a later try paid",
    "a try paid after its answer was lost",
    "a refund paid twice",
    "a refund's fee booked",
    "a returned refund's line booked",
    "a refund line left for a person",
)


@dataclass(frozen=True, kw_only=True)
class _Reached:
    in_parts: bool
    whole: bool
    ours: bool
    second_capture: bool
    refused: bool
    came_back: bool
    later_paid: bool
    lost_paid: bool
    twice: bool
    fee_booked: bool
    returned_booked: bool
    line_unknown: bool


async def refunds_reached(conn: Connection) -> set[str]:
    found = await one_row(
        conn,
        """
        SELECT
          EXISTS (SELECT 1 FROM refund r WHERE r.number > 1) AS in_parts,
          EXISTS (SELECT 1 FROM refund r JOIN payment_attempt a ON a.id = r.attempt_id
                  WHERE r.order_id IS NOT NULL AND r.amount_minor = a.amount_minor)
            AS whole,
          EXISTS (SELECT 1 FROM refund WHERE bearer = 'ours') AS ours,
          EXISTS (SELECT 1 FROM refund WHERE reason = 'second_capture'
                  AND state = 'succeeded') AS second_capture,
          EXISTS (SELECT 1 FROM refund_request WHERE state = 'refused') AS refused,
          EXISTS (SELECT 1 FROM journal_entry
                  WHERE idempotency_key LIKE 'refund-returned:%%') AS came_back,
          EXISTS (SELECT 1 FROM refund_request
                  WHERE number > 1 AND outcome = 'succeeded') AS later_paid,
          EXISTS (SELECT 1 FROM refund_request
                  WHERE state = 'sent' AND outcome = 'succeeded') AS lost_paid,
          EXISTS (SELECT 1 FROM refund_request WHERE outcome = 'succeeded'
                  GROUP BY refund_id HAVING count(*) > 1) AS twice,
          EXISTS (SELECT 1 FROM settlement_line WHERE type = 'refund'
                  AND state = 'booked' AND fee_minor > 0) AS fee_booked,
          EXISTS (SELECT 1 FROM settlement_line WHERE type = 'refund_returned'
                  AND state = 'booked') AS returned_booked,
          EXISTS (SELECT 1 FROM settlement_line WHERE type = 'refund'
                  AND state = 'exception') AS line_unknown
        """,
        {},
        _Reached,
    )
    seen = (
        found.in_parts,
        found.whole,
        found.ours,
        found.second_capture,
        found.refused,
        found.came_back,
        found.later_paid,
        found.lost_paid,
        found.twice,
        found.fee_booked,
        found.returned_booked,
        found.line_unknown,
    )
    reached: set[str] = set()
    for name, happened in zip(REFUND_REACHED, seen, strict=True):
        if happened:
            reached.add(name)
    return reached
