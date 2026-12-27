"""What the shipment fuzzers check about polling (docs/design-shipments.md §7).
The times are written out again here, never read from the code under test.

After every action: a polled shipment has one poll due, the last of its
numbers, each of which was used once; any other has none. Only a return opened again
is asked anew while a poll was due, which then does nothing. The poll due comes no
later than its quiet time allows. A shipment whose polling is over is returned,
or a return that was delivered, or was polled at or after its return window's close;
a stopped one was polled when its carrier had said nothing for 45 days, and so is
over if it was never scanned and its label is cancelled or a return's; either was
polled since a person last corrected it. A shipment of a carrier that pushes is never
polled, and a polling carrier's label is once its start ran.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta

from postgresql_kit.rows import fetch_all

from mor.carriers.records import CarrierTrackingMode
from mor.db.connect import Connection
from mor.ids import ShipmentId, TrackingNumber
from mor.shipments.polling import JOURNEY_ENDED
from mor.shipments.records import PollingState, TrackingStatus


# The fuzzed accounts' own interval: long, so that a run of months has few polls.
POLL_INTERVAL = timedelta(hours=6)
# Time that passes while a carrier is polled: within each row of the table
# (docs/design-shipments.md §7, Polling), and past its end.
PASSING = (
    timedelta(hours=6),
    timedelta(hours=6),
    timedelta(days=1),
    timedelta(days=4),
    timedelta(days=15),
    timedelta(days=46),
)
POLLING_REACHED = (
    "polled until returned",
    "polled until destroyed",
    "polled until the return window closed",
    "stopped for want of news",
    "polled again",
    "a withdrawal found by the last look",
)


@dataclass(frozen=True, kw_only=True)
class _Followed:
    id: ShipmentId
    tracking_mode: CarrierTrackingMode
    tracking_status: TrackingStatus
    return_window_ends_at: datetime | None
    polling_state: PollingState
    polling_since: datetime | None
    poll_number: int
    started: bool  # its shipment_tracking_start ran
    last_event_at: datetime | None
    corrected_at: datetime | None  # last
    cancelled: bool  # its label
    of_return: bool
    reopened_seq: int | None  # a return, last


@dataclass(frozen=True, kw_only=True)
class _Poll:
    shipment_id: ShipmentId
    seq: int
    number: int
    created_at: datetime
    not_before: datetime
    attempts: int
    handled_at: datetime | None


def _longest_wait(quiet: timedelta) -> timedelta:
    if quiet < timedelta(days=3):
        return timedelta(hours=6)
    if quiet < timedelta(days=14):
        return timedelta(hours=12)
    return timedelta(days=1)


def _last_news(shipment: _Followed) -> datetime:
    assert shipment.polling_since is not None, shipment
    if shipment.last_event_at is None:
        return shipment.polling_since
    return max(shipment.polling_since, shipment.last_event_at)


async def _followed(conn: Connection) -> list[_Followed]:
    return await fetch_all(
        conn,
        """
        SELECT s.id, a.tracking_mode, s.tracking_status, s.return_window_ends_at,
               s.polling_state, s.polling_since, s.poll_number,
               EXISTS (
                 SELECT 1 FROM outbox o
                 JOIN outbox_delivery d ON d.message_id = o.id
                 WHERE o.aggregate_id = s.id
                   AND d.consumer = 'shipment_tracking_start'
                   AND d.handled_at IS NOT NULL) AS started,
               (SELECT max(e.received_at) FROM shipment_event e
                WHERE e.shipment_id = s.id) AS last_event_at,
               (SELECT max(c.created_at) FROM shipment_correction c
                WHERE c.shipment_id = s.id) AS corrected_at,
               s.booking_state = 'cancelled' AS cancelled,
               s.return_id IS NOT NULL AS of_return,
               (SELECT max(o.seq) FROM outbox o
                WHERE o.message_type = 'return_reopened'
                  AND o.payload->>'return_id' = s.return_id::text) AS reopened_seq
        FROM shipment s
        JOIN carrier_account a ON a.id = s.carrier_account_id
        ORDER BY s.id, a.id
        """,
        {},
        _Followed,
    )


async def _polls(conn: Connection) -> dict[ShipmentId, list[_Poll]]:
    """Every poll scheduled, by shipment, in the order they were."""
    polls = await fetch_all(
        conn,
        """
        SELECT o.aggregate_id AS shipment_id, o.seq,
               (o.payload->>'number')::int AS number, o.created_at,
               d.not_before, d.attempts, d.handled_at
        FROM outbox o
        JOIN outbox_delivery d ON d.message_id = o.id
        WHERE o.message_type = 'shipment_poll_due'
        ORDER BY o.seq, d.message_id, d.consumer
        """,
        {},
        _Poll,
    )
    by_shipment: dict[ShipmentId, list[_Poll]] = {}
    for poll in polls:
        by_shipment.setdefault(poll.shipment_id, []).append(poll)
    return by_shipment


def _check_due(shipment: _Followed, poll: _Poll) -> None:
    """The poll due is the shipment's last, and not too late."""
    assert poll.number == shipment.poll_number, (shipment, poll)
    if poll.attempts:
        return  # deferred by a failed fetch, to its retry
    wait = poll.not_before - poll.created_at
    if poll.created_at == shipment.polling_since:
        assert wait <= timedelta(hours=6), (shipment, poll)
        return
    assert wait > timedelta(), f"polled without a pause: {shipment}, {poll}"
    quiet = max(poll.created_at - _last_news(shipment), timedelta())
    assert wait <= _longest_wait(quiet), (shipment, poll)


def _check_looked_since_corrected(shipment: _Followed, looked_at: datetime) -> None:
    if shipment.corrected_at is not None:
        assert looked_at >= shipment.corrected_at, f"not asked again: {shipment}"


