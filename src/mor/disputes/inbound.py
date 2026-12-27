"""One PSP event about a dispute, applied (docs/design-disputes.md §2). Its bytes came
in and were decoded with the payments' (`mor.payments.inbound`)."""

import random
from datetime import datetime

from messaging_kit.outcome import Applied, ConsumerOutcome, Stale
from postgresql_kit.rows import has_row

from mor.audit import Actor, ActorKind
from mor.db.connect import Connection
from mor.disputes.entries import funds_entry
from mor.disputes.records import after_event, is_over, state_after
from mor.disputes.store import (
    LockedDispute,
    events_of,
    insert_dispute,
    lock_dispute,
    stand,
)
from mor.ids import ActorId
from mor.ledger.store import record_entry
from mor.messaging.facts import (
    DisputeEndedV1,
    DisputeEventReceivedV1,
    DisputeFundsMovedV1,
    DisputeOpenedV1,
    DisputePollDueV1,
)
from mor.messaging.store import append_fact
from mor.money.amount import Money
from mor.payments.attempts import LockedAttempt
from mor.payments.inbound import record_unmatched
from mor.psp.accounts import read_psp_account
from mor.psp.port import DisputeEventKind, DisputeStatus, StatusMode


APPLIER = Actor(ActorKind.SYSTEM, ActorId("dispute_event_apply"))


def _is_ours(
    attempt: LockedAttempt, held: LockedDispute | None, event: DisputeEventReceivedV1
) -> bool:
    """Whether the event fits the payment its reference names."""
    return (
        event.amount_minor > 0
        and event.currency == attempt.amount.currency.value
        and attempt.provider_payment_id in (None, event.provider_payment_id)
        and (held is None or held.attempt_id == attempt.id)
    )


async def _insert_event(
    conn: Connection,
    dispute: LockedDispute,
    event: DisputeEventReceivedV1,
    now: datetime,
) -> bool:
    """False: the same event, already recorded."""
    return await has_row(
        conn,
        """
        INSERT INTO dispute_event
          (dispute_id, vendor_event_id, kind, amount_minor, reason, vendor_reason,
           respond_by, occurred_at, inbox_id, recorded_at)
        VALUES (%(dispute)s, %(vendor_event_id)s, %(kind)s, %(amount_minor)s,
                %(reason)s, %(vendor_reason)s, %(respond_by)s, %(occurred_at)s,
                %(inbox)s, %(now)s)
        ON CONFLICT (dispute_id, vendor_event_id) DO NOTHING
        RETURNING vendor_event_id
        """,
        {
            "dispute": dispute.id,
            "vendor_event_id": event.vendor_event_id,
            "kind": event.kind,
            "amount_minor": event.amount_minor,
            "reason": event.reason,
            "vendor_reason": event.vendor_reason,
            "respond_by": event.respond_by,
            "occurred_at": event.occurred_at,
            "inbox": event.inbox_id,
            "now": now,
        },
    )


async def _book_funds(
    conn: Connection,
    dispute: LockedDispute,
    event: DisputeEventReceivedV1,
    now: datetime,
    rng: random.Random,
) -> None:
    match event.kind:
        case DisputeEventKind.FUNDS_TAKEN:
            moved = "taken"
        case DisputeEventKind.FUNDS_RETURNED:
            moved = "returned"
        case (
            DisputeEventKind.INQUIRY_OPENED
            | DisputeEventKind.INQUIRY_CLOSED
            | DisputeEventKind.OPENED
            | DisputeEventKind.UNDER_REVIEW
            | DisputeEventKind.WON
            | DisputeEventKind.LOST
            | DisputeEventKind.ACCEPTED
        ):
            return
    await record_entry(
        conn,
        funds_entry(
            dispute.id,
            event.vendor_event_id,
            dispute.psp_account_id,
            Money(event.amount_minor, dispute.currency),
            moved,
            event.occurred_at,
            APPLIER,
            now,
            rng,
        ),
    )
    fact = DisputeFundsMovedV1(
        dispute_id=dispute.id, payment_attempt_id=dispute.attempt_id
    )
    await append_fact(conn, fact, APPLIER, now, rng)


async def apply_event(
    conn: Connection,
    attempt: LockedAttempt,
    event: DisputeEventReceivedV1,
    now: datetime,
    rng: random.Random,
) -> ConsumerOutcome:
    """Consumer `dispute_event_apply`, the attempt locked: the event once, by the PSP's
    id, on its dispute, which the first one makes."""
    held = await lock_dispute(conn, attempt.psp_account_id, event.provider_dispute_id)
    if not _is_ours(attempt, held, event):
        await record_unmatched(
            conn,
            attempt.psp_account_id,
            event.vendor_event_id,
            str(attempt.id),
            event.inbox_id,
            now,
        )
        return Applied()
    stood: DisputeStatus | None = None
    if held is None:
        dispute = await insert_dispute(
            conn, attempt, event, after_event(None, event.kind), now, rng
        )
        opened = DisputeOpenedV1(dispute_id=dispute.id, payment_attempt_id=attempt.id)
        await append_fact(conn, opened, APPLIER, now, rng)
    else:
        dispute = held
        stood = held.state
    if not await _insert_event(conn, dispute, event, now):
        return Stale()
    await _book_funds(conn, dispute, event, now, rng)
    events = await events_of(conn, dispute.id)
    state = state_after([each.kind for each in events])
    await stand(conn, dispute, state, events, event.occurred_at, APPLIER, now, rng)
    if state == stood:
        return Applied()
    if is_over(state):
        ended = DisputeEndedV1(dispute_id=dispute.id, payment_attempt_id=attempt.id)
        await append_fact(conn, ended, APPLIER, now, rng)
    elif stood is None or is_over(stood):
        # A polled account is asked until it ends. News after that comes with the
        # settlement line of the money it moves.
        account = await read_psp_account(conn, attempt.psp_account_id)
        assert account is not None, attempt.id
        if account.status_mode == StatusMode.POLL:
            due = DisputePollDueV1(
                dispute_id=dispute.id,
                psp_account_id=account.id,
                provider_dispute_id=dispute.provider_dispute_id,
            )
            await append_fact(
                conn,
                due,
                APPLIER,
                now,
                rng,
                deliver_at=now + account.settlement_interval,
            )
    return Applied()
