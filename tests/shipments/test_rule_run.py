"""A changed rule run again (docs/design-shipments.md §7, A changed rule). An
older rule is played by recording an event otherwise than its bytes now read."""

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta

import pytest
from conventions_core.dates import rfc3339_seconds
from postgresql_kit.connection import transaction
from postgresql_kit.rows import fetch_all

from mor.carriers.port import ShipmentEventKind
from mor.carriers.records import CarrierTrackingMode
from mor.db.connect import Connection, connect
from mor.ids import CarrierEventId, CorrectionNumber
from mor.messaging.facts import CarrierEventReceivedV2
from mor.public_ids import shipment_public_id
from mor.shipments.__main__ import RunTotals, rule_run
from mor.shipments.corrections import (
    Corrected,
    Outcome,
    correct,
    preview_correction,
    shown_as,
)
from mor.shipments.inbound import store_inbox
from mor.shipments.records import (
    CarrierTarget,
    Disregard,
    PollingState,
    Shipment,
    TrackingStatus,
)
from mor.shipments.rule_run import Changes, Unchanged, Unreadable, run_rule
from mor.shipments.store import carrier_dates, labelled_shipments, lock_shipment
from mor.shipments.tracking import apply_event
from mor.vendor_inbox import Stored
from tests.helpers import count_rows
from tests.payments.support import (
    ACTOR,
    FAT_SALE_KEYED,
    Setup,
    drain,
    with_setup,
)
from tests.races import second_waits
from tests.shipments.support import (
    Carrier,
    fat_body,
    labelled_shipment,
    make_carrier,
    shipment_of_session,
)


KIND = ShipmentEventKind
EVENT = CarrierEventId("TE-1")
NOTHING = RunTotals(shipments=1, moved=0, only_read=0, unreadable=0)


@dataclass(frozen=True, kw_only=True)
class _Said:
    """What a push says, as its bytes have it, and as the older rule read it."""

    id: CarrierEventId
    code: str
    occurred_at: datetime
    read_as: ShipmentEventKind
    read_at: datetime


async def _said(
    setup: Setup, carrier: Carrier, shipment: Shipment, said: _Said
) -> None:
    """The bytes stored and their event applied by the older rule. The decoder
    then reads them too, and finds the event recorded."""
    assert shipment.tracking_number is not None
    now = setup.clock[0]
    async with await connect(setup.url) as conn, transaction(conn):
        stored = await store_inbox(
            conn,
            carrier.id,
            CarrierTrackingMode.PUSH_FAT,
            fat_body(
                said.id,
                shipment.tracking_number,
                said.code,
                rfc3339_seconds(said.occurred_at),
            ),
            now,
            setup.rng,
        )
        assert isinstance(stored, Stored)
        received = CarrierEventReceivedV2(
            shipment_id=shipment.id,
            carrier_event_id=said.id,
            kind=said.read_as,
            carrier_code=said.code,
            occurred_at=said.read_at,
            inbox_id=stored.inbox_id,
        )
        locked = await lock_shipment(conn, shipment.id)
        await apply_event(conn, locked, received, now, setup.rng)
    await drain(setup)


async def _run(setup: Setup, reason: str | None) -> RunTotals:
    async with await connect(setup.url) as conn:
        return await rule_run(
            conn,
            await labelled_shipments(conn),
            reason,
            lambda: setup.clock[0],
            setup.rng,
        )


@dataclass(frozen=True, kw_only=True)
class _Milestone:
    milestone: str
    occurred_at: datetime
    correction_number: int | None


async def _milestones(setup: Setup) -> list[_Milestone]:
    async with await connect(setup.url) as conn:
        return await fetch_all(
            conn,
            "SELECT milestone::text AS milestone, occurred_at, correction_number"
            " FROM shipment_milestone ORDER BY shipment_id, place",
            {},
            _Milestone,
        )


async def _count(setup: Setup, table: str) -> int:
    match table:
        case "readings":
            return await count_rows(
                setup.url, "SELECT count(*) FROM shipment_event_reading"
            )
        case "corrections":
            return await count_rows(
                setup.url, "SELECT count(*) FROM shipment_correction"
            )
        case _:
            raise AssertionError(table)


