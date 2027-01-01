"""A shipment's status from what its carrier says (docs/design-shipments.md §7),
from the push to the row and the pages that show it."""

import asyncio
import random
from dataclasses import dataclass
from datetime import datetime, timedelta

import pytest
from messaging_kit.outcome import Applied, Stale
from postgresql_kit.connection import transaction
from postgresql_kit.rows import fetch_all, one_value

from mor.carriers.port import ShipmentEventKind
from mor.carriers.records import CarrierTrackingMode
from mor.db.connect import Connection, connect
from mor.dev_vendors.carrier import SCRIPTS
from mor.ids import CarrierEventId, ShipmentId
from mor.messaging.facts import CarrierEventReceivedV2
from mor.shipments.inbound import store_inbox
from mor.shipments.records import TrackingStatus
from mor.shipments.store import lock_shipment
from mor.shipments.tracking import apply_event
from mor.vendor_inbox import Stored
from tests.helpers import count_rows
from tests.payments.support import FAT_SALE_KEYED, SG_ADDRESS, Setup, drain, with_setup
from tests.races import second_waits
from tests.shipments.support import (
    Carrier,
    labelled_shipment,
    make_carrier,
    release_events,
    shipment_of_session,
)


@pytest.mark.parametrize(
    ("prefix", "status"),
    [
        ("", TrackingStatus.DELIVERED),
        ("LOST ", TrackingStatus.LOST),
        ("FOUND ", TrackingStatus.DELIVERED),
        ("DESTROY ", TrackingStatus.DESTROYED),
        ("RETURN ", TrackingStatus.RETURNED),
        ("WITHDRAW ", TrackingStatus.DELIVERED),
    ],
)
def test_a_journey_ends_in_its_status_though_a_step_came_early(
    database_url: str, prefix: str, status: TrackingStatus, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        carrier = await make_carrier(setup, CarrierTrackingMode.PUSH_FAT)
        shipment = await labelled_shipment(setup)
        assert shipment.tracking_status == TrackingStatus.NONE
        setup.clock[0] += timedelta(hours=6)
        await release_events(setup, carrier, shipment.tracking_number, step=1)
        await drain(setup)
        moving = await shipment_of_session(setup)
        assert moving.tracking_status == TrackingStatus.IN_TRANSIT
        setup.clock[0] += timedelta(hours=6)
        await release_events(
            setup, carrier, shipment.tracking_number, whole=True, push="twice"
        )
        await drain(setup)
        ended = await shipment_of_session(setup)
        assert ended.tracking_status == status

    line1 = f"{prefix}{SG_ADDRESS['line1']}"
    asyncio.run(
        with_setup(
            database_url, FAT_SALE_KEYED, body, rng, buyer=SG_ADDRESS | {"line1": line1}
        )
    )


async def _received(
    setup: Setup,
    carrier: Carrier,
    shipment_id: ShipmentId,
    event_id: CarrierEventId,
    kind: ShipmentEventKind,
    occurred_at: datetime,
) -> CarrierEventReceivedV2:
    """The fact of an event whose bytes arrived just now."""
    async with await connect(setup.url) as conn, transaction(conn):
        stored = await store_inbox(
            conn,
            carrier.id,
            CarrierTrackingMode.PUSH_FAT,
            event_id.encode(),
            setup.clock[0],
            setup.rng,
        )
    assert isinstance(stored, Stored)
    return CarrierEventReceivedV2(
        shipment_id=shipment_id,
        carrier_event_id=event_id,
        kind=kind,
        carrier_code=kind.value,
        occurred_at=occurred_at,
        inbox_id=stored.inbox_id,
    )


@dataclass(frozen=True)
class _SentMilestone:
    message_type: str
    number: int


async def _sent_milestones(setup: Setup) -> list[_SentMilestone]:
    """The milestone facts, in the order they were written."""
    async with await connect(setup.url) as conn:
        return await fetch_all(
            conn,
            """
            SELECT message_type::text AS message_type,
                   (payload->>'number')::int AS number
            FROM outbox WHERE actor_id = 'shipment_event_apply' ORDER BY seq
            """,
            {},
            _SentMilestone,
        )


def test_a_parcel_delivered_again_after_a_withdrawal_says_so_again(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup) -> None:
        carrier = await make_carrier(setup, CarrierTrackingMode.PUSH_FAT)
        shipment = await labelled_shipment(setup)
        for _ in SCRIPTS["withdrawn"]:
            setup.clock[0] += timedelta(hours=1)
            await release_events(setup, carrier, shipment.tracking_number, push="twice")
            await drain(setup)
        assert await _sent_milestones(setup) == [
            _SentMilestone("shipment_picked_up", 1),
            _SentMilestone("shipment_delivered", 1),
            _SentMilestone("shipment_delivery_withdrawn", 1),
            _SentMilestone("shipment_delivered", 2),
        ]

    line1 = f"WITHDRAW {SG_ADDRESS['line1']}"
    asyncio.run(
        with_setup(
            database_url, FAT_SALE_KEYED, body, rng, buyer=SG_ADDRESS | {"line1": line1}
        )
    )


def test_an_event_recorded_already_changes_nothing(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        carrier = await make_carrier(setup, CarrierTrackingMode.POLL)
        shipment = await labelled_shipment(setup)
        fact = await _received(
            setup,
            carrier,
            shipment.id,
            CarrierEventId("TE-1"),
            ShipmentEventKind.PICKED_UP,
            setup.clock[0],
        )
        outcomes: list[object] = []
        async with await connect(setup.url) as conn:
            for _ in range(2):
                async with transaction(conn):
                    locked = await lock_shipment(conn, shipment.id)
                    outcomes.append(
                        await apply_event(conn, locked, fact, setup.clock[0], setup.rng)
                    )
        assert outcomes == [Applied(), Stale()]
        assert await count_rows(setup.url, "SELECT count(*) FROM shipment_event") == 1
        assert await _sent_milestones(setup) == [
            _SentMilestone("shipment_picked_up", 1)
        ]

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


def test_two_events_applied_at_once_both_count(
    database_url: str, rng: random.Random
) -> None:
    """The later event is applied first and holds the lock; the earlier one
    waits, then sees it and leaves the status as it is."""

    async def body(setup: Setup) -> None:
        carrier = await make_carrier(setup, CarrierTrackingMode.POLL)
        shipment = await labelled_shipment(setup)
        now = setup.clock[0]
        setup.clock[0] += timedelta(hours=2)
        delivered = await _received(
            setup,
            carrier,
            shipment.id,
            CarrierEventId("TE-2"),
            ShipmentEventKind.DELIVERED,
            now + timedelta(hours=1),
        )
        picked_up = await _received(
            setup,
            carrier,
            shipment.id,
            CarrierEventId("TE-1"),
            ShipmentEventKind.PICKED_UP,
            now,
        )

        async def apply(conn: Connection, fact: CarrierEventReceivedV2) -> None:
            locked = await lock_shipment(conn, shipment.id)
            await apply_event(conn, locked, fact, setup.clock[0], setup.rng)

        await second_waits(
            setup.url,
            lambda conn: apply(conn, delivered),
            lambda conn: apply(conn, picked_up),
        )
        both = await shipment_of_session(setup)
        assert both.tracking_status == TrackingStatus.DELIVERED
        # Never picked up: the status passed it over.
        assert await _sent_milestones(setup) == [
            _SentMilestone("shipment_delivered", 1)
        ]

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


def test_staff_see_which_carrier_dates_its_events_ahead(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        carrier = await make_carrier(setup, CarrierTrackingMode.PUSH_FAT)
        shipment = await labelled_shipment(setup)
        setup.clock[0] += timedelta(hours=1)
        await release_events(setup, carrier, shipment.tracking_number)
        await drain(setup)
        page = await setup.wired.control.get("http://mor/staff/shipments")
        assert "Some events are dated in the future" not in page.text
        assert "Event dates by carrier" in page.text  # its shortest delay

        await release_events(setup, carrier, shipment.tracking_number, dated_ahead=True)
        await drain(setup)
        page = await setup.wired.control.get("http://mor/staff/shipments")
        assert "Some events are dated in the future" in page.text
        assert "8 h 0 min" in page.text
        async with await connect(setup.url) as conn:
            kept = await one_value(
                conn,
                "SELECT occurred_at > received_at FROM shipment_event"
                " WHERE shipment_id = %(shipment)s AND kind = 'in_transit'",
                {"shipment": shipment.id},
                bool,
            )
        assert kept, "the carrier's own date is stored as it gave it"

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


def test_the_return_window_follows_the_delivery_that_stands(
    database_url: str, rng: random.Random
) -> None:
    """The second delivery is heard of before the withdrawal between them: the
    status never leaves `delivered`, yet the window runs from the second."""

    async def body(setup: Setup) -> None:
        carrier = await make_carrier(setup, CarrierTrackingMode.POLL)
        shipment = await labelled_shipment(setup)
        assert shipment.return_window_ends_at is None
        start = setup.clock[0]
        setup.clock[0] += timedelta(days=3)
        window = timedelta(days=15)  # the quote's 14, and the last calendar day
        kind = ShipmentEventKind
        steps = (
            ("TE-1", kind.DELIVERED, start, start + window),
            (
                "TE-3",
                kind.DELIVERED,
                start + timedelta(days=2),
                start + timedelta(days=2) + window,
            ),
            (
                "TE-2",
                kind.DELIVERY_WITHDRAWN,
                start + timedelta(days=1),
                start + timedelta(days=2) + window,
            ),
            ("TE-4", kind.DELIVERY_WITHDRAWN, start + timedelta(days=3), None),
        )
        for event_id, event_kind, occurred_at, ends_at in steps:
            fact = await _received(
                setup,
                carrier,
                shipment.id,
                CarrierEventId(event_id),
                event_kind,
                occurred_at,
            )
            async with await connect(setup.url) as conn, transaction(conn):
                locked = await lock_shipment(conn, shipment.id)
                await apply_event(conn, locked, fact, setup.clock[0], setup.rng)
            after = await shipment_of_session(setup)
            assert after.return_window_ends_at == ends_at, event_id

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))
