"""An order's cancellation as its shipment holds it (docs/design-refunds.md §7):
the row that says it was asked, and each step it takes, with its fact. The booking
(`mor.shipments.flow`) and the cancelling itself (`mor.shipments.cancelling`) both
move it, each under the shipment's row lock. Never commits.

    asked ──┬──────────────▶ cancelled
       │    └──────────────▶ too_late
       └──▶ by_hand ──▶ cancelled | too_late
"""

import random
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from postgresql_kit.rows import fetch_one

from mor.audit import Actor, ActorKind
from mor.carriers.records import CarrierAccount, CarrierCancelMode
from mor.db.connect import Connection
from mor.ids import ActorId, ShipmentId, TrackingNumber
from mor.messaging.facts import (
    ShipmentCancelledV1,
    ShipmentCancelRefusedV1,
    ShipmentCancelWantedV1,
    ShipmentNeedsPersonV1,
)
from mor.messaging.store import append_fact
from mor.shipments.records import (
    BookingState,
    Cancellation,
    CancellationState,
    CarrierOperation,
    LockedShipment,
    PollingState,
    TrackingStatus,
)
from mor.shipments.store import end_polls, latest_request, new_request, set_booking


@dataclass(frozen=True, kw_only=True)
class _CancellationRow:
    state: CancellationState
    actor_kind: ActorKind
    actor_id: ActorId
    asked_at: datetime
    ended_at: datetime | None


async def read_cancellation(
    conn: Connection, shipment_id: ShipmentId
) -> Cancellation | None:
    row = await fetch_one(
        conn,
        """
        SELECT state, actor_kind, actor_id, asked_at, ended_at
        FROM shipment_cancellation WHERE shipment_id = %(shipment)s
        """,
        {"shipment": shipment_id},
        _CancellationRow,
    )
    if row is None:
        return None
    return Cancellation(
        state=row.state,
        asked_by=Actor(row.actor_kind, row.actor_id),
        asked_at=row.asked_at,
        ended_at=row.ended_at,
    )


async def insert_cancellation(
    conn: Connection, shipment: LockedShipment, actor: Actor, now: datetime
) -> None:
    await conn.execute(
        """
        INSERT INTO shipment_cancellation
          (shipment_id, state, actor_kind, actor_id, asked_at)
        VALUES (%(shipment)s, %(state)s, %(actor_kind)s, %(actor_id)s, %(now)s)
        """,
        {
            "shipment": shipment.id,
            "state": CancellationState.ASKED,
            "actor_kind": actor.kind,
            "actor_id": actor.id,
            "now": now,
        },
    )


async def leave_to_a_person(conn: Connection, shipment: LockedShipment) -> None:
    await conn.execute(
        "UPDATE shipment_cancellation SET state = %(state)s"
        " WHERE shipment_id = %(shipment)s",
        {"state": CancellationState.BY_HAND, "shipment": shipment.id},
    )


async def _end(
    conn: Connection,
    shipment: LockedShipment,
    state: Literal[CancellationState.CANCELLED, CancellationState.TOO_LATE],
    actor: Actor,
    now: datetime,
) -> None:
    await conn.execute(
        """
        UPDATE shipment_cancellation
        SET state = %(state)s, ended_by_kind = %(actor_kind)s,
            ended_by_id = %(actor_id)s, ended_at = %(now)s
        WHERE shipment_id = %(shipment)s
        """,
        {
            "state": state,
            "actor_kind": actor.kind,
            "actor_id": actor.id,
            "now": now,
            "shipment": shipment.id,
        },
    )


async def start_cancelling(
    conn: Connection,
    shipment: LockedShipment,
    account: CarrierAccount,
    tracking_number: TrackingNumber,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> None:
    """The shipment's label is to be cancelled: by the carrier's call, or by a
    person where it has none."""
    await set_booking(conn, shipment, BookingState.CANCELLING, now)
    match account.cancel_mode:
        case CarrierCancelMode.API:
            last = await latest_request(conn, shipment.id, CarrierOperation.CANCEL)
            number = 1 if last is None else last.number + 1
            await new_request(
                conn,
                shipment.id,
                CarrierOperation.CANCEL,
                number,
                tracking_number,
                now,
                rng,
            )
            await append_fact(
                conn,
                ShipmentCancelWantedV1(
                    shipment_id=shipment.id, order_id=shipment.order_id
                ),
                actor,
                now,
                rng,
            )
        case CarrierCancelMode.BY_HAND:
            await leave_to_a_person(conn, shipment)
            await append_fact(
                conn,
                ShipmentNeedsPersonV1(
                    shipment_id=shipment.id, order_id=shipment.order_id
                ),
                actor,
                now,
                rng,
            )


async def end_cancelled(
    conn: Connection,
    shipment: LockedShipment,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> None:
    """No label is live. What kept a shipment from its label stays beside it, but
    not a number that never became its own."""
    has_label = shipment.booking_state == BookingState.CANCELLING
    await conn.execute(
        """
        UPDATE shipment
        SET booking_state = %(state)s,
            tracking_number = CASE WHEN %(has_label)s THEN tracking_number END,
            export_declaration_no
              = CASE WHEN %(has_label)s THEN export_declaration_no END,
            updated_at = %(now)s
        WHERE id = %(id)s
        """,
        {
            "state": BookingState.CANCELLED,
            "has_label": has_label,
            "now": now,
            "id": shipment.id,
        },
    )
    if (
        shipment.polling_state == PollingState.STOPPED
        and shipment.tracking_status == TrackingStatus.NONE
    ):
        # No news is what a cancelled label should bring: nobody looks into it.
        await end_polls(conn, shipment, PollingState.OVER, now)
    await _end(conn, shipment, CancellationState.CANCELLED, actor, now)
    await append_fact(
        conn,
        ShipmentCancelledV1(shipment_id=shipment.id, order_id=shipment.order_id),
        actor,
        now,
        rng,
    )


async def end_too_late(
    conn: Connection,
    shipment: LockedShipment,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> None:
    """The carrier has the parcel, so the label stands."""
    assert shipment.booking_state == BookingState.CANCELLING, shipment.id
    await set_booking(conn, shipment, BookingState.LABELLED, now)
    await _end(conn, shipment, CancellationState.TOO_LATE, actor, now)
    await append_fact(
        conn,
        ShipmentCancelRefusedV1(shipment_id=shipment.id, order_id=shipment.order_id),
        actor,
        now,
        rng,
    )
