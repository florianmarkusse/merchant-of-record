"""Our answers to a dispute (docs/design-disputes.md §4): what a person of ours decides
to send, and what the merchant tells us for it.

A dispute takes one answer, for good: evidence, or that we accept it. An inquiry takes
evidence once of its own, and nothing to accept, as it took no money. `answer_blocker`
says why one cannot be sent now; the page, the merchant API and the decision all ask it.

Persistence functions take the connection first and never commit.
"""

import random
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from postgresql_kit.rows import fetch_all, one_value

from mor.audit import Actor
from mor.db.connect import Connection
from mor.disputes.records import DisputeAnswerOutcome
from mor.disputes.store import LockedDispute, lock_dispute, read_dispute
from mor.ids import (
    ActorId,
    DisputeAnswerId,
    DisputeId,
    PspIdempotencyKey,
    TrackingNumber,
    new_uuid7,
)
from mor.messaging.facts import DisputeAnswerDecidedV1
from mor.messaging.guard import VendorRequestState
from mor.messaging.store import append_fact
from mor.payments.attempts import lock_attempt
from mor.psp.port import DisputeEvidence, DisputeStatus


type AnswerKind = Literal["evidence", "acceptance"]
type AnswerBlocker = Literal[
    "on_its_way", "over", "answered", "nothing_to_accept", "past_deadline"
]


@dataclass(frozen=True, kw_only=True)
class DisputeAnswer:
    id: DisputeAnswerId
    number: int
    idempotency_key: PspIdempotencyKey
    state: VendorRequestState
    outcome: DisputeAnswerOutcome
    of_inquiry: bool | None  # of one the PSP took
    detail: str | None
    evidence: DisputeEvidence | None  # none: we accept the dispute
    actor_id: ActorId
    created_at: datetime
    completed_at: datetime | None


@dataclass(frozen=True, kw_only=True)
class _AnswerRow:
    id: DisputeAnswerId
    number: int
    idempotency_key: PspIdempotencyKey
    state: VendorRequestState
    outcome: DisputeAnswerOutcome
    of_inquiry: bool | None
    detail: str | None
    actor_id: ActorId
    created_at: datetime
    completed_at: datetime | None
    explanation: str | None
    invoice_number: str | None
    carrier_name: str | None
    tracking_number: TrackingNumber | None
    delivered_at: datetime | None
    delivery_address: str | None


async def answers_of(conn: Connection, dispute_id: DisputeId) -> list[DisputeAnswer]:
    """Oldest first."""
    rows = await fetch_all(
        conn,
        """
        SELECT a.id, a.number, a.idempotency_key, a.state, a.outcome, a.of_inquiry,
               a.detail, a.actor_id, a.created_at, a.completed_at, e.explanation,
               e.invoice_number, e.carrier_name, e.tracking_number, e.delivered_at,
               e.delivery_address
        FROM dispute_answer a LEFT JOIN dispute_evidence e ON e.answer_id = a.id
        WHERE a.dispute_id = %(dispute)s ORDER BY a.number, a.id, e.answer_id
        """,
        {"dispute": dispute_id},
        _AnswerRow,
    )
    found: list[DisputeAnswer] = []
    for row in rows:
        evidence: DisputeEvidence | None = None
        if row.explanation is not None:
            evidence = DisputeEvidence(
                explanation=row.explanation,
                invoice_number=row.invoice_number,
                carrier_name=row.carrier_name,
                tracking_number=row.tracking_number,
                delivered_at=row.delivered_at,
                delivery_address=row.delivery_address,
            )
        found.append(
            DisputeAnswer(
                id=row.id,
                number=row.number,
                idempotency_key=row.idempotency_key,
                state=row.state,
                outcome=row.outcome,
                of_inquiry=row.of_inquiry,
                detail=row.detail,
                evidence=evidence,
                actor_id=row.actor_id,
                created_at=row.created_at,
                completed_at=row.completed_at,
            )
        )
    return found


# --- whether one can be sent --------------------------------------------------------


def answer_blocker(
    kind: AnswerKind,
    state: DisputeStatus,
    respond_by: datetime,
    answers: Sequence[DisputeAnswer],
    now: datetime,
) -> AnswerBlocker | None:
    """Why the PSP would not take it, by all we know. Pure."""
    for answer in answers:
        if answer.outcome == DisputeAnswerOutcome.ON_ITS_WAY:
            return "on_its_way"
    match state:
        case (
            DisputeStatus.WON
            | DisputeStatus.LOST
            | DisputeStatus.ACCEPTED
            | DisputeStatus.CLOSED
        ):
            return "over"
        case DisputeStatus.UNDER_REVIEW:
            return "answered"
        case DisputeStatus.INQUIRY:
            if kind == "acceptance":
                return "nothing_to_accept"
        case DisputeStatus.NEEDS_RESPONSE:
            pass
    inquiry = state == DisputeStatus.INQUIRY
    for answer in answers:
        # Its news may still be on its way.
        if answer.of_inquiry == inquiry:
            return "answered"
    if now >= respond_by:
        return "past_deadline"
    return None


