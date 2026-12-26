"""One PSP event about a refund, applied (docs/design-refunds.md §3). Its bytes came
in and were decoded with the payments' (`mor.payments.inbound`)."""

import random
from datetime import datetime

from messaging_kit.outcome import Applied, ConsumerOutcome, Stale
from postgresql_kit.rows import has_row

from mor.audit import Actor, ActorKind
from mor.db.connect import Connection
from mor.ids import ActorId
from mor.messaging.facts import RefundEventReceivedV1
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.payments.inbound import record_unmatched
from mor.psp.port import RefundEventKind, RefundStatus
from mor.refunds.store import (
    LockedRefund,
    RefundNews,
    apply_news,
    refund_account,
    tries_of,
    try_named,
    unanswered,
)


APPLIER = Actor(ActorKind.SYSTEM, ActorId("refund_event_apply"))


def _status(kind: RefundEventKind) -> RefundStatus:
    match kind:
        case RefundEventKind.SUCCEEDED:
            return RefundStatus.SUCCEEDED
        case RefundEventKind.FAILED:
            return RefundStatus.FAILED


async def apply_event(
    conn: Connection,
    refund: LockedRefund,
    event: RefundEventReceivedV1,
    now: datetime,
    rng: random.Random,
) -> ConsumerOutcome:
    """Consumer `refund_event_apply`, the refund locked: the event once, by the
    PSP's id, on the try it is about. One whose id we do not know is of the oldest
    try without an answer; with none of those, the PSP made a refund we did not ask
    for, which is a person's."""
    inserted = await has_row(
        conn,
        """
        INSERT INTO refund_event
          (refund_id, vendor_event_id, provider_refund_id, kind, amount_minor,
           currency, failure, occurred_at, inbox_id, recorded_at)
        VALUES (%(refund)s, %(vendor_event_id)s, %(provider_refund_id)s, %(kind)s,
                %(amount_minor)s, %(currency)s, %(failure)s, %(occurred_at)s,
                %(inbox)s, %(now)s)
        ON CONFLICT (refund_id, vendor_event_id) DO NOTHING
        RETURNING vendor_event_id
        """,
        {
            "refund": refund.id,
            "vendor_event_id": event.vendor_event_id,
            "provider_refund_id": event.provider_refund_id,
            "kind": event.kind,
            "amount_minor": event.amount_minor,
            "currency": event.currency,
            "failure": event.failure,
            "occurred_at": event.occurred_at,
            "inbox": event.inbox_id,
            "now": now,
        },
    )
    if not inserted:
        return Stale()
    account = await refund_account(conn, refund)
    tries = await tries_of(conn, refund.id)
    tried = try_named(tries, event.provider_refund_id)
    if tried is None:
        open_tries = unanswered(tries)
        if not open_tries:
            await record_unmatched(
                conn,
                account.id,
                event.vendor_event_id,
                str(refund.id),
                event.inbox_id,
                now,
            )
            return Applied()
        tried = open_tries[0]
    await apply_news(
        conn,
        refund,
        account,
        tried,
        RefundNews(
            provider_refund_id=event.provider_refund_id,
            status=_status(event.kind),
            amount=Money(event.amount_minor, Currency(event.currency)),
            failure=event.failure,
            moved_at=event.occurred_at,
        ),
        APPLIER,
        now,
        rng,
    )
    return Applied()
