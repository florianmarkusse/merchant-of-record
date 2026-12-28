"""What the PSP sends us, one path for every mode (docs/design-payments.md
§4; docs/design-messaging.md §7):

    raw bytes (webhook or fetched page) ─▶ store_inbox (unique per account
        and body hash) + psp_inbox_stored
    psp_inbox_decode (per account): a thin notice becomes
        payment_events_wanted; events become one psp_event_received each;
        a settlement report or page becomes its batch and lines
        (mor.settlement.store, docs/design-payments.md §7); an event or notice
        whose reference names no payment of the account is a
        psp_event_unmatched row for a person, once by the PSP's event id
        A refund's news goes the same way: refund_events_wanted, and one
        refund_event_received each (mor.refunds). So does a dispute's, by the
        payment its reference names: dispute_events_wanted, and one
        dispute_event_received each (mor.disputes)
    payment_event_apply (per attempt): the event once, by the PSP's id,
        through the transition table

The guard against a duplicate event is the PSP's event id; the body hash
only means "these bytes are stored already" (decided 17-Nov-2026). Our
attempt exists before the PSP hears of it, so an event naming none is a
PSP mistake that never matches later: recorded, never raised.
"""

import random
from dataclasses import dataclass
from datetime import datetime

from messaging_kit.outcome import Applied, ConsumerOutcome, Stale
from postgresql_kit.rows import has_row, one_row

from mor.audit import Actor, ActorKind
from mor.db.connect import Connection
from mor.ids import (
    ActorId,
    PspAccountId,
    PspEventId,
    PspInboxId,
    new_uuid7,
)
from mor.messaging.facts import (
    DisputeEventReceivedV1,
    DisputeEventsWantedV1,
    PaymentEventsWantedV1,
    PspEventReceivedV1,
    PspInboxStoredV1,
    RefundEventReceivedV1,
    RefundEventsWantedV1,
)
from mor.messaging.store import append_fact
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.payments.attempts import LockedAttempt, attempt_of_account, move
from mor.payments.transitions import StaleEvent, after_event
from mor.psp import registry
from mor.psp.accounts import read_psp_account
from mor.psp.port import (
    DisputeEvent,
    DisputeNotice,
    InboundMode,
    RefundEvent,
    RefundNotice,
    ThinNotice,
)
from mor.refunds.store import refund_of_account
from mor.settlement.store import record_document
from mor.vendor_failures import UndecodableBody
from mor.vendor_inbox import (
    AlreadyStored,
    Stored,
    UndecodableInbox,
    UndecodableKind,
    body_sha256,
)


RECEIVER = Actor(ActorKind.SYSTEM, ActorId("psp_inbox"))
DECODER = Actor(ActorKind.SYSTEM, ActorId("psp_inbox_decode"))
APPLIER = Actor(ActorKind.SYSTEM, ActorId("payment_event_apply"))


async def store_inbox(
    conn: Connection,
    account_id: PspAccountId,
    mode: InboundMode,
    body: bytes,
    request_ref: str | None,
    now: datetime,
    rng: random.Random,
) -> Stored[PspInboxId] | AlreadyStored:
    """Keep the raw bytes, nothing decoded, with the fact that starts the
    decoding. `request_ref` is what we asked for, when the bytes do not say
    (the payout a page of lines belongs to); None for what the PSP sends
    on its own. Insert, and a conflict means stored already. Never
    commits."""
    inbox_id = PspInboxId(new_uuid7(now, rng))
    inserted = await has_row(
        conn,
        """
        INSERT INTO psp_inbox
          (id, account_id, mode, body_sha256, body, request_ref, received_at)
        VALUES (%(id)s, %(account)s, %(mode)s, %(body_sha256)s, %(body)s,
                %(request_ref)s, %(now)s)
        ON CONFLICT (account_id, body_sha256) DO NOTHING
        RETURNING id
        """,
        {
            "id": inbox_id,
            "account": account_id,
            "mode": mode.value,
            "body_sha256": body_sha256(body),
            "body": body,
            "request_ref": request_ref,
            "now": now,
        },
    )
    if not inserted:
        return AlreadyStored()
    await append_fact(
        conn,
        PspInboxStoredV1(psp_account_id=account_id, inbox_id=inbox_id),
        RECEIVER,
        now,
        rng,
    )
    return Stored(inbox_id)


@dataclass(frozen=True)
class _InboxRow:
    mode: InboundMode
    body: bytes
    request_ref: str | None


