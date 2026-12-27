"""What a payout rail sends us, one path for both modes (docs/design-payouts.md §9;
docs/design-messaging.md §7):

    raw bytes (webhook or fetched transfer) ─▶ store_inbox (unique per account and body
        hash) + rail_inbox_stored
    rail_inbox_decode (per account): one rail_event_received per event, for the transfer
        its reference names; one that names none of ours is a rail_event_unmatched row
        for a person, once by the rail's event id
    rail_event_apply (per payout): the event once, by the rail's id, through
        `mor.payouts.transfers`

Our transfer exists before the rail hears of it, so an event naming none never matches
later.
"""

import random
import uuid
from dataclasses import dataclass
from datetime import datetime

from messaging_kit.outcome import Applied, ConsumerOutcome, Stale
from postgresql_kit.rows import fetch_one, has_row, one_value

from mor.audit import Actor, ActorKind
from mor.db.connect import Connection
from mor.ids import (
    ActorId,
    MerchantPayoutId,
    PayoutInstructionId,
    RailAccountId,
    RailEventId,
    RailInboxId,
    new_uuid7,
)
from mor.messaging.facts import RailEventReceivedV1, RailInboxStoredV1
from mor.messaging.store import append_fact
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.payouts.store import LockedPayout, TransferNews, apply_news, instruction_of
from mor.rails import registry
from mor.rails.accounts import read_rail_account
from mor.rails.port import RailEventKind, RailStatusMode, TransferStatus
from mor.vendor_failures import UndecodableBody
from mor.vendor_inbox import (
    AlreadyStored,
    Stored,
    UndecodableInbox,
    UndecodableKind,
    body_sha256,
)


RECEIVER = Actor(ActorKind.SYSTEM, ActorId("rail_inbox"))
DECODER = Actor(ActorKind.SYSTEM, ActorId("rail_inbox_decode"))
APPLIER = Actor(ActorKind.SYSTEM, ActorId("rail_event_apply"))


async def store_inbox(
    conn: Connection,
    account_id: RailAccountId,
    mode: RailStatusMode,
    body: bytes,
    now: datetime,
    rng: random.Random,
) -> Stored[RailInboxId] | AlreadyStored:
    """Keep the raw bytes, nothing decoded, with the fact that starts the decoding.
    Insert, and a conflict means stored already. Never commits."""
    inbox_id = RailInboxId(new_uuid7(now, rng))
    inserted = await has_row(
        conn,
        """
        INSERT INTO rail_inbox (id, account_id, mode, body_sha256, body, received_at)
        VALUES (%(id)s, %(account)s, %(mode)s, %(body_sha256)s, %(body)s, %(now)s)
        ON CONFLICT (account_id, body_sha256) DO NOTHING
        RETURNING id
        """,
        {
            "id": inbox_id,
            "account": account_id,
            "mode": mode,
            "body_sha256": body_sha256(body),
            "body": body,
            "now": now,
        },
    )
    if not inserted:
        return AlreadyStored()
    stored = RailInboxStoredV1(rail_account_id=account_id, inbox_id=inbox_id)
    await append_fact(conn, stored, RECEIVER, now, rng)
    return Stored(inbox_id)


@dataclass(frozen=True)
class _Named:
    payout_id: MerchantPayoutId
    instruction_id: PayoutInstructionId


async def _named(
    conn: Connection, account_id: RailAccountId, reference: str
) -> _Named | None:
    """Our transfer that a rail's reference names, if it is this account's."""
    try:
        instruction_id = PayoutInstructionId(uuid.UUID(reference))
    except ValueError:
        return None
    return await fetch_one(
        conn,
        """
        SELECT payout_id, id AS instruction_id FROM payout_instruction
        WHERE id = %(instruction)s AND rail_account_id = %(account)s
        """,
        {"instruction": instruction_id, "account": account_id},
        _Named,
    )