def _silent_and_unused(shipment: _Followed) -> bool:
    """Its silence is as it should be, or no worry, so it is over and waits on
    nobody."""
    unused = shipment.cancelled or shipment.of_return
    return unused and shipment.tracking_status == TrackingStatus.NONE


def _arrived(shipment: _Followed) -> bool:
    """A return's delivery opens no window to be watched."""
    return shipment.of_return and shipment.tracking_status == TrackingStatus.DELIVERED


def _superseded(shipment: _Followed, poll: _Poll) -> bool:
    """Its return was opened again since it was scheduled. By the order they were
    written in, under the shipment's lock: who opens it again may have waited for that
    lock while the clock went on."""
    if shipment.reopened_seq is None or poll.number == shipment.poll_number:
        return False
    return poll.seq < shipment.reopened_seq


async def check_polling(conn: Connection) -> None:
    polls = await _polls(conn)
    for shipment in await _followed(conn):
        scheduled = polls.get(shipment.id, [])
        numbers: list[int] = []
        due: list[_Poll] = []
        looked_at: datetime | None = None
        for poll in scheduled:
            numbers.append(poll.number)
            if poll.handled_at is not None:
                looked_at = poll.handled_at
            elif not _superseded(shipment, poll):
                due.append(poll)
        assert numbers == list(range(1, shipment.poll_number + 1)), (shipment, numbers)
        match shipment.polling_state:
            case PollingState.NOT_POLLED:
                assert scheduled == [], (shipment, scheduled)
                polled = shipment.tracking_mode == CarrierTrackingMode.POLL
                assert not (polled and shipment.started), f"never polled: {shipment}"
                continue
            case PollingState.POLLING:
                assert len(due) == 1, (shipment, due)
                _check_due(shipment, due[0])
            case PollingState.OVER:
                assert due == [], (shipment, due)
                assert looked_at is not None, shipment
                _check_looked_since_corrected(shipment, looked_at)
                if _silent_and_unused(shipment):
                    quiet = looked_at - _last_news(shipment)
                    assert quiet >= timedelta(days=45), (shipment, looked_at)
                    continue
                closes_at = shipment.return_window_ends_at
                closed = closes_at is not None and closes_at <= looked_at
                ended = shipment.tracking_status in JOURNEY_ENDED
                assert ended or closed or _arrived(shipment), (
                    f"over too soon, at {looked_at}: {shipment}"
                )
            case PollingState.STOPPED:
                assert due == [], (shipment, due)
                assert looked_at is not None, shipment
                _check_looked_since_corrected(shipment, looked_at)
                assert shipment.return_window_ends_at is None, shipment
                assert not _silent_and_unused(shipment), shipment
                quiet = looked_at - _last_news(shipment)
                assert quiet >= timedelta(days=45), (shipment, looked_at)
        assert shipment.tracking_mode == CarrierTrackingMode.POLL, shipment


async def check_polling_ended(conn: Connection) -> None:
    """After a drain of months with nothing new: no carrier is asked for
    ever."""
    for shipment in await _followed(conn):
        assert shipment.polling_state != PollingState.POLLING, shipment


async def stopped(conn: Connection) -> list[ShipmentId]:
    """The shipments a person may poll again, in the order they were made."""
    found: list[ShipmentId] = []
    for shipment in await _followed(conn):
        if shipment.polling_state == PollingState.STOPPED:
            found.append(shipment.id)
    return found


@dataclass(frozen=True, kw_only=True)
class Delivering:
    """A polled parcel on its way whose delivery the carrier will withdraw."""

    id: ShipmentId
    tracking_number: TrackingNumber


async def delivering_to_withdraw(conn: Connection) -> list[Delivering]:
    """Those the fake said nothing about yet beyond the scans before the
    delivery."""
    return await fetch_all(
        conn,
        """
        SELECT s.id, s.tracking_number
        FROM shipment s
        JOIN fake_vendor.carrier_shipment c ON c.tracking_number = s.tracking_number
        WHERE s.polling_state = 'polling' AND c.script = 'withdrawn'
          AND NOT EXISTS (SELECT 1 FROM fake_vendor.carrier_track_event e
                          WHERE e.tracking_number = s.tracking_number AND e.step >= 2)
        ORDER BY s.id, c.tracking_number
        """,
        {},
        Delivering,
    )


@dataclass(frozen=True, kw_only=True)
class _Withdrawal:
    shipment_id: ShipmentId


async def polling_reached(conn: Connection) -> set[str]:
    """The polling milestones the rows show."""
    reached: set[str] = set()
    for shipment in await _followed(conn):
        match shipment.polling_state:
            case PollingState.NOT_POLLED | PollingState.POLLING:
                pass
            case PollingState.OVER:
                if shipment.tracking_status in JOURNEY_ENDED:
                    reached.add(f"polled until {shipment.tracking_status.value}")
                elif _arrived(shipment):
                    reached.add("polled until a return arrived")
                elif _silent_and_unused(shipment):
                    pass  # cancel_checks.py and return_checks.py name theirs
                else:
                    reached.add("polled until the return window closed")
            case PollingState.STOPPED:
                reached.add("stopped for want of news")
    late = await fetch_all(
        conn,
        """
        SELECT w.shipment_id
        FROM shipment_event w
        WHERE w.kind = 'delivery_withdrawn' AND EXISTS (
          SELECT 1 FROM shipment_event d
          WHERE d.shipment_id = w.shipment_id AND d.kind = 'delivered'
            AND least(d.occurred_at, d.received_at) + interval '360 hours'
                <= w.received_at)
        ORDER BY w.shipment_id, w.carrier_event_id
        """,
        {},
        _Withdrawal,
    )
    if late:
        reached.add("a withdrawal found by the last look")
    return reached