def test_a_code_now_known_delivers_the_parcel_once(
    database_url: str, capsys: pytest.CaptureFixture[str]
) -> None:
    async def body(setup: Setup) -> None:
        carrier = await make_carrier(setup, CarrierTrackingMode.PUSH_FAT)
        shipment = await labelled_shipment(setup)
        setup.clock[0] += timedelta(days=2)
        at = setup.clock[0].replace(microsecond=0) - timedelta(hours=3)
        said = _Said(
            id=EVENT, code="delivered", occurred_at=at, read_as=KIND.OTHER, read_at=at
        )
        await _said(setup, carrier, shipment, said)
        assert (await shipment_of_session(setup)).tracking_status == "none"

        # Listed, and nothing written.
        listed = await _run(setup, None)
        assert listed == RunTotals(shipments=1, moved=1, only_read=0, unreadable=0)
        printed = capsys.readouterr().out
        assert f"{shipment_public_id(shipment.id)}: none -> delivered" in printed
        assert "sends delivered" in printed
        assert "TE-1 read as delivered" in printed
        assert await _count(setup, "corrections") == 0
        assert (await shipment_of_session(setup)).tracking_status == "none"

        setup.clock[0] += timedelta(hours=1)
        assert await _run(setup, "delivered was not known") == listed
        after = await shipment_of_session(setup)
        assert after.tracking_status == TrackingStatus.DELIVERED
        assert after.return_window_ends_at == at + timedelta(days=15)
        reached = [
            _Milestone(milestone="delivered", occurred_at=at, correction_number=1)
        ]
        assert await _milestones(setup) == reached
        facts = "SELECT count(*) FROM outbox WHERE message_type = 'shipment_delivered'"
        assert await count_rows(setup.url, facts) == 1

        # Again: the rule gives what is stored.
        assert await _run(setup, "once more") == NOTHING
        assert await _count(setup, "corrections") == 1
        assert await _milestones(setup) == reached

        page = await setup.wired.control.get(
            f"http://mor/staff/shipments/{shipment_public_id(shipment.id)}"
        )
        assert "delivered (read again by correction 1)" in page.text
        assert "A changed rule, run again" in page.text
        assert "delivered was not known" in page.text

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


def test_a_date_read_otherwise_is_stored_though_nothing_follows_from_it_yet(
    database_url: str,
) -> None:
    """A hold read seven hours late would outlast the scan that ended it."""

    async def body(setup: Setup) -> None:
        carrier = await make_carrier(setup, CarrierTrackingMode.PUSH_FAT)
        shipment = await labelled_shipment(setup)
        setup.clock[0] += timedelta(days=2)
        held_at = setup.clock[0].replace(microsecond=0) - timedelta(hours=8)
        hold = _Said(
            id=EVENT,
            code="customs_hold",
            occurred_at=held_at,
            read_as=KIND.HELD_AT_CUSTOMS,
            read_at=held_at + timedelta(hours=7),
        )
        await _said(setup, carrier, shipment, hold)
        before = await _milestones(setup)
        totals = await _run(setup, "its times are local")
        assert totals == RunTotals(shipments=1, moved=0, only_read=1, unreadable=0)
        assert await _count(setup, "readings") == 1
        assert await _milestones(setup) == before

        moving_at = held_at + timedelta(hours=2)
        moving = _Said(
            id=CarrierEventId("TE-2"),
            code="in_transit",
            occurred_at=moving_at,
            read_as=KIND.IN_TRANSIT,
            read_at=moving_at,
        )
        await _said(setup, carrier, shipment, moving)
        after = await shipment_of_session(setup)
        assert after.tracking_status == TrackingStatus.IN_TRANSIT

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


def test_dates_put_right_are_no_longer_counted_as_ahead(database_url: str) -> None:
    async def body(setup: Setup) -> None:
        carrier = await make_carrier(setup, CarrierTrackingMode.PUSH_FAT)
        shipment = await labelled_shipment(setup)
        at = setup.clock[0].replace(microsecond=0) - timedelta(minutes=1)
        said = _Said(
            id=EVENT,
            code="picked_up",
            occurred_at=at,
            read_as=KIND.PICKED_UP,
            read_at=at + timedelta(hours=7),
        )
        await _said(setup, carrier, shipment, said)
        since = setup.clock[0] - timedelta(days=30)
        async with await connect(setup.url) as conn:
            assert (await carrier_dates(conn, since))[0].dated_ahead == 1
        await _run(setup, "its times are local")
        async with await connect(setup.url) as conn:
            dates = await carrier_dates(conn, since)
        assert dates[0].events == 1
        assert dates[0].dated_ahead == 0

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


