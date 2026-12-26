"""A shipment followed by polling its carrier (docs/design-shipments.md §7),
from the label to the poll that ends it, and the times between polls."""

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta

import pytest
from messaging_kit.outcome import Applied, ConsumerOutcome, Stale
from postgresql_kit.connection import transaction
from postgresql_kit.rows import fetch_all

from mor.carriers.records import CarrierTrackingMode
from mor.db.connect import Connection, connect
from mor.messaging.consumers import run_local
from mor.messaging.facts import ShipmentLabelBookedV1
from mor.messaging.routing import ConsumerName
from mor.public_ids import shipment_public_id
from mor.shipments.polling import (
    NextPoll,
    PollAt,
    Polled,
    PolledAgain,
    PollingNotStopped,
    PollingOver,
    PollingStopped,
    next_poll,
    poll_again,
    start_tracking,
)
from mor.shipments.records import PollingState, Shipment, TrackingStatus
from mor.shipments.store import lock_shipment
from tests.helpers import ENV, count_rows
from tests.payments.support import (
    ACTOR,
    FAT_SALE_KEYED,
    SG_ADDRESS,
    Setup,
    drain,
    with_setup,
)
from tests.races import second_waits
from tests.run_clock import RUN_START
from tests.shipments.support import (
    Carrier,
    fault,
    labelled_shipment,
    make_carrier,
    shipment_of_session,
)


SAME_SITE = {"origin": "http://mor"}
NOW = RUN_START
FIVE_MINUTES = timedelta(minutes=5)
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
WINDOW = timedelta(days=15)  # the quote's 14, and the last calendar day


def _polled(
    quiet: timedelta,
    *,
    status: TrackingStatus = TrackingStatus.IN_TRANSIT,
    closes_in: timedelta | None = None,
    has_news: bool = False,
    cancelled: bool = False,
    of_return: bool = False,
    interval: timedelta = FIVE_MINUTES,
) -> Polled:
    return Polled(
        status=status,
        return_window_ends_at=None if closes_in is None else NOW + closes_in,
        last_news_at=NOW - quiet,
        has_news=has_news,
        cancelled=cancelled,
        of_return=of_return,
        interval=interval,
    )


@pytest.mark.parametrize(
    ("polled", "following"),
    [
        # The longer without news, the longer to the next poll.
        (_polled(timedelta()), PollAt(NOW + FIVE_MINUTES)),
        (_polled(3 * DAY - HOUR), PollAt(NOW + FIVE_MINUTES)),
        (_polled(3 * DAY), PollAt(NOW + 12 * HOUR)),
        (_polled(14 * DAY - HOUR), PollAt(NOW + 12 * HOUR)),
        (_polled(14 * DAY), PollAt(NOW + DAY)),
        (_polled(45 * DAY - HOUR), PollAt(NOW + DAY)),
        (_polled(45 * DAY), PollingStopped()),
        # A cancelled label should bring none; one that did is looked into.
        (
            _polled(44 * DAY, status=TrackingStatus.NONE, cancelled=True),
            PollAt(NOW + DAY),
        ),
        (_polled(45 * DAY, status=TrackingStatus.NONE, cancelled=True), PollingOver()),
        (_polled(45 * DAY, status=TrackingStatus.NONE), PollingStopped()),
        (_polled(45 * DAY, cancelled=True), PollingStopped()),
        # A return's buyer may never send it; one that was sent is looked into.
        (_polled(45 * DAY, status=TrackingStatus.NONE, of_return=True), PollingOver()),
        (_polled(45 * DAY, of_return=True), PollingStopped()),
        # Its delivery opens no window, so it is the end.
        (
            _polled(HOUR, status=TrackingStatus.DELIVERED, of_return=True),
            PollingOver(),
        ),
        # Never sooner than the account's own interval.
        (_polled(3 * DAY, interval=2 * DAY), PollAt(NOW + 2 * DAY)),
        (_polled(14 * DAY, interval=2 * DAY), PollAt(NOW + 2 * DAY)),
        # News in the page is not applied yet: the next poll decides with it.
        (_polled(45 * DAY, has_news=True), PollAt(NOW + FIVE_MINUTES)),
        (
            _polled(20 * DAY, closes_in=-HOUR, has_news=True),
            PollAt(NOW + FIVE_MINUTES),
        ),
        # A standing delivery: to its window's close, however long.
        (_polled(4 * DAY, closes_in=HOUR), PollAt(NOW + HOUR)),
        (_polled(50 * DAY, closes_in=10 * DAY), PollAt(NOW + DAY)),
        (_polled(DAY, closes_in=timedelta()), PollingOver()),
        # A lost parcel may turn up; a returned or destroyed one is at its end.
        (_polled(HOUR, status=TrackingStatus.LOST), PollAt(NOW + FIVE_MINUTES)),
        (_polled(HOUR, status=TrackingStatus.RETURNED), PollingOver()),
        (_polled(HOUR, status=TrackingStatus.DESTROYED), PollingOver()),
    ],
)
def test_the_next_poll_by_how_long_the_parcel_had_no_news(
    polled: Polled, following: NextPoll
) -> None:
    assert next_poll(polled, NOW) == following


