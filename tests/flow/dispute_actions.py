"""What the serial dispute fuzzer and the concurrent dispute runs do alike: what the
buyer's bank does at the fake PSP, the people who answer a dispute, decide who bears it
and refund beside it, and the drain (docs/design-disputes.md §5)."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from postgresql_kit.connection import transaction
from postgresql_kit.rows import fetch_all

from mor.db.connect import Connection
from mor.disputes.answers import AnswerDecided, AnswerNotDecided, decide_answer
from mor.disputes.decisions import (
    DisputeDecided,
    DisputeNotDecided,
    DisputeVerdict,
    decide_dispute,
)
from mor.disputes.records import DisputeBearer
from mor.ids import DisputeId, OrderId, PspDisputeId, PspPaymentId
from mor.messaging.routing import ConsumerName
from mor.psp.port import DisputeEvidence, DisputeStatus
from tests.flow.payment_checks import catch_up, psp_faults_off
from tests.flow.refund_actions import (
    PSP,
    Push,
    Refunding,
    drain_refunds,
    send_events_again,
)
from tests.payments.support import ACTOR


DISPUTE_LOCAL_STEPS = (
    ConsumerName.DISPUTE_EVENT_APPLY,
    ConsumerName.DISPUTE_REFUNDS_RESUME,
    ConsumerName.SETTLEMENT_LINE_BOOK,
)
DISPUTE_CALLS = (
    ConsumerName.PSP_DISPUTE_ANSWER,
    ConsumerName.PSP_DISPUTE_LIST,
    ConsumerName.PSP_DISPUTE_POLL,
)
# Of an answer's call, as scripted at the fake.
ANSWER_FAULTS = (
    "fail_500",
    "fail_500_after_work",
    "timeout_after_work",
    "timeout_after_work",
)
REASONS = (
    "product_not_received",
    "product_unacceptable",
    "fraudulent",
    "unrecognized",
    "general",
)
type Stage = Literal["inquiry", "dispute"]
type Debit = Literal["with_notice", "first", "later"]
type Outcome = Literal["opened", "debited", "won", "lost", "closed"]
STAGES: tuple[Stage, ...] = ("inquiry", "dispute", "dispute", "dispute")
DEBITS: tuple[Debit, ...] = ("with_notice", "with_notice", "first", "later")


# --- the buyer's bank -----------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class Disputable:
    """A payment the PSP captured, and what its bank can still dispute of it."""

    id: PspPaymentId
    amount_minor: int
    room: int


async def disputable(conn: Connection) -> list[Disputable]:
    found = await fetch_all(
        conn,
        """
        SELECT p.id, p.amount_minor,
               p.amount_minor - (SELECT coalesce(sum(d.amount_minor), 0)::bigint
                 FROM fake_vendor.psp_fake_dispute d
                 WHERE d.payment_id = p.id AND d.status NOT IN ('won', 'closed'))
                 AS room
        FROM fake_vendor.psp_fake_payment p WHERE p.status = 'captured'
        ORDER BY p.id
        """,
        {},
        Disputable,
    )
    return [payment for payment in found if payment.room > 0]


@dataclass(frozen=True, kw_only=True)
class TheirDispute:
    id: PspDisputeId
    payment_id: PspPaymentId
    status: DisputeStatus
    holds_funds: bool


async def disputes_there(conn: Connection) -> list[TheirDispute]:
    """Oldest first."""
    return await fetch_all(
        conn,
        "SELECT id, payment_id, status::text::public.dispute_state AS status,"
        " holds_funds FROM fake_vendor.psp_fake_dispute ORDER BY id",
        {},
        TheirDispute,
    )


def next_outcomes(theirs: TheirDispute) -> tuple[Outcome, ...]:
    """What its bank can still do; the first that the drain ends it by."""
    match theirs.status:
        case DisputeStatus.INQUIRY:
            return ("closed", "opened", "opened")
        case DisputeStatus.NEEDS_RESPONSE | DisputeStatus.UNDER_REVIEW:
            if theirs.holds_funds:
                return ("lost", "won", "lost")
            return ("lost", "won", "debited")
        case DisputeStatus.WON:
            return ("lost",)
        case DisputeStatus.LOST:
            return ("won",)
        case DisputeStatus.ACCEPTED | DisputeStatus.CLOSED:
            return ()


async def open_dispute(
    world: Refunding,
    payment_id: PspPaymentId,
    amount_minor: int,
    reason: str,
    stage: Stage,
    debit: Debit,
    push: Push,
) -> bool:
    """False: another dispute took its room meanwhile."""
    opened = await world.control.post(
        f"{PSP}/payments/{payment_id}/dispute",
        json={
            "amount_minor": amount_minor,
            "reason": reason,
            "stage": stage,
            "debit": debit,
            "push": push,
        },
    )
    assert opened.status_code in (201, 409), opened.text
    return opened.status_code == 201


async def bank_moves(
    world: Refunding,
    theirs: PspDisputeId,
    outcome: Outcome,
    debit: Debit,
    push: Push,
) -> bool:
    """False: it moved meanwhile, or another dispute took the place of one won."""
    moved = await world.control.post(
        f"{PSP}/disputes/{theirs}/release",
        json={"outcome": outcome, "debit": debit, "push": push},
    )
    assert moved.status_code in (200, 409), moved.text
    return moved.status_code == 200


# --- the people -----------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class DisputeRow:
    """One of ours, with what a person's page shows of it."""

    id: DisputeId
    provider_dispute_id: PspDisputeId
    order_id: OrderId | None
    state: DisputeStatus
    respond_by: datetime
    losses: int
    borne_minor: int
    answers: int
    on_its_way: bool
    inquiry_answered: bool
    dispute_answered: bool
    decisions: int
    fees_known: bool  # each time it took money, its line was booked
    fee_minor: int


