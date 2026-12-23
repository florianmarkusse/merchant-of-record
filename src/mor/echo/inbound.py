"""Inbound events for the echo flow (docs/design-messaging.md §7), one path
for every mode:

    raw bytes ─▶ store_inbox (unique per account + sha256) + echo_inbox_stored
              ─▶ decode_inbox (consumer, per account): one
                 echo_vendor_event_received per event
    by hand   ─▶ record_manual_event: the same fact, source `manual`
              ─▶ apply_event (consumer, per job): the event once, the status
                 from the set of events, each milestone once

Transitional with the echo flow; it rehearses shipment tracking.
"""

import random
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from messaging_kit.outcome import Applied, ConsumerOutcome, Stale
from postgresql_kit.rows import fetch_all, has_row, one_row, one_value
from psycopg.rows import class_row

from mor.audit import Actor, ActorKind
from mor.db.connect import Connection
from mor.echo import registry
from mor.echo.events import VendorStatus, derive_status, rank
from mor.echo.port import (
    EchoAccount,
    EchoProvider,
    EventKind,
    EventMode,
)
from mor.echo.records import EchoEventSource
from mor.ids import ActorId
from mor.messaging.facts import (
    EchoEventsWantedV1,
    EchoInboxStoredV1,
    EchoJobArchivedV1,
    EchoJobConfirmedV1,
    EchoVendorEventReceivedV1,
    Fact,
)
from mor.messaging.store import append_fact
from mor.provider_accounts import ProviderAccountKind
from mor.vendor_failures import UndecodableBody
from mor.vendor_inbox import (
    AlreadyStored,
    Stored,
    UndecodableInbox,
    UndecodableKind,
    body_sha256,
)


DECODER = Actor(ActorKind.SYSTEM, ActorId("echo_inbox_decode"))
APPLIER = Actor(ActorKind.SYSTEM, ActorId("echo_event_apply"))
RECEIVER = Actor(ActorKind.SYSTEM, ActorId("echo_inbox"))


@dataclass(eq=False)
class UnknownReference(Exception):
    """An event for a job this account never sent. Only a vendor bug can
    cause it here; a real port turns it into an exception row for a person
    (design-architecture.md §9 does this for carrier invoice lines)."""

    detail: str


@dataclass(frozen=True, kw_only=True)
class InboundAccount:
    account: EchoAccount
    event_mode: EventMode
    webhook_secret: str
    poll_interval: timedelta


@dataclass(frozen=True)
class JobNotFound:
    job_id: uuid.UUID


@dataclass(frozen=True, kw_only=True)
class _AccountRow:
    id: uuid.UUID
    provider: EchoProvider
    kind: ProviderAccountKind
    base_url: str
    timeout_ms: int
    event_mode: EventMode
    webhook_secret: str
    poll_interval_s: int


async def inbound_account(
    conn: Connection, account_id: uuid.UUID
) -> InboundAccount | None:
    async with conn.cursor(row_factory=class_row(_AccountRow)) as cur:
        await cur.execute(
            """
            SELECT id, provider, kind, base_url, timeout_ms, event_mode,
                   webhook_secret, poll_interval_s
            FROM echo_account WHERE id = %s
            """,
            (account_id,),
        )
        row = await cur.fetchone()
    if row is None:
        return None
    account = EchoAccount(
        id=row.id,
        provider=row.provider,
        kind=row.kind,
        base_url=row.base_url,
        timeout=timedelta(milliseconds=row.timeout_ms),
    )
    return InboundAccount(
        account=account,
        event_mode=row.event_mode,
        webhook_secret=row.webhook_secret,
        poll_interval=timedelta(seconds=row.poll_interval_s),
    )


async def store_inbox(
    conn: Connection,
    account_id: uuid.UUID,
    mode: EventMode,
    body: bytes,
    now: datetime,
    rng: random.Random,
) -> Stored[uuid.UUID] | AlreadyStored:
    """Keep the raw bytes, nothing decoded, with the fact that starts the
    decoding, in the caller's transaction. The unique key decides
    "already stored": insert, and a conflict means it was. Never commits."""
    inbox_id = uuid.uuid7()
    inserted = await has_row(
        conn,
        """
        INSERT INTO echo_inbox (id, account_id, mode, body_sha256, body, received_at)
        VALUES (%(id)s, %(account)s, %(mode)s, %(body_sha256)s, %(body)s, %(now)s)
        ON CONFLICT (account_id, body_sha256) DO NOTHING
        RETURNING id
        """,
        {
            "id": inbox_id,
            "account": account_id,
            "mode": mode.value,
            "body_sha256": body_sha256(body),
            "body": body,
            "now": now,
        },
    )
    if not inserted:
        return AlreadyStored()
    await append_fact(
        conn,
        EchoInboxStoredV1(account_id=account_id, inbox_id=inbox_id),
        RECEIVER,
        now,
        rng,
    )
    return Stored(inbox_id)


@dataclass(frozen=True)
class _InboxRow:
    mode: EventMode
    body: bytes


@dataclass(frozen=True)
class _EventKindRow:
    kind: EventKind