@dataclass(frozen=True)
class _OpenPoll:
    not_before: datetime


async def _open_polls(setup: Setup) -> list[datetime]:
    async with await connect(setup.url) as conn:
        polls = await fetch_all(
            conn,
            """
            SELECT d.not_before
            FROM outbox_delivery d JOIN outbox o ON o.id = d.message_id
            WHERE o.message_type = 'shipment_poll_due' AND d.handled_at IS NULL
            ORDER BY o.seq, d.consumer
            """,
            {},
            _OpenPoll,
        )
    moments: list[datetime] = []
    for poll in polls:
        moments.append(poll.not_before)
    return moments


async def _release(
    setup: Setup, carrier: Carrier, shipment: Shipment, **extra: object
) -> None:
    released = await setup.wired.control.post(
        f"{carrier.base}/events/release",
        json={"tracking_number": shipment.tracking_number, **extra},
    )
    assert released.status_code == 200, released.text


async def _passes(setup: Setup, time: timedelta) -> Shipment:
    """The clock moves, and the worker does what is due."""
    setup.clock[0] += time
    await drain(setup)
    return await shipment_of_session(setup)


def test_a_delivered_parcel_is_polled_until_its_return_window_closes(
    database_url: str,
) -> None:
    async def body(setup: Setup) -> None:
        carrier = await make_carrier(setup, CarrierTrackingMode.POLL)
        shipment = await labelled_shipment(setup)
        assert shipment.polling_state == PollingState.POLLING
        await _release(setup, carrier, shipment, all=True)
        delivered = await _passes(setup, HOUR)
        assert delivered.tracking_status == TrackingStatus.DELIVERED
        closes_at = delivered.return_window_ends_at
        assert closes_at is not None

        setup.clock[0] = closes_at - 2 * HOUR
        await drain(setup)
        # The last look is at the close, not a poll's wait later.
        assert await _open_polls(setup) == [closes_at]
        closed = await _passes(setup, 2 * HOUR)
        assert closed.polling_state == PollingState.OVER
        assert await _open_polls(setup) == []

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


def test_a_withdrawal_the_last_look_finds_keeps_the_parcel_polled(
    database_url: str,
) -> None:
    async def body(setup: Setup) -> None:
        carrier = await make_carrier(setup, CarrierTrackingMode.POLL)
        shipment = await labelled_shipment(setup)
        # Picked up, moved, delivered; the correction comes much later.
        for _ in range(3):
            await _release(setup, carrier, shipment)
            await _passes(setup, HOUR)
        delivered = await shipment_of_session(setup)
        assert delivered.tracking_status == TrackingStatus.DELIVERED
        assert delivered.return_window_ends_at is not None
        setup.clock[0] = delivered.return_window_ends_at - 2 * HOUR
        await drain(setup)
        await _release(setup, carrier, shipment)
        withdrawn = await _passes(setup, 2 * HOUR)
        assert withdrawn.tracking_status == TrackingStatus.IN_TRANSIT
        assert withdrawn.return_window_ends_at is None
        assert withdrawn.polling_state == PollingState.POLLING
        assert len(await _open_polls(setup)) == 1

    line1 = f"WITHDRAW {SG_ADDRESS['line1']}"
    asyncio.run(
        with_setup(
            database_url, FAT_SALE_KEYED, body, buyer=SG_ADDRESS | {"line1": line1}
        )
    )


def test_a_returned_parcel_is_polled_no_more(database_url: str) -> None:
    async def body(setup: Setup) -> None:
        carrier = await make_carrier(setup, CarrierTrackingMode.POLL)
        shipment = await labelled_shipment(setup)
        await _release(setup, carrier, shipment, all=True)
        await _passes(setup, HOUR)
        returned = await _passes(setup, HOUR)
        assert returned.tracking_status == TrackingStatus.RETURNED
        assert returned.polling_state == PollingState.OVER
        assert await _open_polls(setup) == []

    line1 = f"RETURN {SG_ADDRESS['line1']}"
    asyncio.run(
        with_setup(
            database_url, FAT_SALE_KEYED, body, buyer=SG_ADDRESS | {"line1": line1}
        )
    )