# --- deciding one -------------------------------------------------------------------


@dataclass(frozen=True)
class AnswerDecided:
    number: int


@dataclass(frozen=True)
class AnswerNotDecided:
    reason: AnswerBlocker | Literal["answered_meanwhile", "explanation_missing"]


async def _locked(conn: Connection, dispute_id: DisputeId) -> LockedDispute:
    """The attempt's lock first, as everywhere a dispute is decided on."""
    named = await read_dispute(conn, dispute_id)
    await lock_attempt(conn, named.attempt_id)
    dispute = await lock_dispute(conn, named.psp_account_id, named.provider_dispute_id)
    assert dispute is not None, dispute_id  # read above, and never deleted
    return dispute


async def decide_answer(
    conn: Connection,
    dispute_id: DisputeId,
    number: int,
    evidence: DisputeEvidence | None,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> AnswerDecided | AnswerNotDecided:
    """`number`: the answer the person was shown as the next, so a form sent twice is
    one answer. `evidence`: None accepts the dispute. Nothing is written before a
    refusal."""
    dispute = await _locked(conn, dispute_id)
    answers = await answers_of(conn, dispute.id)
    if number != len(answers) + 1:
        return AnswerNotDecided("answered_meanwhile")
    kind: AnswerKind = "acceptance" if evidence is None else "evidence"
    blocker = answer_blocker(kind, dispute.state, dispute.respond_by, answers, now)
    if blocker is not None:
        return AnswerNotDecided(blocker)
    if evidence is not None and not evidence.explanation.strip():
        return AnswerNotDecided("explanation_missing")
    answer_id = DisputeAnswerId(new_uuid7(now, rng))
    await conn.execute(
        """
        INSERT INTO dispute_answer
          (id, dispute_id, number, idempotency_key, state, sends, outcome, actor_kind,
           actor_id, created_at)
        VALUES (%(id)s, %(dispute)s, %(number)s, %(key)s, %(not_sent)s, 0,
                %(on_its_way)s, %(actor_kind)s, %(actor_id)s, %(now)s)
        """,
        {
            "id": answer_id,
            "dispute": dispute.id,
            "number": number,
            "key": PspIdempotencyKey(f"dispute:{dispute.id}:{number}"),
            "not_sent": VendorRequestState.NOT_SENT,
            "on_its_way": DisputeAnswerOutcome.ON_ITS_WAY,
            "actor_kind": actor.kind,
            "actor_id": actor.id,
            "now": now,
        },
    )
    if evidence is not None:
        await conn.execute(
            """
            INSERT INTO dispute_evidence
              (answer_id, explanation, invoice_number, carrier_name, tracking_number,
               delivered_at, delivery_address)
            VALUES (%(answer)s, %(explanation)s, %(invoice_number)s, %(carrier_name)s,
                    %(tracking_number)s, %(delivered_at)s, %(delivery_address)s)
            """,
            {
                "answer": answer_id,
                "explanation": evidence.explanation,
                "invoice_number": evidence.invoice_number,
                "carrier_name": evidence.carrier_name,
                "tracking_number": evidence.tracking_number,
                "delivered_at": evidence.delivered_at,
                "delivery_address": evidence.delivery_address,
            },
        )
    decided = DisputeAnswerDecidedV1(dispute_id=dispute.id, dispute_answer_id=answer_id)
    await append_fact(conn, decided, actor, now, rng)
    return AnswerDecided(number)


# --- what the merchant tells us -----------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class DisputeStatement:
    number: int
    text: str
    actor_id: ActorId
    sent_at: datetime


async def statements_of(
    conn: Connection, dispute_id: DisputeId
) -> list[DisputeStatement]:
    """Oldest first."""
    return await fetch_all(
        conn,
        """
        SELECT number, text, actor_id, sent_at FROM dispute_statement
        WHERE dispute_id = %(dispute)s ORDER BY number
        """,
        {"dispute": dispute_id},
        DisputeStatement,
    )


@dataclass(frozen=True)
class StatementAdded:
    number: int


async def add_statement(
    conn: Connection, dispute_id: DisputeId, text: str, actor: Actor, now: datetime
) -> StatementAdded | AnswerBlocker:
    """Taken for as long as our evidence can still be sent with it."""
    dispute = await _locked(conn, dispute_id)
    answers = await answers_of(conn, dispute.id)
    blocker = answer_blocker(
        "evidence", dispute.state, dispute.respond_by, answers, now
    )
    if blocker is not None:
        return blocker
    return StatementAdded(
        await one_value(
            conn,
            """
            INSERT INTO dispute_statement
              (dispute_id, number, text, actor_kind, actor_id, sent_at)
            SELECT %(dispute)s, coalesce(max(s.number), 0) + 1, %(text)s,
                   %(actor_kind)s, %(actor_id)s, %(now)s
            FROM dispute_statement s WHERE s.dispute_id = %(dispute)s
            RETURNING number
            """,
            {
                "dispute": dispute.id,
                "text": text,
                "actor_kind": actor.kind,
                "actor_id": actor.id,
                "now": now,
            },
            int,
        )
    )
