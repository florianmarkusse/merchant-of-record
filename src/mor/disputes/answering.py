"""Sending the PSP our answer to a dispute (docs/design-disputes.md §4): the effect
consumer.

    psp_dispute_answer ← dispute_answer_decided: evidence, or that we accept

It moves no money of its own, yet can happen only once. After a `sent` answer without a
reply the account's `evidence_guard` decides: `vendor_constraint` sends again with the
same key; `none` never does, and a person looks at the PSP.

What the PSP replies says only what became of our answer. Where the dispute stands
follows from its events alone, which are asked for at once.
"""

import random
from dataclasses import dataclass
from datetime import datetime

import httpx2
from messaging_kit.outcome import Applied, Done, NoCall, RetryLater, Stale

from mor.audit import Actor, ActorKind
from mor.config import Environment
from mor.db.connect import Connection
from mor.disputes.answers import DisputeAnswer, answers_of
from mor.disputes.records import DisputeAnswerOutcome
from mor.disputes.store import LockedDispute, lock_dispute, read_dispute
from mor.ids import ActorId, DisputeAnswerId, DisputeId, PspDisputeId
from mor.messaging.facts import DisputeAnswerDecidedV1, DisputeEventsWantedV1
from mor.messaging.guard import DuplicateGuard, VendorRequestState
from mor.messaging.store import append_fact
from mor.psp import registry
from mor.psp.accounts import read_psp_account
from mor.psp.port import (
    DisputeRefused,
    DisputeResult,
    DisputeStatus,
    EvidenceRequest,
    ProviderDispute,
    PspAccount,
)
from mor.vendor_failures import OutcomeUnknown, Unavailable, UndecodableBody


ANSWERER = Actor(ActorKind.SYSTEM, ActorId("psp_dispute_answer"))
LOST = "the PSP's reply was lost: look there whether it arrived"


@dataclass(frozen=True)
class AnswerCall:
    account: PspAccount
    provider_dispute_id: PspDisputeId
    answer: DisputeAnswer


async def _lock(conn: Connection, dispute_id: DisputeId) -> LockedDispute:
    """Only the dispute's own lock: an answer changes nothing of the dispute."""
    named = await read_dispute(conn, dispute_id)
    dispute = await lock_dispute(conn, named.psp_account_id, named.provider_dispute_id)
    assert dispute is not None, dispute_id
    return dispute


async def _answer(conn: Connection, decided: DisputeAnswerDecidedV1) -> DisputeAnswer:
    for answer in await answers_of(conn, decided.dispute_id):
        if answer.id == decided.dispute_answer_id:
            return answer
    raise AssertionError(f"no dispute answer {decided.dispute_answer_id}")


async def _mark_sent(conn: Connection, answer_id: DisputeAnswerId) -> None:
    """The committed "we are about to answer" mark, before any call."""
    await conn.execute(
        "UPDATE dispute_answer SET state = %(sent)s, sends = sends + 1"
        " WHERE id = %(id)s",
        {"sent": VendorRequestState.SENT, "id": answer_id},
    )


async def _unsend(conn: Connection, answer_id: DisputeAnswerId) -> None:
    """The call did nothing: the retry sends it with the same key."""
    await conn.execute(
        "UPDATE dispute_answer SET state = %(not_sent)s WHERE id = %(id)s",
        {"not_sent": VendorRequestState.NOT_SENT, "id": answer_id},
    )


async def _end(
    conn: Connection,
    dispute: LockedDispute,
    answer: DisputeAnswer,
    state: VendorRequestState,
    outcome: DisputeAnswerOutcome,
    of_inquiry: bool | None,
    detail: str | None,
    now: datetime,
    rng: random.Random,
) -> None:
    """What became of it, and the dispute's news asked for: a refusal means that it
    moved without our hearing, and an account that is polled tells a day later."""
    await conn.execute(
        """
        UPDATE dispute_answer
        SET state = %(state)s, outcome = %(outcome)s, of_inquiry = %(of_inquiry)s,
            detail = %(detail)s, completed_at = %(now)s
        WHERE id = %(id)s
        """,
        {
            "state": state,
            "outcome": outcome,
            "of_inquiry": of_inquiry,
            "detail": detail,
            "now": now,
            "id": answer.id,
        },
    )
    wanted = DisputeEventsWantedV1(
        psp_account_id=dispute.psp_account_id,
        provider_dispute_id=dispute.provider_dispute_id,
    )
    await append_fact(conn, wanted, ANSWERER, now, rng)