async def decode_inbox(
    conn: Connection, stored_fact: PspInboxStoredV1, now: datetime, rng: random.Random
) -> ConsumerOutcome:
    """Consumer `psp_inbox_decode`, per account: the stored bytes into one
    fact per event, each for its own attempt (one step locks one
    aggregate). Locks nothing: an inbox row never changes."""
    account_id = stored_fact.psp_account_id
    inbox_id = stored_fact.inbox_id
    stored = await one_row(
        conn,
        "SELECT mode, body, request_ref FROM psp_inbox WHERE id = %(inbox)s",
        {"inbox": inbox_id},
        _InboxRow,
    )
    mode = stored.mode
    body = stored.body
    account = await read_psp_account(conn, account_id)
    assert account is not None, f"no psp account {account_id}"

    match mode:
        case (
            InboundMode.SETTLEMENT_FILE
            | InboundMode.SETTLEMENT_PAYOUT
            | InboundMode.SETTLEMENT_PAGE
        ):
            # A report, a payout or a page of its lines
            # (docs/design-payments.md §7).
            failed = await record_document(
                conn, account, inbox_id, mode, body, stored.request_ref, now, rng
            )
            if failed is not None:
                raise UndecodableInbox(
                    UndecodableKind.PSP_SETTLEMENT, inbox_id, failed.detail
                )
            return Applied()
        case InboundMode.PUSH_FAT | InboundMode.PUSH_THIN | InboundMode.POLL:
            pass

    if mode == InboundMode.PUSH_THIN:
        notice = registry.decode_thin_webhook(account, body)
        if isinstance(notice, UndecodableBody):
            raise UndecodableInbox(UndecodableKind.PSP_NOTICE, inbox_id, notice.detail)
        wanted: (
            PaymentEventsWantedV1 | RefundEventsWantedV1 | DisputeEventsWantedV1 | None
        ) = None
        match notice:
            case RefundNotice():
                refund_id = await refund_of_account(conn, account_id, notice.reference)
                if refund_id is not None:
                    wanted = RefundEventsWantedV1(
                        refund_id=refund_id,
                        provider_refund_id=notice.provider_refund_id,
                    )
            case DisputeNotice():
                if (
                    await attempt_of_account(conn, account_id, notice.reference)
                    is not None
                ):
                    wanted = DisputeEventsWantedV1(
                        psp_account_id=account_id,
                        provider_dispute_id=notice.provider_dispute_id,
                    )
            case ThinNotice():
                attempt_id = await attempt_of_account(
                    conn, account_id, notice.reference
                )
                if attempt_id is not None:
                    wanted = PaymentEventsWantedV1(payment_attempt_id=attempt_id)
        if wanted is None:
            await record_unmatched(
                conn,
                account_id,
                notice.vendor_event_id,
                notice.reference,
                inbox_id,
                now,
            )
            return Applied()
        await append_fact(conn, wanted, DECODER, now, rng)
        return Applied()

    events = registry.decode_events(account, body)
    if isinstance(events, UndecodableBody):
        raise UndecodableInbox(UndecodableKind.PSP_EVENTS, inbox_id, events.detail)
    for event in events:
        if isinstance(event, DisputeEvent):
            disputed = await attempt_of_account(conn, account_id, event.reference)
            if disputed is None:
                await record_unmatched(
                    conn,
                    account_id,
                    event.vendor_event_id,
                    event.reference,
                    inbox_id,
                    now,
                )
                continue
            await append_fact(
                conn,
                DisputeEventReceivedV1(
                    payment_attempt_id=disputed,
                    vendor_event_id=event.vendor_event_id,
                    provider_dispute_id=event.provider_dispute_id,
                    provider_payment_id=event.provider_payment_id,
                    kind=event.kind,
                    amount_minor=event.amount.amount_minor,
                    currency=event.amount.currency.value,
                    reason=event.reason,
                    vendor_reason=event.vendor_reason,
                    respond_by=event.respond_by,
                    occurred_at=event.occurred_at,
                    inbox_id=inbox_id,
                ),
                DECODER,
                now,
                rng,
            )
            continue
        if isinstance(event, RefundEvent):
            refund_id = await refund_of_account(conn, account_id, event.reference)
            if refund_id is None:
                await record_unmatched(
                    conn,
                    account_id,
                    event.vendor_event_id,
                    event.reference,
                    inbox_id,
                    now,
                )
                continue
            await append_fact(
                conn,
                RefundEventReceivedV1(
                    refund_id=refund_id,
                    vendor_event_id=event.vendor_event_id,
                    provider_refund_id=event.provider_refund_id,
                    kind=event.kind,
                    amount_minor=event.amount.amount_minor,
                    currency=event.amount.currency.value,
                    failure=event.failure,
                    occurred_at=event.occurred_at,
                    inbox_id=inbox_id,
                ),
                DECODER,
                now,
                rng,
            )
            continue
        attempt_id = await attempt_of_account(conn, account_id, event.reference)
        if attempt_id is None:
            await record_unmatched(
                conn, account_id, event.vendor_event_id, event.reference, inbox_id, now
            )
            continue
        await append_fact(
            conn,
            PspEventReceivedV1(
                payment_attempt_id=attempt_id,
                vendor_event_id=event.vendor_event_id,
                provider_payment_id=event.provider_payment_id,
                kind=event.kind,
                amount_minor=event.amount.amount_minor,
                currency=event.amount.currency.value,
                occurred_at=event.occurred_at,
                inbox_id=inbox_id,
            ),
            DECODER,
            now,
            rng,
        )
    return Applied()