def test_a_parcel_without_news_goes_to_a_person_who_polls_it_again(
    database_url: str,
) -> None:
    async def body(setup: Setup) -> None:
        carrier = await make_carrier(setup, CarrierTrackingMode.POLL)
        shipment = await labelled_shipment(setup)
        poll = f"http://mor/staff/shipments/{shipment_public_id(shipment.id)}/poll"
        early = await setup.wired.control.post(poll, headers=SAME_SITE)
        assert "not+polled+again" in early.headers["location"]
        assert len(await _open_polls(setup)) == 1

        quiet = await _passes(setup, 45 * DAY)
        assert quiet.polling_state == PollingState.STOPPED
        assert await _open_polls(setup) == []
        page = await setup.wired.control.get("http://mor/staff/shipments")
        assert "Poll again</button>" in page.text

        await _release(setup, carrier, shipment)
        again = await setup.wired.control.post(poll, headers=SAME_SITE)
        assert again.status_code == 303
        twice = await setup.wired.control.post(poll, headers=SAME_SITE)
        assert "not+polled+again" in twice.headers["location"]
        found = await _passes(setup, timedelta())
        assert found.tracking_status == TrackingStatus.PICKED_UP
        assert found.polling_state == PollingState.POLLING
        assert len(await _open_polls(setup)) == 1
        page = await setup.wired.control.get("http://mor/staff/shipments")
        assert "Poll again</button>" not in page.text

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


def test_a_label_booked_met_again_starts_no_second_poll(database_url: str) -> None:
    async def body(setup: Setup) -> None:
        await make_carrier(setup, CarrierTrackingMode.POLL)
        shipment = await labelled_shipment(setup)
        assert len(await _open_polls(setup)) == 1
        async with await connect(setup.url) as conn, transaction(conn):
            locked = await lock_shipment(conn, shipment.id)
            met = await start_tracking(conn, locked, setup.clock[0], setup.rng)
        assert met == Stale()
        assert len(await _open_polls(setup)) == 1

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


def test_a_label_booked_met_by_two_workers_at_once_starts_one_poll(
    database_url: str,
) -> None:
    """Through the consumer table, whose lock keeps the two apart."""

    async def body(setup: Setup) -> None:
        await make_carrier(setup, CarrierTrackingMode.POLL)
        shipment = await labelled_shipment(setup)
        # As before its first poll: the label booked, nothing started.
        async with await connect(setup.url) as conn, transaction(conn):
            await conn.execute(
                "UPDATE shipment SET polling_state = 'not_polled',"
                " polling_since = NULL WHERE id = %(id)s",
                {"id": shipment.id},
            )
        before = len(await _open_polls(setup))
        assert shipment.tracking_number is not None
        booked = ShipmentLabelBookedV1(
            shipment_id=shipment.id,
            order_id=shipment.order_id,
            tracking_number=shipment.tracking_number,
        )
        outcomes: list[ConsumerOutcome] = []

        async def start(conn: Connection) -> None:
            outcomes.append(
                await run_local(
                    conn,
                    ConsumerName.SHIPMENT_TRACKING_START,
                    booked,
                    ENV,
                    setup.clock[0],
                    setup.rng,
                )
            )

        await second_waits(setup.url, start, start)
        assert outcomes == [Applied(), Stale()]
        assert len(await _open_polls(setup)) == before + 1

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


def test_two_people_polling_again_at_once_start_one_poll(database_url: str) -> None:
    async def body(setup: Setup) -> None:
        await make_carrier(setup, CarrierTrackingMode.POLL)
        shipment = await labelled_shipment(setup)
        await _passes(setup, 45 * DAY)
        answers: list[PolledAgain | PollingNotStopped] = []

        async def press(conn: Connection) -> None:
            answers.append(
                await poll_again(conn, shipment.id, ACTOR, setup.clock[0], setup.rng)
            )

        await second_waits(setup.url, press, press)
        assert answers == [PolledAgain(), PollingNotStopped()]
        assert len(await _open_polls(setup)) == 1

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


@pytest.mark.parametrize("script", ["fail_500", "timeout_after_work"])
def test_a_failed_fetch_ends_no_polling(database_url: str, script: str) -> None:
    """The carrier fails once 45 quiet days are over: only its answer, that
    there is still nothing new, stops the polling."""

    async def body(setup: Setup) -> None:
        await make_carrier(setup, CarrierTrackingMode.POLL)
        shipment = await labelled_shipment(setup)
        stored = await count_rows(setup.url, "SELECT count(*) FROM carrier_inbox")
        assert stored == 1  # the first poll's page, without an event
        await fault(setup, script, "track")
        setup.clock[0] += 45 * DAY
        await drain(setup, rounds=1)
        failed = await shipment_of_session(setup)
        assert failed.polling_state == PollingState.POLLING
        assert failed.poll_number == shipment.poll_number
        answered = await _passes(setup, HOUR)
        assert answered.polling_state == PollingState.STOPPED

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


@pytest.mark.parametrize(
    "mode", [CarrierTrackingMode.PUSH_FAT, CarrierTrackingMode.PUSH_THIN]
)
def test_a_carrier_that_pushes_is_not_polled(
    database_url: str, mode: CarrierTrackingMode
) -> None:
    async def body(setup: Setup) -> None:
        carrier = await make_carrier(setup, mode)
        shipment = await labelled_shipment(setup)
        await _release(setup, carrier, shipment)
        followed = await _passes(setup, HOUR)
        assert followed.tracking_status == TrackingStatus.PICKED_UP
        assert followed.polling_state == PollingState.NOT_POLLED
        assert await _open_polls(setup) == []

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))
