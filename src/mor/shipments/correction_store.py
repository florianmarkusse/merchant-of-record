"""The corrections of a shipment's events in the database
(docs/design-shipments.md §7, Corrections)."""

from dataclasses import dataclass
from datetime import datetime

from postgresql_kit.rows import fetch_all

from mor.audit import Actor, ActorKind
from mor.carriers.port import ShipmentEventKind
from mor.db.connect import Connection
from mor.ids import ActorId, CarrierEventId, CorrectionNumber, ShipmentId
from mor.shipments.records import (
    CarrierTarget,
    Change,
    Correction,
    CorrectionAction,
    CountAgain,
    Disregard,
    LockedShipment,
    Reading,
    RuleRun,
    State,
    StatedTarget,
    Target,
)


@dataclass(frozen=True, kw_only=True)
class _CorrectionRow:
    number: CorrectionNumber
    action: CorrectionAction
    kind: ShipmentEventKind | None
    occurred_at: datetime | None
    carrier_event_id: CarrierEventId | None
    stated_number: CorrectionNumber | None
    reason: str
    actor_kind: ActorKind
    actor_id: ActorId
    created_at: datetime


def _target(row: _CorrectionRow) -> Target:
    if row.carrier_event_id is not None:
        return CarrierTarget(row.carrier_event_id)
    assert row.stated_number is not None  # the table's CHECK
    return StatedTarget(row.stated_number)


def _change(row: _CorrectionRow) -> Change | RuleRun:
    match row.action:
        case CorrectionAction.STATE:
            assert row.kind is not None  # the table's CHECK, both
            assert row.occurred_at is not None
            return State(row.kind, row.occurred_at)
        case CorrectionAction.DISREGARD:
            return Disregard(_target(row))
        case CorrectionAction.COUNT_AGAIN:
            return CountAgain(_target(row))
        case CorrectionAction.RULE_RUN:
            return RuleRun()


async def shipment_corrections(
    conn: Connection, shipment_id: ShipmentId
) -> list[Correction]:
    """In the order they were made."""
    rows = await fetch_all(
        conn,
        """
        SELECT number, action, kind, occurred_at, carrier_event_id, stated_number,
               reason, actor_kind, actor_id, created_at
        FROM shipment_correction WHERE shipment_id = %(shipment_id)s
        ORDER BY number
        """,
        {"shipment_id": shipment_id},
        _CorrectionRow,
    )
    corrections: list[Correction] = []
    for row in rows:
        corrections.append(
            Correction(
                number=row.number,
                change=_change(row),
                reason=row.reason,
                actor=Actor(row.actor_kind, row.actor_id),
                created_at=row.created_at,
            )
        )
    return corrections


async def insert_correction(
    conn: Connection, shipment: LockedShipment, correction: Correction
) -> None:
    kind: ShipmentEventKind | None = None
    occurred_at: datetime | None = None
    target: Target | None = None
    match correction.change:
        case State(kind=kind, occurred_at=occurred_at):
            action = CorrectionAction.STATE
        case Disregard(target=target):
            action = CorrectionAction.DISREGARD
        case CountAgain(target=target):
            action = CorrectionAction.COUNT_AGAIN
        case RuleRun():
            action = CorrectionAction.RULE_RUN
    carrier_event_id: CarrierEventId | None = None
    stated_number: CorrectionNumber | None = None
    match target:
        case CarrierTarget(carrier_event_id=carrier_event_id):
            pass
        case StatedTarget(number=stated_number):
            pass
        case None:
            pass
    await conn.execute(
        """
        INSERT INTO shipment_correction
          (shipment_id, number, action, kind, occurred_at, carrier_event_id,
           stated_number, reason, actor_kind, actor_id, created_at)
        VALUES (%(shipment_id)s, %(number)s, %(action)s, %(kind)s, %(occurred_at)s,
                %(carrier_event_id)s, %(stated_number)s, %(reason)s, %(actor_kind)s,
                %(actor_id)s, %(created_at)s)
        """,
        {
            "shipment_id": shipment.id,
            "number": correction.number,
            "action": action,
            "kind": kind,
            "occurred_at": occurred_at,
            "carrier_event_id": carrier_event_id,
            "stated_number": stated_number,
            "reason": correction.reason,
            "actor_kind": correction.actor.kind,
            "actor_id": correction.actor.id,
            "created_at": correction.created_at,
        },
    )


async def insert_reading(
    conn: Connection,
    shipment: LockedShipment,
    number: CorrectionNumber,
    reading: Reading,
) -> None:
    """How the run `number` reads an event: from now on, the reading that counts."""
    await conn.execute(
        """
        INSERT INTO shipment_event_reading
          (shipment_id, carrier_event_id, correction_number, kind, occurred_at)
        VALUES (%(shipment_id)s, %(carrier_event_id)s, %(number)s, %(kind)s,
                %(occurred_at)s)
        """,
        {
            "shipment_id": shipment.id,
            "carrier_event_id": reading.carrier_event_id,
            "number": number,
            "kind": reading.kind,
            "occurred_at": reading.occurred_at,
        },
    )