async def decode_inbox(
    conn: Connection, stored_fact: EchoInboxStoredV1, now: datetime, rng: random.Random
) -> ConsumerOutcome:
    """Consumer `echo_inbox_decode`, per account: the stored bytes into one
    fact per event, each for its own job (one step locks one aggregate).
    Locks nothing: an inbox row never changes."""
    account_id = stored_fact.account_id
    inbox_id = stored_fact.inbox_id
    stored = await one_row(
        conn,
        "SELECT mode, body FROM echo_inbox WHERE id = %(inbox)s",
        {"inbox": inbox_id},
        _InboxRow,
    )
    mode = stored.mode
    body = stored.body
    inbound = await inbound_account(conn, account_id)
    assert inbound is not None, f"no echo account {account_id}"

    if mode == EventMode.PUSH_THIN:
        # Only "this job has news": fetching what the news is, is a poll.
        reference = registry.decode_thin_webhook(inbound.account, body)
        if isinstance(reference, UndecodableBody):
            raise UndecodableInbox(
                UndecodableKind.ECHO_NOTICE, inbox_id, reference.detail
            )
        job_id = await _job_of_account(conn, account_id, reference)
        if job_id is None:
            raise UnknownReference(f"inbox {inbox_id}: no job {reference!r}")
        await append_fact(
            conn, EchoEventsWantedV1(echo_job_id=job_id), DECODER, now, rng
        )
        return Applied()

    events = registry.decode_events(inbound.account, mode, body)
    if isinstance(events, UndecodableBody):
        raise UndecodableInbox(UndecodableKind.ECHO_EVENTS, inbox_id, events.detail)
    for event in events:
        job_id = await _job_of_account(conn, account_id, event.reference)
        if job_id is None:
            raise UnknownReference(f"inbox {inbox_id}: no job {event.reference!r}")
        await append_fact(
            conn,
            EchoVendorEventReceivedV1(
                echo_job_id=job_id,
                vendor_event_id=event.vendor_event_id,
                kind=event.kind,
                occurred_at=event.occurred_at,
                source=EchoEventSource.VENDOR,
                inbox_id=inbox_id,
            ),
            DECODER,
            now,
            rng,
        )
    return Applied()


async def _job_of_account(
    conn: Connection, account_id: uuid.UUID, reference: str
) -> uuid.UUID | None:
    try:
        job_id = uuid.UUID(reference)
    except ValueError:
        return None
    found = await has_row(
        conn,
        "SELECT id FROM echo_job WHERE id = %(job)s AND account_id = %(account)s",
        {"job": job_id, "account": account_id},
    )
    return job_id if found else None


async def record_manual_event(
    conn: Connection,
    job_id: uuid.UUID,
    kind: EventKind,
    occurred_at: datetime,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> uuid.UUID | JobNotFound:
    """A person records what they saw (on the vendor's website, say). It
    enters where a decoded vendor event does, with the person as actor.
    Never commits."""
    known = await has_row(
        conn, "SELECT 1 FROM echo_job WHERE id = %(job)s", {"job": job_id}
    )
    if not known:
        return JobNotFound(job_id)
    return await append_fact(
        conn,
        EchoVendorEventReceivedV1(
            echo_job_id=job_id,
            vendor_event_id=f"manual:{uuid.uuid7()}",
            kind=kind,
            occurred_at=occurred_at,
            source=EchoEventSource.MANUAL,
            inbox_id=None,
        ),
        actor,
        now,
        rng,
    )


async def lock_job_status(conn: Connection, job_id: uuid.UUID) -> VendorStatus:
    """An echo job's vendor status, under the job's row lock."""
    return await one_value(
        conn,
        "SELECT vendor_status FROM echo_job WHERE id = %(job)s FOR UPDATE",
        {"job": job_id},
        VendorStatus,
    )


async def apply_event(
    conn: Connection,
    current: VendorStatus,
    event: EchoVendorEventReceivedV1,
    now: datetime,
    rng: random.Random,
) -> ConsumerOutcome:
    """Consumer `echo_event_apply`, per job, the job locked (`current` is
    its status then): record the event once, derive the status from every
    event the job has, and emit each milestone the first time it is
    reached."""

    inserted = await has_row(
        conn,
        """
        INSERT INTO echo_job_event
          (echo_job_id, vendor_event_id, kind, occurred_at, source, inbox_id,
           recorded_at)
        VALUES (%(job)s, %(vendor_event_id)s, %(kind)s, %(occurred_at)s,
                %(source)s, %(inbox)s, %(now)s)
        ON CONFLICT (echo_job_id, vendor_event_id) DO NOTHING
        RETURNING vendor_event_id
        """,
        {
            "job": event.echo_job_id,
            "vendor_event_id": event.vendor_event_id,
            "kind": event.kind,
            "occurred_at": event.occurred_at,
            "source": event.source,
            "inbox": event.inbox_id,
            "now": now,
        },
    )
    if not inserted:
        return Stale()  # the same event, already recorded

    recorded = await fetch_all(
        conn,
        "SELECT kind FROM echo_job_event WHERE echo_job_id = %(job)s",
        {"job": event.echo_job_id},
        _EventKindRow,
    )
    kinds: list[EventKind] = []
    for row in recorded:
        kinds.append(row.kind)
    status = derive_status(kinds)
    if rank(status) <= rank(current):
        return Applied()

    await conn.execute(
        "UPDATE echo_job SET vendor_status = %(status)s, updated_at = %(now)s"
        " WHERE id = %(job)s",
        {"status": status.value, "now": now, "job": event.echo_job_id},
    )
    reached = await has_row(
        conn,
        """
        INSERT INTO echo_job_milestone (echo_job_id, status, reached_at)
        VALUES (%(job)s, %(status)s, %(now)s)
        ON CONFLICT (echo_job_id, status) DO NOTHING
        RETURNING status
        """,
        {"job": event.echo_job_id, "status": status.value, "now": now},
    )
    if reached:
        milestone: Fact
        match status:
            case VendorStatus.CONFIRMED:
                milestone = EchoJobConfirmedV1(echo_job_id=event.echo_job_id)
            case VendorStatus.ARCHIVED:
                milestone = EchoJobArchivedV1(echo_job_id=event.echo_job_id)
            case VendorStatus.NONE:
                raise AssertionError("no milestone for `none`")
        await append_fact(conn, milestone, APPLIER, now, rng)
    return Applied()
