"""What the serial dispute fuzzer and the concurrent dispute runs check
(docs/design-disputes.md §5), beside the rules of payment_checks.py and
refund_checks.py: what holds in any snapshot, what holds between two of them, what
holds once drained, and how far a run went."""

from collections import Counter
from collections.abc import Collection
from dataclasses import dataclass

from postgresql_kit.rows import fetch_all, one_row

from mor.db.connect import Connection
from mor.disputes.records import (
    DisputeAnswerOutcome,
    DisputeBearer,
    is_lost,
    is_open,
    state_after,
)
from mor.ids import (
    DisputeId,
    OrderId,
    PaymentAttemptId,
    PspAccountId,
    PspDisputeId,
    PspEventId,
    PspIdempotencyKey,
    RefundId,
)
from mor.messaging.guard import VendorRequestState
from mor.psp.port import DisputeEventKind, DisputeStatus
from tests.flow.dispute_actions import explanation_of


# --- in any snapshot --------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class _Booked:
    """One dispute beside what the ledger holds of it. `merchants_*`: of the newest
    decision; none before one."""

    id: DisputeId
    psp_account_id: PspAccountId
    state: DisputeStatus
    amount_minor: int
    losses: int
    borne_minor: int
    held: int
    cost_us: int
    merchant: int
    conversion: int
    fee: int
    decisions: int
    decided_loss: int | None
    bearer: DisputeBearer | None
    lost_minor: int | None
    merchants_minor: int | None
    merchants_conversion: int | None
    merchants_fee: int | None


@dataclass(frozen=True, kw_only=True)
class _Heard:
    dispute_id: DisputeId
    vendor_event_id: PspEventId
    kind: DisputeEventKind
    amount_minor: int
    said: bool  # the PSP did say so


async def _events(conn: Connection) -> dict[DisputeId, list[_Heard]]:
    heard = await fetch_all(
        conn,
        """
        SELECT v.dispute_id, v.vendor_event_id, v.kind, v.amount_minor,
               EXISTS (SELECT 1 FROM fake_vendor.psp_fake_event f
                       WHERE f.id = v.vendor_event_id
                         AND f.dispute_id = d.provider_dispute_id
                         AND f.amount_minor = v.amount_minor) AS said
        FROM dispute_event v JOIN dispute d ON d.id = v.dispute_id
        ORDER BY v.dispute_id, v.occurred_at, v.vendor_event_id, d.id
        """,
        {},
        _Heard,
    )
    of_each: dict[DisputeId, list[_Heard]] = {}
    for event in heard:
        assert event.said, event
        of_each.setdefault(event.dispute_id, []).append(event)
    return of_each


def _net_taken(events: list[_Heard]) -> int:
    net = 0
    for event in events:
        if event.kind == DisputeEventKind.FUNDS_TAKEN:
            net += event.amount_minor
        elif event.kind == DisputeEventKind.FUNDS_RETURNED:
            net -= event.amount_minor
    return net


def _check_who_bears_it(dispute: _Booked) -> None:
    """A loss is borne by exactly one side: us, or the merchant by the newest decision
    if that is on this loss."""
    if (
        dispute.borne_minor > 0
        and dispute.bearer == DisputeBearer.MERCHANT
        and dispute.decided_loss == dispute.losses
    ):
        assert dispute.lost_minor == dispute.borne_minor, dispute
        assert dispute.cost_us == 0, dispute
        assert dispute.merchant == dispute.merchants_minor, dispute
        assert dispute.conversion == dispute.merchants_conversion, dispute
        assert dispute.fee == -(dispute.merchants_fee or 0), dispute
        return
    assert dispute.cost_us == dispute.borne_minor, dispute
    assert (dispute.merchant, dispute.conversion, dispute.fee) == (0, 0, 0), dispute