async def _keep_unmatched(
    conn: Connection,
    account_id: RailAccountId,
    vendor_event_id: RailEventId,
    reference: str,
    inbox_id: RailInboxId,
    now: datetime,
) -> None:
    """For a person, on the staff Payouts page: money may have moved that we know
    nothing of."""
    await conn.execute(
        """
        INSERT INTO rail_event_unmatched
          (account_id, vendor_event_id, reference, inbox_id, recorded_at)
        VALUES (%(account)s, %(vendor_event_id)s, %(reference)s, %(inbox)s, %(now)s)
        ON CONFLICT (account_id, vendor_event_id) DO NOTHING
        """,
        {
            "account": account_id,
            "vendor_event_id": vendor_event_id,
            "reference": reference,
            "inbox": inbox_id,
            "now": now,
        },
    )


async def decode_inbox(
    conn: Connection, stored_fact: RailInboxStoredV1, now: datetime, rng: random.Random
) -> ConsumerOutcome:
    """Consumer `rail_inbox_decode`. Locks nothing: an inbox row never changes, and an
    unmatched row's insert is its own guard."""
    account_id = stored_fact.rail_account_id
    inbox_id = stored_fact.inbox_id
    body = await one_value(
        conn, "SELECT body FROM rail_inbox WHERE id = %(id)s", {"id": inbox_id}, bytes
    )
    account = await read_rail_account(conn, account_id)
    assert account is not None, account_id
    events = registry.decode_events(account, body)
    if isinstance(events, UndecodableBody):
        raise UndecodableInbox(UndecodableKind.RAIL_EVENTS, inbox_id, events.detail)
    for event in events:
        named = await _named(conn, account_id, event.reference)
        if named is None:
            await _keep_unmatched(
                conn,
                account_id,
                event.vendor_event_id,
                event.reference,
                inbox_id,
                now,
            )
            continue
        received = RailEventReceivedV1(
            payout_id=named.payout_id,
            instruction_id=named.instruction_id,
            vendor_event_id=event.vendor_event_id,
            provider_transfer_id=event.provider_transfer_id,
            kind=event.kind,
            amount_minor=event.amount.amount_minor,
            currency=event.amount.currency.value,
            failure=event.failure,
            occurred_at=event.occurred_at,
            inbox_id=inbox_id,
        )
        await append_fact(conn, received, DECODER, now, rng)
    return Applied()


def _status(kind: RailEventKind) -> TransferStatus:
    match kind:
        case RailEventKind.PAID:
            return TransferStatus.PAID
        case RailEventKind.FAILED:
            return TransferStatus.FAILED
        case RailEventKind.RETURNED:
            return TransferStatus.RETURNED


async def apply_event(
    conn: Connection,
    payout: LockedPayout,
    event: RailEventReceivedV1,
    now: datetime,
    rng: random.Random,
) -> ConsumerOutcome:
    """Consumer `rail_event_apply`, the payout locked."""
    inserted = await has_row(
        conn,
        """
        INSERT INTO payout_instruction_event
          (instruction_id, vendor_event_id, provider_transfer_id, kind, amount_minor,
           currency, failure, occurred_at, inbox_id, recorded_at)
        VALUES (%(instruction)s, %(vendor_event_id)s, %(provider_transfer_id)s,
                %(kind)s, %(amount_minor)s, %(currency)s, %(failure)s,
                %(occurred_at)s, %(inbox)s, %(now)s)
        ON CONFLICT (instruction_id, vendor_event_id) DO NOTHING
        RETURNING vendor_event_id
        """,
        {
            "instruction": event.instruction_id,
            "vendor_event_id": event.vendor_event_id,
            "provider_transfer_id": event.provider_transfer_id,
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
    instruction = await instruction_of(conn, payout, event.instruction_id)
    account = await read_rail_account(conn, instruction.rail_account_id)
    assert account is not None, instruction.id  # its foreign key
    known = instruction.provider_transfer_id
    if known is not None and known != event.provider_transfer_id:
        # A second transfer under our reference is none of ours.
        await _keep_unmatched(
            conn,
            account.id,
            event.vendor_event_id,
            str(instruction.id),
            event.inbox_id,
            now,
        )
        return Applied()
    await apply_news(
        conn,
        payout,
        instruction,
        account,
        TransferNews(
            provider_transfer_id=event.provider_transfer_id,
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
