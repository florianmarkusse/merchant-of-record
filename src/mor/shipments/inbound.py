"""What carriers send us about labels, one path for every mode
(docs/design-shipments.md §7; docs/design-messaging.md §7):

    raw bytes (webhook or tracking page) ─▶ store_inbox (unique per account
        and body hash) + carrier_inbox_stored
    carrier_inbox_decode (per account): each event becomes
        carrier_event_received for the shipment whose label has its
        tracking number; a thin notice becomes shipment_events_wanted; one
        for a tracking number no shipment has is a carrier_event_unmatched
        row, once by the carrier's event id, with its fact
    carrier_event_match (on carrier_event_unmatched, and on
        shipment_label_booked): the stored unmatched events of a tracking
        number, once a shipment has it, go the same way

An event can name a label before we know it is ours: the booking's answer
was lost, or extra labels are being sorted out. Both sides may come first,
as a bank credit and its payout do (mor.bank.matching): the unmatched row
and the label's tracking number are each committed with the fact that runs
the match, so whichever commits second sees both. Neither side locks: an
event matched by both is sent twice, and the carrier's event id records it
once (`shipment_event`, mor.shipments.tracking).

The guard against a duplicate event is the carrier's event id; the body
hash only means "these bytes are stored already". Matching is by tracking
number, not by our reference: an extra label a `compensable` resend made
carries our reference too, and its events are not the shipment's.
"""

import random
import uuid
from dataclasses import dataclass
from datetime import datetime

from messaging_kit.outcome import Applied, ConsumerOutcome, Stale
from postgresql_kit.rows import has_row, one_row, one_value
from psycopg.rows import class_row

from mor.audit import Actor, ActorKind
from mor.carriers import registry
from mor.carriers.accounts import read_carrier_account
from mor.carriers.port import CarrierEvent
from mor.carriers.records import CarrierAccount, CarrierTrackingMode
from mor.db.connect import Connection
from mor.ids import (
    ActorId,
    CarrierAccountId,
    CarrierEventId,
    CarrierInboxId,
    ShipmentId,
    TrackingNumber,
    new_uuid7,
)
from mor.messaging.facts import (
    CarrierEventReceivedV1,
    CarrierEventUnmatchedV1,
    CarrierInboxStoredV1,
    ShipmentEventsWantedV1,
)
from mor.messaging.store import append_fact
from mor.shipments.records import WITH_LABEL
from mor.vendor_failures import UndecodableBody
from mor.vendor_inbox import (
    AlreadyStored,
    Stored,
    UndecodableInbox,
    UndecodableKind,
    body_sha256,
)


RECEIVER = Actor(ActorKind.SYSTEM, ActorId("carrier_inbox"))
DECODER = Actor(ActorKind.SYSTEM, ActorId("carrier_inbox_decode"))
MATCHER = Actor(ActorKind.SYSTEM, ActorId("carrier_event_match"))


