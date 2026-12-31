"""What a person corrects in the shipment fuzzers (docs/design-shipments.md §7,
Corrections): what there is to correct, and the preview and confirmation as the
staff page makes them. A correction made has the outcome it was shown with."""

import random
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from postgresql_kit.connection import transaction
from postgresql_kit.rows import fetch_all

from mor.db.connect import Connection
from mor.ids import ShipmentId
from mor.shipments.correction_store import shipment_corrections
from mor.shipments.corrections import (
    Corrected,
    Outcome,
    correct,
    preview_correction,
    shown_as,
    target_of,
)
from mor.shipments.records import (
    CarrierTarget,
    Change,
    CountAgain,
    Disregard,
    PollingState,
    State,
    StatedTarget,
    Target,
)
from mor.shipments.store import lock_shipment, read_shipment, shipment_events
from mor.shipments.tracking import events_in_force
from tests.payments.support import ACTOR


type HowCorrected = Literal["state", "turn", "undo"]
# `state` an event; `turn` one that counts into one that does not, or back;
# `undo` the event that gives the status, which otherwise hardly ever is the one.
HOW_CORRECTED: tuple[HowCorrected, ...] = ("state", "turn", "undo", "undo")
CORRECTION_REACHED = (
    "an event stated",
    "an event disregarded",
    "an event counted again",
    "polled again after a correction",
    "shipment_return_withdrawn",
)


@dataclass(frozen=True, kw_only=True)
class Correctable:
    id: ShipmentId
    created_at: datetime


async def correctable(conn: Connection) -> list[Correctable]:
    return await fetch_all(
        conn,
        """
        SELECT id, created_at FROM shipment
        WHERE booking_state IN ('labelled', 'cancelling')
           OR booking_state = 'cancelled' AND tracking_number IS NOT NULL
        ORDER BY tracking_number, id
        """,
        {},
        Correctable,
    )


async def turns(conn: Connection, shipment_id: ShipmentId) -> list[Change]:
    """For every event, the correction there is about it."""
    events = await shipment_events(conn, shipment_id)
    corrections = await shipment_corrections(conn, shipment_id)
    counted: set[Target] = set()
    for event in events_in_force(events, corrections):
        counted.add(target_of(event))
    targets: list[Target] = []
    for event in events:
        targets.append(CarrierTarget(event.carrier_event_id))
    for correction in corrections:
        if isinstance(correction.change, State):
            targets.append(StatedTarget(correction.number))
    changes: list[Change] = []
    for target in targets:
        changes.append(Disregard(target) if target in counted else CountAgain(target))
    return changes


async def undoing(conn: Connection, shipment_id: ShipmentId) -> list[Change]:
    """Disregarding an event of the kind the status is named after."""
    shipment = await read_shipment(conn, shipment_id)
    events = await shipment_events(conn, shipment_id)
    corrections = await shipment_corrections(conn, shipment_id)
    counted = events_in_force(events, corrections)
    giving: set[Target] = set()
    for event in counted:
        if event.kind.value == shipment.tracking_status.value:
            giving.add(target_of(event))
    changes: list[Change] = []
    for change in await turns(conn, shipment_id):
        if isinstance(change, Disregard) and change.target in giving:
            changes.append(change)
    return changes


async def check_outcome(
    conn: Connection, shipment_id: ShipmentId, outcome: Outcome
) -> None:
    """In the correction's own transaction: what was shown is what happened, and a
    shipment no longer polled is asked for once more. Checked here, as the clock cannot
    say it later: the poll that ends the polling may have waited for the shipment's lock
    while the clock went on, and so be dated before the correction it read."""
    after = await read_shipment(conn, shipment_id)
    assert after.polling_state not in (PollingState.OVER, PollingState.STOPPED), after
    assert after.tracking_status == outcome.status, (after, outcome)
    assert after.return_window_ends_at == outcome.window_ends_at, (after, outcome)


async def correct_as_shown(
    conn: Connection,
    shipment_id: ShipmentId,
    change: Change,
    now: datetime,
    rng: random.Random,
) -> set[str]:
    """Shown and confirmed at once, under the shipment's lock, so that nothing changes
    what is shown. What it reached."""
    async with transaction(conn):
        shipment = await lock_shipment(conn, shipment_id)
        outcome = await preview_correction(conn, shipment, change, ACTOR, now)
        assert isinstance(outcome, Outcome), (change, outcome)
        corrected = await correct(
            conn,
            shipment_id,
            change,
            "the carrier called",
            shown_as(outcome),
            ACTOR,
            now,
            rng,
        )
        assert corrected == Corrected(outcome.number)
        await check_outcome(conn, shipment_id, outcome)
    return reached_by(change, outcome)


def reached_by(change: Change, outcome: Outcome) -> set[str]:
    reached: set[str] = set()
    match change:
        case State():
            reached.add("an event stated")
        case Disregard():
            reached.add("an event disregarded")
        case CountAgain():
            reached.add("an event counted again")
    if outcome.polls_now:
        reached.add("polled again after a correction")
    return reached