async def check_each_dispute_is_booked(conn: Connection) -> None:
    """Where each stands and where its money is follow from all its events: a step
    that saw only its own would leave it wrong. What none of them explains would show
    in the accounts' own sums."""
    disputes = await fetch_all(
        conn,
        """
        SELECT d.id, d.psp_account_id, d.state, d.amount_minor, d.losses,
          d.borne_minor,
          s.held, s.cost_us, s.merchant, s.conversion, s.fee,
          (SELECT count(*) FROM dispute_decision n WHERE n.dispute_id = d.id)
            AS decisions,
          c.loss AS decided_loss, c.bearer, c.lost_minor,
          c.merchant_amount_minor AS merchants_minor,
          c.conversion_fee_minor AS merchants_conversion, c.fee_minor AS merchants_fee
        FROM dispute d
        CROSS JOIN LATERAL (
          SELECT
            coalesce(sum(l.amount_minor)
              FILTER (WHERE l.account_kind = 'dispute_held'), 0)::bigint AS held,
            coalesce(sum(l.amount_minor)
              FILTER (WHERE l.account_kind = 'dispute_borne'), 0)::bigint AS cost_us,
            coalesce(sum(l.amount_minor)
              FILTER (WHERE l.account_kind = 'merchant_payable'), 0)::bigint
              AS merchant,
            coalesce(sum(l.amount_minor)
              FILTER (WHERE l.account_kind = 'fx_fee_collected'), 0)::bigint
              AS conversion,
            coalesce(sum(l.amount_minor)
              FILTER (WHERE l.account_kind = 'psp_fee_variance'), 0)::bigint AS fee
          FROM journal_entry e JOIN journal_line l ON l.entry_id = e.id
          WHERE e.idempotency_key LIKE 'dispute-%%:' || d.id::text || ':%%'
        ) s
        LEFT JOIN dispute_decision c ON c.dispute_id = d.id
          AND NOT EXISTS (SELECT 1 FROM dispute_decision later
                          WHERE later.dispute_id = c.dispute_id
                            AND later.number > c.number)
        ORDER BY d.id, c.dispute_id, c.number
        """,
        {},
        _Booked,
    )
    events = await _events(conn)
    held = 0
    cost_us = 0
    for dispute in disputes:
        heard = events[dispute.id]
        assert dispute.state == state_after([each.kind for each in heard]), dispute
        assert dispute.amount_minor == heard[-1].amount_minor, dispute
        net = _net_taken(heard)
        lost = max(0, net) if is_lost(dispute.state) else 0
        assert dispute.borne_minor == lost, (dispute, net)
        assert dispute.held == net - lost, (dispute, net)
        assert (dispute.decided_loss or 0) <= dispute.losses, dispute
        _check_who_bears_it(dispute)
        held += dispute.held
        cost_us += dispute.cost_us
    accounts = await one_row(
        conn,
        """
        SELECT coalesce(sum(amount_minor)
                 FILTER (WHERE account_kind = 'dispute_held'), 0)::bigint AS held,
               coalesce(sum(amount_minor)
                 FILTER (WHERE account_kind = 'dispute_borne'), 0)::bigint AS cost_us
        FROM journal_line
        """,
        {},
        _Accounts,
    )
    assert accounts == _Accounts(held, cost_us), (accounts, held, cost_us)


@dataclass(frozen=True)
class _Accounts:
    held: int
    cost_us: int


@dataclass(frozen=True, kw_only=True)
class _LinesBooked:
    id: DisputeId
    taken: int
    taken_booked: int
    returned: int
    returned_booked: int


async def check_dispute_lines(conn: Connection) -> None:
    """A line is booked only for a move we heard of, one for each."""
    lines = await fetch_all(
        conn,
        """
        SELECT d.id,
          (SELECT count(*) FROM dispute_event v
            WHERE v.dispute_id = d.id AND v.kind = 'funds_taken') AS taken,
          (SELECT count(*) FROM settlement_line l
            WHERE l.provider_dispute_id = d.provider_dispute_id
              AND l.type = 'dispute' AND l.state = 'booked') AS taken_booked,
          (SELECT count(*) FROM dispute_event v
            WHERE v.dispute_id = d.id AND v.kind = 'funds_returned') AS returned,
          (SELECT count(*) FROM settlement_line l
            WHERE l.provider_dispute_id = d.provider_dispute_id
              AND l.type = 'dispute_returned' AND l.state = 'booked')
            AS returned_booked
        FROM dispute d ORDER BY d.id
        """,
        {},
        _LinesBooked,
    )
    for booked in lines:
        assert booked.taken_booked <= booked.taken, booked
        assert booked.returned_booked <= booked.returned, booked