async def record_unmatched(
    conn: Connection,
    account_id: PspAccountId,
    vendor_event_id: PspEventId,
    reference: str,
    inbox_id: PspInboxId,
    now: datetime,
) -> None:
    """An event about no payment of ours and no refund we asked for, or that does not
    fit the payment it names, once by its id: the same event in a later page or a
    resent webhook adds nothing."""
    await conn.execute(
        """
        INSERT INTO psp_event_unmatched
          (account_id, vendor_event_id, reference, inbox_id, recorded_at)
        VALUES (%(account_id)s, %(vendor_event_id)s, %(reference)s, %(inbox_id)s,
                %(recorded_at)s)
        ON CONFLICT (account_id, vendor_event_id) DO NOTHING
        """,
        {
            "account_id": account_id,
            "vendor_event_id": vendor_event_id,
            "reference": reference,
            "inbox_id": inbox_id,
            "recorded_at": now,
        },
    )


async def apply_event(
    conn: Connection,
    attempt: LockedAttempt,
    event: PspEventReceivedV1,
    now: datetime,
    rng: random.Random,
) -> ConsumerOutcome:
    """Consumer `payment_event_apply`, per attempt, the attempt locked:
    record the event once, and move the attempt as the transition table
    says. An event of another payment at the PSP than the attempt's moves nothing: it
    is kept for a person."""
    if attempt.provider_payment_id not in (None, event.provider_payment_id):
        await record_unmatched(
            conn,
            attempt.psp_account_id,
            event.vendor_event_id,
            str(attempt.id),
            event.inbox_id,
            now,
        )
        return Applied()
    inserted = await has_row(
        conn,
        """
        INSERT INTO payment_event
          (attempt_id, vendor_event_id, kind, amount_minor, currency, occurred_at,
           inbox_id, recorded_at)
        VALUES (%(attempt)s, %(vendor_event_id)s, %(kind)s, %(amount_minor)s,
                %(currency)s, %(occurred_at)s, %(inbox)s, %(now)s)
        ON CONFLICT (attempt_id, vendor_event_id) DO NOTHING
        RETURNING vendor_event_id
        """,
        {
            "attempt": attempt.id,
            "vendor_event_id": event.vendor_event_id,
            "kind": event.kind,
            "amount_minor": event.amount_minor,
            "currency": event.currency,
            "occurred_at": event.occurred_at,
            "inbox": event.inbox_id,
            "now": now,
        },
    )
    if not inserted:
        return Stale()  # the same event, already recorded
    if attempt.provider_payment_id is None:
        # The webhook beat the create call's answer: keep the PSP's id now.
        await conn.execute(
            "UPDATE payment_attempt SET provider_payment_id = %(provider_payment_id)s"
            " WHERE id = %(attempt_id)s",
            {
                "provider_payment_id": event.provider_payment_id,
                "attempt_id": attempt.id,
            },
        )
    target = after_event(attempt.state, event.kind)
    if isinstance(target, StaleEvent):
        return Applied()
    account = await read_psp_account(conn, attempt.psp_account_id)
    assert account is not None
    await move(
        conn,
        attempt,
        target,
        account,
        now,
        rng,
        None,
        Money(event.amount_minor, Currency(event.currency)),
        APPLIER,
    )
    return Applied()