async def our_disputes(conn: Connection) -> list[DisputeRow]:
    return await fetch_all(
        conn,
        """
        SELECT d.id, d.provider_dispute_id, o.id AS order_id, d.state, d.respond_by,
          d.losses, d.borne_minor,
          (SELECT count(*) FROM dispute_answer n WHERE n.dispute_id = d.id) AS answers,
          EXISTS (SELECT 1 FROM dispute_answer n WHERE n.dispute_id = d.id
                  AND n.outcome = 'on_its_way') AS on_its_way,
          EXISTS (SELECT 1 FROM dispute_answer n WHERE n.dispute_id = d.id
                  AND n.of_inquiry) AS inquiry_answered,
          EXISTS (SELECT 1 FROM dispute_answer n WHERE n.dispute_id = d.id
                  AND NOT n.of_inquiry) AS dispute_answered,
          (SELECT count(*) FROM dispute_decision c WHERE c.dispute_id = d.id)
            AS decisions,
          (SELECT count(*) FROM dispute_event v
            WHERE v.dispute_id = d.id AND v.kind = 'funds_taken')
          <= (SELECT count(*) FROM settlement_line l
            WHERE l.provider_dispute_id = d.provider_dispute_id
              AND l.type = 'dispute' AND l.state = 'booked') AS fees_known,
          (SELECT coalesce(sum(l.fee_minor), 0)::bigint FROM settlement_line l
            WHERE l.provider_dispute_id = d.provider_dispute_id
              AND l.state = 'booked') AS fee_minor
        FROM dispute d LEFT JOIN order_ o ON o.attempt_id = d.attempt_id
        ORDER BY d.id, o.id
        """,
        {},
        DisputeRow,
    )


def explanation_of(dispute_id: DisputeId, number: int) -> str:
    """Different for each answer, so that the PSP's copy says which one it took."""
    return f"answer {number} of {dispute_id}"


async def send_answer(
    conn: Connection,
    world: Refunding,
    dispute_id: DisputeId,
    number: int,
    kind: Literal["evidence", "acceptance"],
) -> AnswerDecided | AnswerNotDecided:
    evidence: DisputeEvidence | None = None
    if kind == "evidence":
        evidence = DisputeEvidence(
            explanation=explanation_of(dispute_id, number),
            invoice_number=None,
            carrier_name=None,
            tracking_number=None,
            delivered_at=None,
            delivery_address=None,
        )
    async with transaction(conn):
        return await decide_answer(
            conn, dispute_id, number, evidence, ACTOR, world.clock[0], world.rng
        )


async def send_decision(
    conn: Connection,
    world: Refunding,
    dispute_id: DisputeId,
    number: int,
    verdict: DisputeVerdict,
) -> DisputeDecided | DisputeNotDecided:
    async with transaction(conn):
        return await decide_dispute(
            conn, dispute_id, number, verdict, ACTOR, world.clock[0], world.rng
        )


def to_decide(rows: list[DisputeRow]) -> list[DisputeRow]:
    return [row for row in rows if row.borne_minor > 0]


def to_answer(rows: list[DisputeRow]) -> list[DisputeRow]:
    found: list[DisputeRow] = []
    for row in rows:
        if row.state in (DisputeStatus.INQUIRY, DisputeStatus.NEEDS_RESPONSE):
            found.append(row)
    return found


# --- the drain --------------------------------------------------------------------


async def _heard(worker: Connection, world: Refunding) -> None:
    """All there is to hear, also by an account that is polled: its list is read an
    interval after the last, and each dispute an interval after that."""
    await send_events_again(world, everything=False)
    for _ in range(3):
        world.clock[0] += world.shop.account.settlement_interval
        await catch_up(worker, world.http, world.clock[0], world.rng)


async def drain_disputes(worker: Connection, world: Refunding) -> None:
    """Faults off, and every answer sent. Each dispute is ended by its bank and heard
    of, then all that refunds need (`drain_refunds`), which settles it all too. An end
    that only a settled line tells of may let a refund go, so that runs twice."""
    async with transaction(worker):
        await psp_faults_off(worker)
    world.network.refuse_next = 0
    world.network.crash_next = None
    for _ in range(8):
        world.clock[0] += timedelta(minutes=5)
        await catch_up(worker, world.http, world.clock[0], world.rng)
    for theirs in await disputes_there(worker):
        match theirs.status:
            case (
                DisputeStatus.INQUIRY
                | DisputeStatus.NEEDS_RESPONSE
                | DisputeStatus.UNDER_REVIEW
            ):
                outcome = next_outcomes(theirs)[0]
                assert await bank_moves(
                    world, theirs.id, outcome, "with_notice", "once"
                ), theirs
            case (
                DisputeStatus.WON
                | DisputeStatus.LOST
                | DisputeStatus.ACCEPTED
                | DisputeStatus.CLOSED
            ):
                pass
    await _heard(worker, world)
    await drain_refunds(worker, world)
    await drain_refunds(worker, world)


def bears(bearer: DisputeBearer, decided: DisputeDecided) -> bool:
    """Whether the decision says of it what the person did."""
    match bearer:
        case DisputeBearer.MERCHANT:
            return decided.borne is not None
        case DisputeBearer.OURS:
            return decided.borne is None