@dataclass(frozen=True, kw_only=True)
class _Answered:
    dispute_id: DisputeId
    number: int
    idempotency_key: PspIdempotencyKey
    state: VendorRequestState
    outcome: DisputeAnswerOutcome
    of_inquiry: bool | None
    is_evidence: bool
    their_status: DisputeStatus
    kept_of_inquiry: str | None  # the explanation the PSP has of each
    kept_of_dispute: str | None


async def _answers(conn: Connection) -> list[_Answered]:
    return await fetch_all(
        conn,
        """
        SELECT a.dispute_id, a.number, a.idempotency_key, a.state, a.outcome,
          a.of_inquiry,
          EXISTS (SELECT 1 FROM dispute_evidence e WHERE e.answer_id = a.id)
            AS is_evidence,
          f.status::text::public.dispute_state AS their_status,
          (SELECT k.explanation FROM fake_vendor.psp_fake_dispute_evidence k
            WHERE k.dispute_id = f.id AND k.of_inquiry) AS kept_of_inquiry,
          (SELECT k.explanation FROM fake_vendor.psp_fake_dispute_evidence k
            WHERE k.dispute_id = f.id AND NOT k.of_inquiry) AS kept_of_dispute
        FROM dispute_answer a JOIN dispute d ON d.id = a.dispute_id
        JOIN fake_vendor.psp_fake_dispute f ON f.id = d.provider_dispute_id
        ORDER BY a.dispute_id, a.number, d.id, f.id
        """,
        {},
        _Answered,
    )


async def check_answers(conn: Connection, arrived: Counter[str], keyed: bool) -> None:
    """One is on its way at most. One the PSP took is there, as we wrote it, for the
    inquiry or the dispute as we say. Without keys none reaches the PSP twice.
    `arrived`: how often each key got there."""
    numbers: Counter[DisputeId] = Counter()
    under_way: Counter[DisputeId] = Counter()
    for answer in await _answers(conn):
        numbers[answer.dispute_id] += 1
        assert answer.number == numbers[answer.dispute_id], answer
        times = arrived[answer.idempotency_key]
        assert keyed or times <= 1, (answer, times)
        match answer.outcome:
            case DisputeAnswerOutcome.ON_ITS_WAY:
                under_way[answer.dispute_id] += 1
                assert under_way[answer.dispute_id] == 1, answer
            case DisputeAnswerOutcome.TAKEN:
                assert times >= 1, answer
                if not answer.is_evidence:
                    assert answer.their_status == DisputeStatus.ACCEPTED, answer
                    assert answer.of_inquiry is False, answer
                    continue
                kept = answer.kept_of_dispute
                if answer.of_inquiry:
                    kept = answer.kept_of_inquiry
                assert kept == explanation_of(answer.dispute_id, answer.number), answer
            case DisputeAnswerOutcome.REFUSED:
                assert times >= 1, answer
            case DisputeAnswerOutcome.NEEDS_PERSON:
                assert not keyed, answer


async def check_disputes(conn: Connection, arrived: Counter[str], keyed: bool) -> None:
    """The rules that hold in any snapshot."""
    await check_each_dispute_is_booked(conn)
    await check_dispute_lines(conn)
    await check_answers(conn, arrived, keyed)


# --- between two snapshots --------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class TryMade:
    refund_id: RefundId
    number: int
    attempt_id: PaymentAttemptId
    of_order: bool


@dataclass(frozen=True, kw_only=True)
class _Standing:
    id: DisputeId
    attempt_id: PaymentAttemptId
    state: DisputeStatus
    losses: int
    amount_minor: int


