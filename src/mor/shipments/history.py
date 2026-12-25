"""What a person reads to look into one shipment (docs/design-shipments.md §7,
Corrections): each event as the carrier gave it, and the bytes it came from."""

from dataclasses import dataclass
from datetime import datetime

from postgresql_kit.rows import fetch_all

from mor.carriers.port import ShipmentEventKind
from mor.carriers.records import CarrierTrackingMode
from mor.db.connect import Connection
from mor.ids import CarrierEventId, CarrierInboxId, CorrectionNumber, ShipmentId


@dataclass(frozen=True, kw_only=True)
class RecordedEvent:
    carrier_event_id: CarrierEventId
    kind: ShipmentEventKind  # as last read, the date too
    carrier_code: str
    occurred_at: datetime  # as the carrier dates it
    received_at: datetime
    inbox_id: CarrierInboxId
    read_by: CorrectionNumber | None  # the rule run that reads it so, if one does


async def recorded_events(
    conn: Connection, shipment_id: ShipmentId
) -> list[RecordedEvent]:
    """In the order they came; those of one page by the carrier's date."""
    return await fetch_all(
        conn,
        """
        SELECT e.carrier_event_id, coalesce(r.kind, e.kind) AS kind, e.carrier_code,
               coalesce(r.occurred_at, e.occurred_at) AS occurred_at,
               e.received_at, e.inbox_id, r.correction_number AS read_by
        FROM shipment_event e
        LEFT JOIN shipment_event_reading r
          ON r.shipment_id = e.shipment_id
         AND r.carrier_event_id = e.carrier_event_id
         AND r.correction_number = (
           SELECT max(l.correction_number) FROM shipment_event_reading l
           WHERE l.shipment_id = e.shipment_id
             AND l.carrier_event_id = e.carrier_event_id)
        WHERE e.shipment_id = %(shipment_id)s
        ORDER BY e.received_at, occurred_at, e.carrier_event_id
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