async def prepare_answer(
    conn: Connection,
    decided: DisputeAnswerDecidedV1,
    now: datetime,
    rng: random.Random,
) -> NoCall | AnswerCall:
    dispute = await _lock(conn, decided.dispute_id)
    answer = await _answer(conn, decided)
    if answer.outcome != DisputeAnswerOutcome.ON_ITS_WAY:
        return NoCall(Stale())
    account = await read_psp_account(conn, dispute.psp_account_id)
    assert account is not None, dispute.id
    match answer.state:
        case VendorRequestState.NOT_SENT:
            pass
        case VendorRequestState.SENT:
            match account.evidence_guard:
                case DuplicateGuard.VENDOR_CONSTRAINT:
                    pass
                case DuplicateGuard.NONE:
                    # We stopped between the call and its reply.
                    await _end(
                        conn,
                        dispute,
                        answer,
                        VendorRequestState.SENT,
                        DisputeAnswerOutcome.NEEDS_PERSON,
                        None,
                        LOST,
                        now,
                        rng,
                    )
                    return NoCall(Applied())
                case DuplicateGuard.COMPENSABLE:
                    raise AssertionError("no answer to a dispute can be undone")
        case VendorRequestState.SUCCEEDED | VendorRequestState.REFUSED:
            # A reply gives the answer its outcome in the same transaction.
            raise AssertionError(f"answer {answer.id} on its way, {answer.state}")
    await _mark_sent(conn, answer.id)
    return AnswerCall(account, dispute.provider_dispute_id, answer)


async def send_answer(
    http: httpx2.AsyncClient, environment: Environment, call: AnswerCall
) -> DisputeResult:
    answer = call.answer
    if answer.evidence is None:
        return await registry.accept_dispute(
            http,
            environment,
            call.account,
            call.provider_dispute_id,
            answer.idempotency_key,
        )
    return await registry.submit_evidence(
        http,
        environment,
        call.account,
        EvidenceRequest(
            provider_dispute_id=call.provider_dispute_id,
            evidence=answer.evidence,
            idempotency_key=answer.idempotency_key,
        ),
    )


def taken_of_inquiry(shown: ProviderDispute) -> bool:
    """Which of the two the PSP took our evidence for. A key sent again shows the
    dispute as it is by then: an inquiry that became one asks for evidence anew, so a
    dispute that has none took ours as an inquiry, however it ended since."""
    match shown.status:
        case DisputeStatus.INQUIRY | DisputeStatus.CLOSED:
            return True
        case (
            DisputeStatus.NEEDS_RESPONSE
            | DisputeStatus.UNDER_REVIEW
            | DisputeStatus.WON
            | DisputeStatus.LOST
            | DisputeStatus.ACCEPTED
        ):
            return not shown.evidence_submitted


async def complete_answer(
    conn: Connection,
    decided: DisputeAnswerDecidedV1,
    call: AnswerCall,
    result: DisputeResult,
    now: datetime,
    rng: random.Random,
) -> Done | RetryLater:
    dispute = await _lock(conn, decided.dispute_id)
    answer = call.answer
    of_inquiry: bool | None = None
    detail: str | None = None
    match result:
        case ProviderDispute():
            state = VendorRequestState.SUCCEEDED
            outcome = DisputeAnswerOutcome.TAKEN
            # An inquiry has nothing to accept.
            of_inquiry = answer.evidence is not None and taken_of_inquiry(result)
        case DisputeRefused(reason=reason):
            state = VendorRequestState.REFUSED
            outcome = DisputeAnswerOutcome.REFUSED
            detail = reason.value
        case Unavailable(detail=why):
            await _unsend(conn, answer.id)
            return RetryLater(f"dispute answer unavailable: {why}")
        case OutcomeUnknown(detail=why):
            match call.account.evidence_guard:
                case DuplicateGuard.VENDOR_CONSTRAINT:
                    return RetryLater(f"dispute answer outcome unknown: {why}")
                case DuplicateGuard.NONE | DuplicateGuard.COMPENSABLE:
                    state = VendorRequestState.SENT
                    outcome = DisputeAnswerOutcome.NEEDS_PERSON
                    detail = f"{LOST} ({why})"
        case UndecodableBody(detail=why):
            state = VendorRequestState.SENT
            outcome = DisputeAnswerOutcome.NEEDS_PERSON
            detail = f"{LOST} ({why})"
    await _end(conn, dispute, answer, state, outcome, of_inquiry, detail, now, rng)
    return Done(Applied())