@dataclass(frozen=True)
class Moment:
    """What refunds there are, and what keeps the next ones from starting."""

    tries: frozenset[TryMade]
    disputes: dict[DisputeId, _Standing]


BEGINNING = Moment(frozenset(), {})


async def moment_now(conn: Connection) -> Moment:
    tries = await fetch_all(
        conn,
        """
        SELECT t.refund_id, t.number, r.attempt_id, r.order_id IS NOT NULL AS of_order
        FROM refund_request t JOIN refund r ON r.id = t.refund_id
        ORDER BY t.refund_id, t.number, r.id
        """,
        {},
        TryMade,
    )
    standing = await fetch_all(
        conn,
        "SELECT id, attempt_id, state, losses, amount_minor FROM dispute ORDER BY id",
        {},
        _Standing,
    )
    return Moment(frozenset(tries), {each.id: each for each in standing})


@dataclass(frozen=True)
class _Given:
    attempt_id: PaymentAttemptId
    captured: int
    refunded: int


async def check_no_refund_started_beside_a_dispute(
    conn: Connection,
    before: Moment,
    now: Moment,
    asked_before: Collection[RefundId] = (),
) -> None:
    """None was asked for of a payment with a dispute open all along, nor one that
    does not fit beside what one lost all along took. A second capture is owed back
    whatever a dispute says. `asked_before`: refunds a person was trying again at the
    earlier moment, who may have looked before the dispute opened."""
    given: dict[PaymentAttemptId, _Given] = {}
    for each in await fetch_all(
        conn,
        """
        SELECT a.id AS attempt_id, a.amount_minor AS captured,
               sum(r.amount_minor)::bigint AS refunded
        FROM payment_attempt a JOIN refund r ON r.attempt_id = a.id
        GROUP BY a.id ORDER BY a.id
        """,
        {},
        _Given,
    ):
        given[each.attempt_id] = each
    for made in sorted(
        now.tries - before.tries, key=lambda each: (each.refund_id, each.number)
    ):
        first = made.number == 1
        if first and not made.of_order:
            continue
        if not first and made.refund_id in asked_before:
            continue
        lost = 0
        for dispute_id, stood in before.disputes.items():
            stands = now.disputes[dispute_id]
            if stood.attempt_id != made.attempt_id:
                continue
            assert not (is_open(stood.state) and is_open(stands.state)), (made, stands)
            if (
                is_lost(stood.state)
                and is_lost(stands.state)
                and stood.losses == stands.losses
            ):
                lost += stands.amount_minor
        if first and lost > 0:
            back = given[made.attempt_id]
            assert back.refunded + lost <= back.captured, (made, back, lost)


# --- once drained -----------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class _BothSides:
    id: PspDisputeId
    their_status: DisputeStatus
    holds_funds: bool
    their_amount: int
    their_events: int
    dispute_id: DisputeId | None
    state: DisputeStatus | None
    amount_minor: int | None
    borne_minor: int | None
    events: int


@dataclass(frozen=True)
class _UnansweredId:
    id: DisputeId


@dataclass(frozen=True)
class _UnknownEvidence:
    explanation: str


@dataclass(frozen=True, kw_only=True)
class _Cancelled:
    order_id: OrderId
    asked: bool
    ended: bool
    left: int
    lost: int