def test_an_event_a_person_disregarded_stays_so_when_read_otherwise(
    database_url: str,
) -> None:
    async def body(setup: Setup) -> None:
        carrier = await make_carrier(setup, CarrierTrackingMode.PUSH_FAT)
        shipment = await labelled_shipment(setup)
        setup.clock[0] += timedelta(days=1)
        now = setup.clock[0]
        at = now.replace(microsecond=0)
        said = _Said(
            id=EVENT, code="returned", occurred_at=at, read_as=KIND.LOST, read_at=at
        )
        await _said(setup, carrier, shipment, said)
        change = Disregard(CarrierTarget(EVENT))
        async with await connect(setup.url) as conn, transaction(conn):
            current = await lock_shipment(conn, shipment.id)
            outcome = await preview_correction(conn, current, change, ACTOR, now)
            assert isinstance(outcome, Outcome)
            corrected = await correct(
                conn,
                shipment.id,
                change,
                "another parcel",
                shown_as(outcome),
                ACTOR,
                now,
                setup.rng,
            )
            assert corrected == Corrected(CorrectionNumber(1))
        totals = await _run(setup, "returned was read as lost")
        assert totals == RunTotals(shipments=1, moved=0, only_read=1, unreadable=0)
        after = await shipment_of_session(setup)
        assert after.tracking_status == TrackingStatus.NONE

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


def test_a_status_derived_otherwise_is_put_right_with_no_event_read_again(
    database_url: str,
) -> None:
    async def body(setup: Setup) -> None:
        carrier = await make_carrier(setup, CarrierTrackingMode.PUSH_FAT)
        shipment = await labelled_shipment(setup)
        setup.clock[0] += timedelta(days=1)
        at = setup.clock[0].replace(microsecond=0)
        said = _Said(
            id=EVENT, code="lost", occurred_at=at, read_as=KIND.LOST, read_at=at
        )
        await _said(setup, carrier, shipment, said)
        # As a rule would have left it that took a loss for one more scan.
        async with await connect(setup.url) as conn, transaction(conn):
            await conn.execute("UPDATE shipment SET tracking_status = 'in_transit'")
        totals = await _run(setup, "a loss ends a journey")
        assert totals == RunTotals(shipments=1, moved=1, only_read=0, unreadable=0)
        assert await _count(setup, "readings") == 0
        after = await shipment_of_session(setup)
        assert after.tracking_status == TrackingStatus.LOST
        assert (await _milestones(setup))[-1].correction_number == 1

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


def test_a_return_misread_is_withdrawn_and_the_parcel_polled_again(
    database_url: str,
) -> None:
    async def body(setup: Setup) -> None:
        carrier = await make_carrier(setup, CarrierTrackingMode.POLL)
        shipment = await labelled_shipment(setup)
        setup.clock[0] += timedelta(days=1)
        at = setup.clock[0].replace(microsecond=0)
        said = _Said(
            id=EVENT,
            code="in_transit",
            occurred_at=at,
            read_as=KIND.RETURNED,
            read_at=at,
        )
        await _said(setup, carrier, shipment, said)
        setup.clock[0] += timedelta(days=1)
        await drain(setup)
        assert (await shipment_of_session(setup)).polling_state == PollingState.OVER
        await _run(setup, "a scan was read as a return")
        after = await shipment_of_session(setup)
        assert after.tracking_status == TrackingStatus.IN_TRANSIT
        assert after.polling_state == PollingState.POLLING
        assert (await _milestones(setup))[-1].milestone == "return_withdrawn"

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


