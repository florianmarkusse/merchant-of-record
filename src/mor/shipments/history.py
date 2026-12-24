"""What a person reads to look into one shipment (docs/plan-shipments.md §7,
Corrections): each event as the carrier gave it, and the bytes it came from."""

from dataclasses import dataclass
from datetime import datetime

from postgresql_kit.rows import fetch_all

from mor.carriers.port import ShipmentEventKind
from mor.carriers.records import CarrierTrackingMode
from mor.db.connect import Connection
from mor.ids import CarrierEventId, CarrierInboxId, ShipmentId


@dataclass(frozen=True, kw_only=True)
class RecordedEvent:
    carrier_event_id: CarrierEventId
    kind: ShipmentEventKind
    carrier_code: str
    occurred_at: datetime  # as the carrier dates it
    received_at: datetime
    inbox_id: CarrierInboxId


async def recorded_events(
    conn: Connection, shipment_id: ShipmentId
) -> list[RecordedEvent]:
    """In the order they came; those of one page by the carrier's date."""
    return await fetch_all(
        conn,
        """
        SELECT carrier_event_id, kind, carrier_code, occurred_at, received_at,
               inbox_id
        FROM shipment_event WHERE shipment_id = %(shipment_id)s
        ORDER BY received_at, occurred_at, carrier_event_id
        """,
        {"shipment_id": shipment_id},
        RecordedEvent,
    )


@dataclass(frozen=True, kw_only=True)
class StoredBody:
    id: CarrierInboxId
    mode: CarrierTrackingMode
    body: bytes
    received_at: datetime


async def stored_bodies(conn: Connection, shipment_id: ShipmentId) -> list[StoredBody]:
    """The bytes the shipment's events were first read from, each once."""
    return await fetch_all(
        conn,
        """
        SELECT i.id, i.mode, i.body, i.received_at
        FROM carrier_inbox i
        WHERE EXISTS (SELECT 1 FROM shipment_event e
                      WHERE e.shipment_id = %(shipment_id)s AND e.inbox_id = i.id)
        ORDER BY i.received_at, i.id
        """,
        {"shipment_id": shipment_id},
        StoredBody,
    )