async def check_disputes_drained(conn: Connection) -> None:
    """Every dispute at the PSP is ours, stands as it does there, with all its news,
    and every answer ended. What a dispute held up was refunded, unless it took the
    money."""
    both = await fetch_all(
        conn,
        """
        SELECT f.id, f.status::text::public.dispute_state AS their_status,
          f.holds_funds, f.amount_minor AS their_amount,
          (SELECT count(*) FROM fake_vendor.psp_fake_event v
            WHERE v.dispute_id = f.id) AS their_events,
          d.id AS dispute_id, d.state, d.amount_minor, d.borne_minor,
          (SELECT count(*) FROM dispute_event v WHERE v.dispute_id = d.id) AS events
        FROM fake_vendor.psp_fake_dispute f
        LEFT JOIN dispute d ON d.provider_dispute_id = f.id
        ORDER BY f.id, d.id
        """,
        {},
        _BothSides,
    )
    for each in both:
        assert each.dispute_id is not None, f"never heard of: {each}"
        assert each.state == each.their_status, each
        assert each.events == each.their_events, each
        assert each.amount_minor == each.their_amount, each
        assert each.borne_minor == (each.their_amount if each.holds_funds else 0), each
    unanswered = await fetch_all(
        conn,
        "SELECT dispute_id AS id FROM dispute_answer WHERE outcome = 'on_its_way'"
        " ORDER BY dispute_id, number",
        {},
        _UnansweredId,
    )
    assert unanswered == [], f"answers still on their way: {unanswered}"
    unknown = await fetch_all(
        conn,
        """
        SELECT k.explanation FROM fake_vendor.psp_fake_dispute_evidence k
        WHERE NOT EXISTS (
          SELECT 1 FROM dispute_answer a JOIN dispute_evidence e ON e.answer_id = a.id
          WHERE e.explanation = k.explanation
            AND (a.outcome = 'taken' AND a.of_inquiry = k.of_inquiry
                 OR a.outcome = 'needs_person'))
        ORDER BY k.dispute_id, k.of_inquiry
        """,
        {},
        _UnknownEvidence,
    )
    assert unknown == [], f"evidence the PSP has and we do not say so: {unknown}"
    cancelled = await fetch_all(
        conn,
        """
        SELECT s.order_id,
          EXISTS (SELECT 1 FROM shipment_cancellation c WHERE c.shipment_id = s.id)
            AS asked,
          s.booking_state = 'cancelled' AS ended,
          (SELECT sum(l.quantity) FROM checkout_session_line l
            WHERE l.session_id = o.session_id)
          - (SELECT coalesce(sum(b.quantity), 0) FROM refund r
              JOIN refund_line b ON b.refund_id = r.id
              WHERE r.order_id = o.id) AS left,
          (SELECT coalesce(sum(d.amount_minor), 0)::bigint FROM dispute d
            WHERE d.attempt_id = o.attempt_id
              AND d.state IN ('lost', 'accepted')) AS lost
        FROM shipment s JOIN order_ o ON o.id = s.order_id
        ORDER BY s.id, o.id
        """,
        {},
        _Cancelled,
    )
    for order in cancelled:
        assert order.asked == order.ended, order
        if order.ended:
            assert order.left == 0 or order.lost > 0, order


# --- how far a run went -----------------------------------------------------------


DISPUTE_REACHED = (
    "two disputes of one payment",
    "a dispute of a second capture",
    "an inquiry closed",
    "an inquiry became a dispute",
    "a dispute won",
    "a dispute lost",
    "a dispute accepted",
    "a loss won back",
    "lost again after that",
    "borne by the merchant",
    "decided anew on one loss",
    "a decision taken back by a win",
    "a conversion fee in the merchant's part",
    "an inquiry and its dispute both answered",
    "an answer refused by the psp",
    "an answer whose reply was lost",
    "a dispute's line booked",
    "a returned dispute's line booked",
    "a refund the psp refused beside a dispute",
    "a cancelled order refunded after a dispute",
    "a cancelled order's money taken by a dispute",
)


@dataclass(frozen=True, kw_only=True)
class _Reached:
    two: bool
    second_capture: bool
    closed: bool
    became: bool
    won: bool
    lost: bool
    accepted: bool
    won_back: bool
    lost_again: bool
    merchants: bool
    anew: bool
    taken_back: bool
    conversion: bool
    both_answered: bool
    answer_refused: bool
    reply_lost: bool
    line_booked: bool
    returned_booked: bool
    refund_refused: bool
    cancelled_after: bool
    cancelled_taken: bool