def test_an_event_no_longer_in_its_bytes_leaves_the_shipment_as_it_is(
    database_url: str, capsys: pytest.CaptureFixture[str]
) -> None:
    async def body(setup: Setup) -> None:
        carrier = await make_carrier(setup, CarrierTrackingMode.PUSH_FAT)
        shipment = await labelled_shipment(setup)
        assert shipment.tracking_number is not None
        now = setup.clock[0]
        async with await connect(setup.url) as conn, transaction(conn):
            stored = await store_inbox(
                conn,
                carrier.id,
                CarrierTrackingMode.PUSH_FAT,
                fat_body(CarrierEventId("TE-OTHER"), "TRACK-NOT-OURS"),
                now,
                setup.rng,
            )
            assert isinstance(stored, Stored)
            received = CarrierEventReceivedV2(
                shipment_id=shipment.id,
                carrier_event_id=EVENT,
                kind=KIND.DELIVERED,
                carrier_code="delivered",
                occurred_at=now,
                inbox_id=stored.inbox_id,
            )
            locked = await lock_shipment(conn, shipment.id)
            await apply_event(conn, locked, received, now, setup.rng)
        before = await shipment_of_session(setup)
        totals = await _run(setup, "a better rule")
        assert totals == RunTotals(shipments=1, moved=0, only_read=0, unreadable=1)
        assert "no event TE-1" in capsys.readouterr().err
        assert await shipment_of_session(setup) == before
        assert await _count(setup, "corrections") == 0

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


def test_two_runs_at_once_change_a_shipment_once(database_url: str) -> None:
    """The second waits on the lock, and then finds nothing left to change."""

    async def body(setup: Setup) -> None:
        carrier = await make_carrier(setup, CarrierTrackingMode.PUSH_FAT)
        shipment = await labelled_shipment(setup)
        at = setup.clock[0].replace(microsecond=0)
        said = _Said(
            id=EVENT, code="lost", occurred_at=at, read_as=KIND.OTHER, read_at=at
        )
        await _said(setup, carrier, shipment, said)
        answers: list[Changes | Unchanged | Unreadable] = []

        async def run(conn: Connection) -> None:
            answers.append(
                await run_rule(
                    conn, shipment.id, "lost", ACTOR, setup.clock[0], setup.rng
                )
            )

        await second_waits(setup.url, run, run)
        assert isinstance(answers[0], Changes)
        assert answers[1] == Unchanged()
        assert len(await _milestones(setup)) == 1

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


def test_a_run_beside_a_delivery_does_not_send_it_again(database_url: str) -> None:
    """The run waits for the event being applied, and decides with it: from the
    status before it, the delivery would be reached a second time."""

    async def body(setup: Setup) -> None:
        carrier = await make_carrier(setup, CarrierTrackingMode.PUSH_FAT)
        shipment = await labelled_shipment(setup)
        assert shipment.tracking_number is not None
        setup.clock[0] += timedelta(days=1)
        now = setup.clock[0]
        at = now.replace(microsecond=0)
        said = _Said(
            id=EVENT,
            code="picked_up",
            occurred_at=at - timedelta(hours=1),
            read_as=KIND.OTHER,
            read_at=at - timedelta(hours=1),
        )
        await _said(setup, carrier, shipment, said)
        delivery = CarrierEventId("TE-2")
        async with await connect(setup.url) as conn, transaction(conn):
            stored = await store_inbox(
                conn,
                carrier.id,
                CarrierTrackingMode.PUSH_FAT,
                fat_body(
                    delivery, shipment.tracking_number, "delivered", rfc3339_seconds(at)
                ),
                now,
                setup.rng,
            )
        assert isinstance(stored, Stored)
        received = CarrierEventReceivedV2(
            shipment_id=shipment.id,
            carrier_event_id=delivery,
            kind=KIND.DELIVERED,
            carrier_code="delivered",
            occurred_at=at,
            inbox_id=stored.inbox_id,
        )

        async def deliver(conn: Connection) -> None:
            locked = await lock_shipment(conn, shipment.id)
            await apply_event(conn, locked, received, now, setup.rng)

        async def run(conn: Connection) -> None:
            ran = await run_rule(conn, shipment.id, "picked_up", ACTOR, now, setup.rng)
            assert isinstance(ran, Changes)

        await second_waits(setup.url, deliver, run)
        after = await shipment_of_session(setup)
        assert after.tracking_status == TrackingStatus.DELIVERED
        reached = await _milestones(setup)
        assert [milestone.milestone for milestone in reached] == ["delivered"]

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


def test_a_person_cannot_send_a_rule_run_as_a_correction(database_url: str) -> None:
    async def body(setup: Setup) -> None:
        await make_carrier(setup, CarrierTrackingMode.PUSH_FAT)
        shipment = await labelled_shipment(setup)
        refused = await setup.wired.control.post(
            f"http://mor/staff/shipments/{shipment_public_id(shipment.id)}/correct",
            data={"action": "rule_run", "reason": "x"},
            headers={"origin": "http://mor"},
        )
        assert refused.status_code == 400

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))