async def store_inbox(
    conn: Connection,
    account_id: CarrierAccountId,
    mode: CarrierTrackingMode,
    body: bytes,
    now: datetime,
    rng: random.Random,
) -> Stored[CarrierInboxId] | AlreadyStored:
    """Keep the raw bytes, nothing decoded, with the fact that starts the
    decoding. Insert, and a conflict means stored already. Never
    commits."""
    inbox_id = CarrierInboxId(new_uuid7(now, rng))
    inserted = await has_row(
        conn,
        """
        INSERT INTO carrier_inbox
          (id, account_id, mode, body_sha256, body, received_at)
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
    await append_fact(
        conn,
        CarrierInboxStoredV1(carrier_account_id=account_id, inbox_id=inbox_id),
        RECEIVER,
        now,
        rng,
    )
    return Stored(inbox_id)


@dataclass(frozen=True)
class _InboxRow:
    mode: CarrierTrackingMode
    body: bytes


async def _inbox(conn: Connection, inbox_id: CarrierInboxId) -> _InboxRow:
    return await one_row(
        conn,
        "SELECT mode, body FROM carrier_inbox WHERE id = %(inbox)s",
        {"inbox": inbox_id},
        _InboxRow,
    )


async def _account(conn: Connection, account_id: CarrierAccountId) -> CarrierAccount:
    account = await read_carrier_account(conn, account_id)
    assert account is not None, f"no carrier account {account_id}"
    return account


@dataclass(frozen=True)
class _Labelled:
    id: ShipmentId


async def _shipment_of_label(
    conn: Connection, account_id: CarrierAccountId, tracking_number: TrackingNumber
) -> ShipmentId | None:
    """The shipment whose own label has this number, if any yet: a cancelled label
    can be scanned all the same. One still
    sorting out extra labels has the number it means to keep, but a person may
    yet book another in its place: its events wait for `shipment_label_booked`,
    as those of a lost answer do."""
    async with conn.cursor(row_factory=class_row(_Labelled)) as cur:
        await cur.execute(
            """
            SELECT id FROM shipment
            WHERE carrier_account_id = %(account_id)s
              AND tracking_number = %(tracking_number)s
              AND booking_state = ANY(%(with_label)s)
            """,
            {
                "account_id": account_id,
                "tracking_number": tracking_number,
                "with_label": list(WITH_LABEL),
            },
        )
        found = await cur.fetchone()
    return None if found is None else found.id


def _received(
    shipment_id: ShipmentId, event: CarrierEvent, inbox_id: CarrierInboxId
) -> CarrierEventReceivedV1:
    return CarrierEventReceivedV1(
        shipment_id=shipment_id,
        carrier_event_id=event.carrier_event_id,
        kind=event.kind,
        carrier_code=event.carrier_code,
        occurred_at=event.occurred_at,
        inbox_id=inbox_id,
    )


async def _unmatched(
    conn: Connection,
    account_id: CarrierAccountId,
    carrier_event_id: CarrierEventId,
    tracking_number: TrackingNumber,
    inbox_id: CarrierInboxId,
    now: datetime,
    rng: random.Random,
) -> None:
    """Keep an event no shipment has yet, once by its id, with the fact
    that matches it: the same event in a later page adds nothing."""
    inserted = await has_row(
        conn,
        """
        INSERT INTO carrier_event_unmatched
          (account_id, carrier_event_id, tracking_number, inbox_id, recorded_at)
        VALUES (%(account)s, %(carrier_event_id)s, %(tracking_number)s, %(inbox)s,
                %(now)s)
        ON CONFLICT (account_id, carrier_event_id) DO NOTHING
        RETURNING carrier_event_id
        """,
        {
            "account": account_id,
            "carrier_event_id": carrier_event_id,
            "tracking_number": tracking_number,
            "inbox": inbox_id,
            "now": now,
        },
    )
    if not inserted:
        return
    await append_fact(
        conn,
        CarrierEventUnmatchedV1(
            carrier_account_id=account_id, tracking_number=tracking_number
        ),
        DECODER,
        now,
        rng,
    )


async def decode_inbox(
    conn: Connection,
    stored_fact: CarrierInboxStoredV1,
    now: datetime,
    rng: random.Random,
) -> ConsumerOutcome:
    """Consumer `carrier_inbox_decode`, per account: the stored bytes into
    one fact per event, each for its own shipment (one step locks one
    aggregate). Locks nothing: an inbox row never changes, and an
    unmatched row's insert is its own guard."""
    account_id = stored_fact.carrier_account_id
    inbox_id = stored_fact.inbox_id
    stored = await _inbox(conn, inbox_id)
    account = await _account(conn, account_id)

    match stored.mode:
        case CarrierTrackingMode.PUSH_THIN:
            notice = registry.decode_thin_webhook(account, stored.body)
            if isinstance(notice, UndecodableBody):
                raise UndecodableInbox(
                    UndecodableKind.CARRIER_NOTICE, inbox_id, notice.detail
                )
            shipment_id = await _shipment_of_label(
                conn, account_id, notice.tracking_number
            )
            if shipment_id is None:
                await _unmatched(
                    conn,
                    account_id,
                    notice.carrier_event_id,
                    notice.tracking_number,
                    inbox_id,
                    now,
                    rng,
                )
                return Applied()
            await append_fact(
                conn, ShipmentEventsWantedV1(shipment_id=shipment_id), DECODER, now, rng
            )
            return Applied()
        case CarrierTrackingMode.PUSH_FAT | CarrierTrackingMode.POLL:
            pass

    events = registry.decode_events(account, stored.body)
    if isinstance(events, UndecodableBody):
        raise UndecodableInbox(UndecodableKind.CARRIER_EVENTS, inbox_id, events.detail)
    for event in events:
        shipment_id = await _shipment_of_label(conn, account_id, event.tracking_number)
        if shipment_id is None:
            await _unmatched(
                conn,
                account_id,
                event.carrier_event_id,
                event.tracking_number,
                inbox_id,
                now,
                rng,
            )
            continue
        await append_fact(
            conn, _received(shipment_id, event, inbox_id), DECODER, now, rng
        )
    return Applied()


@dataclass(frozen=True)
class _UnmatchedRow:
    carrier_event_id: CarrierEventId
    inbox_id: CarrierInboxId


async def match_unmatched(
    conn: Connection,
    account_id: CarrierAccountId,
    tracking_number: TrackingNumber,
    now: datetime,
    rng: random.Random,
) -> ConsumerOutcome:
    """Consumer `carrier_event_match`: the unmatched events of a tracking
    number, once a shipment's label has it, sent on as the decoder would
    have. Each inbox body is decoded again; the raw bytes stay the only
    source. Locks nothing (see the module's docstring)."""
    shipment_id = await _shipment_of_label(conn, account_id, tracking_number)
    if shipment_id is None:
        return Stale()  # not ours yet: the label's own fact matches it later
    async with conn.cursor(row_factory=class_row(_UnmatchedRow)) as cur:
        await cur.execute(
            """
            SELECT carrier_event_id, inbox_id FROM carrier_event_unmatched
            WHERE account_id = %(account_id)s AND tracking_number = %(tracking_number)s
            ORDER BY recorded_at, carrier_event_id
            """,
            {"account_id": account_id, "tracking_number": tracking_number},
        )
        waiting = await cur.fetchall()
    if not waiting:
        return Stale()
    account = await _account(conn, account_id)
    wanted: set[CarrierEventId] = set()
    inbox_ids: list[CarrierInboxId] = []
    for row in waiting:
        wanted.add(row.carrier_event_id)
        if row.inbox_id not in inbox_ids:
            inbox_ids.append(row.inbox_id)
    fetch_wanted = False
    for inbox_id in inbox_ids:
        stored = await _inbox(conn, inbox_id)
        match stored.mode:
            case CarrierTrackingMode.PUSH_THIN:
                # A thin notice says only "news": one fetch finds it all.
                fetch_wanted = True
                continue
            case CarrierTrackingMode.PUSH_FAT | CarrierTrackingMode.POLL:
                pass
        events = registry.decode_events(account, stored.body)
        if isinstance(events, UndecodableBody):
            raise UndecodableInbox(
                UndecodableKind.CARRIER_EVENTS, inbox_id, events.detail
            )
        for event in events:
            if event.carrier_event_id not in wanted:
                continue
            if event.tracking_number != tracking_number:
                continue
            await append_fact(
                conn, _received(shipment_id, event, inbox_id), MATCHER, now, rng
            )
    if fetch_wanted:
        await append_fact(
            conn, ShipmentEventsWantedV1(shipment_id=shipment_id), MATCHER, now, rng
        )
    return Applied()


async def label_account(conn: Connection, shipment_id: ShipmentId) -> CarrierAccountId:
    """The account a labelled shipment was booked with: a label needs one
    (`shipment`'s CHECK)."""
    found = await one_value(
        conn,
        "SELECT carrier_account_id FROM shipment WHERE id = %(shipment)s",
        {"shipment": shipment_id},
        uuid.UUID,
    )
    return CarrierAccountId(found)