async def disputes_reached(conn: Connection) -> set[str]:
    found = await one_row(
        conn,
        """
        SELECT
          EXISTS (SELECT 1 FROM dispute GROUP BY attempt_id HAVING count(*) > 1)
            AS two,
          EXISTS (SELECT 1 FROM dispute d WHERE NOT EXISTS (
            SELECT 1 FROM order_ o WHERE o.attempt_id = d.attempt_id))
            AS second_capture,
          EXISTS (SELECT 1 FROM dispute WHERE state = 'closed') AS closed,
          EXISTS (SELECT 1 FROM dispute_event i JOIN dispute_event o
                    ON o.dispute_id = i.dispute_id
                  WHERE i.kind = 'inquiry_opened' AND o.kind = 'opened') AS became,
          EXISTS (SELECT 1 FROM dispute WHERE state = 'won') AS won,
          EXISTS (SELECT 1 FROM dispute WHERE state = 'lost') AS lost,
          EXISTS (SELECT 1 FROM dispute WHERE state = 'accepted') AS accepted,
          EXISTS (SELECT 1 FROM dispute WHERE state = 'won' AND losses > 0)
            AS won_back,
          EXISTS (SELECT 1 FROM dispute WHERE losses > 1) AS lost_again,
          EXISTS (SELECT 1 FROM dispute_decision WHERE bearer = 'merchant')
            AS merchants,
          EXISTS (SELECT 1 FROM dispute_decision GROUP BY dispute_id, loss
                  HAVING count(*) > 1) AS anew,
          EXISTS (SELECT 1 FROM dispute_decision c
                  JOIN dispute d ON d.id = c.dispute_id
                  WHERE c.bearer = 'merchant'
                    AND (c.loss < d.losses OR d.borne_minor = 0)) AS taken_back,
          EXISTS (SELECT 1 FROM dispute_decision WHERE conversion_fee_minor > 0)
            AS conversion,
          EXISTS (SELECT 1 FROM dispute_answer i JOIN dispute_answer o
                    ON o.dispute_id = i.dispute_id
                  WHERE i.of_inquiry AND NOT o.of_inquiry) AS both_answered,
          EXISTS (SELECT 1 FROM dispute_answer WHERE outcome = 'refused')
            AS answer_refused,
          EXISTS (SELECT 1 FROM dispute_answer
                  WHERE outcome = 'needs_person' OR outcome = 'taken' AND sends > 1)
            AS reply_lost,
          EXISTS (SELECT 1 FROM settlement_line WHERE type = 'dispute'
                  AND state = 'booked') AS line_booked,
          EXISTS (SELECT 1 FROM settlement_line WHERE type = 'dispute_returned'
                  AND state = 'booked') AS returned_booked,
          EXISTS (SELECT 1 FROM refund_request t JOIN refund r ON r.id = t.refund_id
                  JOIN dispute d ON d.attempt_id = r.attempt_id
                  WHERE t.state = 'refused') AS refund_refused,
          EXISTS (SELECT 1 FROM refund r JOIN dispute d ON d.attempt_id = r.attempt_id
                  WHERE r.reason = 'cancelled' AND r.requested_at > d.recorded_at)
            AS cancelled_after,
          EXISTS (SELECT 1 FROM shipment s JOIN order_ o ON o.id = s.order_id
                  JOIN dispute d ON d.attempt_id = o.attempt_id
                  WHERE s.booking_state = 'cancelled'
                    AND d.state IN ('lost', 'accepted')
                    AND NOT EXISTS (SELECT 1 FROM refund r
                                    WHERE r.order_id = o.id
                                      AND r.reason = 'cancelled')) AS cancelled_taken
        """,
        {},
        _Reached,
    )
    seen = (
        found.two,
        found.second_capture,
        found.closed,
        found.became,
        found.won,
        found.lost,
        found.accepted,
        found.won_back,
        found.lost_again,
        found.merchants,
        found.anew,
        found.taken_back,
        found.conversion,
        found.both_answered,
        found.answer_refused,
        found.reply_lost,
        found.line_booked,
        found.returned_booked,
        found.refund_refused,
        found.cancelled_after,
        found.cancelled_taken,
    )
    reached: set[str] = set()
    for name, happened in zip(DISPUTE_REACHED, seen, strict=True):
        if happened:
            reached.add(name)
    return reached
