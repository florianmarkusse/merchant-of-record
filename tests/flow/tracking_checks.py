"""What the shipment fuzzer checks about tracking (docs/plan-shipments.md
§7, §9), against what the fake carrier released.

After every action: an event reaches a shipment only if it is an event of
that shipment's kept label, and a shipment's status is the one its recorded
events give; the milestones recorded are ones the status can have gone
through, each sent once (`check_milestones`). After draining: the status is
the one the released events give; every event the fake released
for a kept label reached its shipment, but for those a polled carrier released
once the polling was over; under pushes, every event of a label
no shipment kept (an extra label, cancelled) is kept unmatched; under
polling, nothing is unmatched, as only our own labels are fetched.
"""

from dataclasses import dataclass
from datetime import datetime

from postgresql_kit.rows import one_value
from psycopg.rows import class_row

from mor.carriers.dev_client import EVENT_KINDS
from mor.carriers.port import ShipmentEventKind
from mor.carriers.records import CarrierTrackingMode
from mor.db.connect import Connection
from mor.ids import CarrierAccountId, CarrierEventId, ShipmentId, TrackingNumber
from mor.shipments.records import ShipmentEvent, ShipmentMilestone, TrackingStatus
from mor.shipments.tracking import derive_return_window_end, derive_status


@dataclass(frozen=True, kw_only=True)
class _Misrouted:
    shipment_id: ShipmentId
    shipment_tracking_number: TrackingNumber | None
    carrier_event_id: CarrierEventId
    event_tracking_number: TrackingNumber | None


async def check_events_routed(conn: Connection) -> None:
    """Every `carrier_event_received` names an event the fake released for
    the label its shipment kept: never an extra label's, never another's."""
    async with conn.cursor(row_factory=class_row(_Misrouted)) as cur:
        await cur.execute(
            """
            SELECT s.id AS shipment_id,
                   s.tracking_number AS shipment_tracking_number,
                   o.payload->>'carrier_event_id' AS carrier_event_id,
                   e.tracking_number AS event_tracking_number
            FROM outbox o
            JOIN shipment s ON s.id = (o.payload->>'shipment_id')::uuid
            LEFT JOIN fake_vendor.carrier_track_event e
              ON e.id = o.payload->>'carrier_event_id'
            WHERE o.message_type = 'carrier_event_received'
              AND e.tracking_number IS DISTINCT FROM s.tracking_number
            ORDER BY o.seq
            """
        )
        misrouted = await cur.fetchall()
    assert misrouted == [], f"events on the wrong shipment: {misrouted}"


@dataclass(frozen=True)
class _Status:
    id: ShipmentId
    tracking_status: TrackingStatus


@dataclass(frozen=True, kw_only=True)
class _Tracked:
    id: ShipmentId
    tracking_status: TrackingStatus
    return_window_ends_at: datetime | None
    return_window_days: int


@dataclass(frozen=True, kw_only=True)
class _Recorded:
    shipment_id: ShipmentId
    carrier_event_id: CarrierEventId
    kind: ShipmentEventKind
    occurred_at: datetime
    received_at: datetime


async def check_statuses(conn: Connection) -> None:
    """Every shipment's status and return window are the ones its recorded
    events give, the window's length the one of its order's quote: two events
    applied at once without the lock would each leave the other out."""
    async with conn.cursor(row_factory=class_row(_Recorded)) as cur:
        await cur.execute(
            """
            SELECT shipment_id, carrier_event_id, kind, occurred_at, received_at
            FROM shipment_event ORDER BY shipment_id, carrier_event_id
            """
        )
        recorded = await cur.fetchall()
    async with conn.cursor(row_factory=class_row(_Tracked)) as cur:
        await cur.execute(
            """
            SELECT s.id, s.tracking_status, s.return_window_ends_at,
                   q.return_window_days
            FROM shipment s
            JOIN order_ o ON o.id = s.order_id
            JOIN quote q ON q.id = o.quote_id
            ORDER BY s.id, o.id, q.id
            """
        )
        shipments = await cur.fetchall()
    events: dict[ShipmentId, set[ShipmentEvent]] = {}
    for row in recorded:
        events.setdefault(row.shipment_id, set()).add(
            ShipmentEvent(
                carrier_event_id=row.carrier_event_id,
                kind=row.kind,
                occurred_at=row.occurred_at,
                received_at=row.received_at,
            )
        )
    for shipment in shipments:
        said = frozenset(events.get(shipment.id, set()))
        assert shipment.tracking_status == derive_status(said), (shipment, said)
        window_end = derive_return_window_end(said, shipment.return_window_days)
        assert shipment.return_window_ends_at == window_end, (shipment, said)


@dataclass(frozen=True, kw_only=True)
class _Reached:
    """A milestone fact, beside the row and the event it was written with."""

    shipment_id: ShipmentId
    message_type: str
    number: int
    milestone: ShipmentMilestone | None  # none: a fact without its row
    kind: ShipmentEventKind | None


async def check_milestones(conn: Connection) -> None:
    """Every milestone has one fact; numbers count from 1 with no gap;
    deliveries and withdrawals take turns; the event that brought a shipment
    to a milestone is one of its kind, or the withdrawal that uncovered it;
    and a shipment's status is the milestone it entered last."""
    async with conn.cursor(row_factory=class_row(_Reached)) as cur:
        await cur.execute(
            """
            SELECT s.id AS shipment_id, o.message_type::text AS message_type,
                   (o.payload->>'number')::int AS number, m.milestone, e.kind
            FROM outbox o
            JOIN shipment s ON s.id = (o.payload->>'shipment_id')::uuid
            LEFT JOIN shipment_milestone m
              ON m.shipment_id = s.id
             AND 'shipment_' || m.milestone::text = o.message_type::text
             AND m.number = (o.payload->>'number')::int
            LEFT JOIN shipment_event e
              ON e.shipment_id = s.id AND e.carrier_event_id = m.carrier_event_id
            WHERE o.actor_id = 'shipment_event_apply'
            ORDER BY o.seq, m.shipment_id, m.milestone, m.number,
                     e.shipment_id, e.carrier_event_id
            """
        )
        reached = await cur.fetchall()
    rows = await one_value(
        conn, "SELECT count(*)::int FROM shipment_milestone", {}, int
    )
    assert len(reached) == rows, f"{rows} milestones, {len(reached)} facts"
    paths: dict[ShipmentId, list[ShipmentMilestone]] = {}
    for fact in reached:
        assert fact.milestone is not None, f"a fact without its milestone: {fact}"
        path = paths.setdefault(fact.shipment_id, [])
        assert fact.number == path.count(fact.milestone) + 1, (fact, path)
        assert fact.kind is not None
        assert fact.kind in (fact.milestone.value, "delivery_withdrawn"), fact
        path.append(fact.milestone)
        ahead = path.count(ShipmentMilestone.DELIVERED) - path.count(
            ShipmentMilestone.DELIVERY_WITHDRAWN
        )
        assert ahead in (0, 1), f"deliveries and withdrawals out of turn: {path}"
    async with conn.cursor(row_factory=class_row(_Status)) as cur:
        await cur.execute("SELECT id, tracking_status FROM shipment ORDER BY id")
        shipments = await cur.fetchall()
    for shipment in shipments:
        path = paths.get(shipment.id, [])
        match shipment.tracking_status:
            case TrackingStatus.NONE:
                assert path == [], (shipment, path)
            case TrackingStatus.IN_TRANSIT:
                # Any milestone may lie behind it but an end that wins over
                # every scan.
                assert not path or path[-1] not in (
                    ShipmentMilestone.DELIVERED,
                    ShipmentMilestone.RETURNED,
                    ShipmentMilestone.LOST,
                ), (shipment, path)
            case (
                TrackingStatus.PICKED_UP
                | TrackingStatus.HELD_AT_CUSTOMS
                | TrackingStatus.DELIVERED
                | TrackingStatus.RETURNING
                | TrackingStatus.RETURNED
                | TrackingStatus.LOST
            ):
                assert path, f"no milestone for {shipment}"
                assert path[-1].value == shipment.tracking_status.value, (
                    shipment,
                    path,
                )


@dataclass(frozen=True, kw_only=True)
class _ReleasedEvent:
    shipment_id: ShipmentId
    tracking_status: TrackingStatus
    carrier_event_id: CarrierEventId
    code: str
    occurred_at: datetime
    received_at: datetime | None  # none: never recorded
    unasked: bool  # released when the polling was over: nobody asked for it


async def _check_released_statuses(
    conn: Connection, account_id: CarrierAccountId
) -> None:
    """Every event the fake released for a kept label is recorded, and the
    shipment's status is the one the fake's own rows give. Only when each was
    received comes from us: it counts for one the carrier dated ahead. What the
    carrier said once the polling was over changes no `returned`, and after the
    return window's close is nothing we act on."""
    async with conn.cursor(row_factory=class_row(_ReleasedEvent)) as cur:
        await cur.execute(
            """
            SELECT s.id AS shipment_id, s.tracking_status, e.id AS carrier_event_id,
                   e.code, e.occurred_at, r.received_at,
                   (s.polling_state = 'over'
                     AND (s.tracking_status = 'returned'
                          OR e.released_at >= (
                            SELECT max(d.handled_at) FROM outbox p
                            JOIN outbox_delivery d ON d.message_id = p.id
                            WHERE p.aggregate_id = s.id
                              AND p.message_type = 'shipment_poll_due'))) AS unasked
            FROM fake_vendor.carrier_track_event e
            JOIN shipment s ON s.tracking_number = e.tracking_number
            LEFT JOIN shipment_event r
              ON r.shipment_id = s.id AND r.carrier_event_id = e.id
            WHERE s.carrier_account_id = %(account_id)s
            ORDER BY e.seq
            """,
            {"account_id": account_id},
        )
        released = await cur.fetchall()
    events: dict[ShipmentId, set[ShipmentEvent]] = {}
    not_followed: set[ShipmentId] = set()
    for row in released:
        if row.received_at is None:
            assert row.unasked, f"never recorded: {row}"
            if row.tracking_status != TrackingStatus.RETURNED:
                not_followed.add(row.shipment_id)
        events.setdefault(row.shipment_id, set()).add(
            ShipmentEvent(
                carrier_event_id=row.carrier_event_id,
                kind=EVENT_KINDS[row.code],
                occurred_at=row.occurred_at,
                received_at=row.received_at or row.occurred_at,
            )
        )
    for row in released:
        if row.shipment_id in not_followed:
            continue
        derived = derive_status(frozenset(events[row.shipment_id]))
        assert row.tracking_status == derived, (row, events[row.shipment_id])


@dataclass(frozen=True)
class _Missing:
    carrier_event_id: CarrierEventId
    tracking_number: TrackingNumber


async def check_tracking_drained(
    conn: Connection, account_id: CarrierAccountId, mode: CarrierTrackingMode
) -> None:
    """For one carrier account: its labels are the fake's labels that carry
    the reference of one of its shipments (an extra label carries it too)."""
    async with conn.cursor(row_factory=class_row(_Missing)) as cur:
        await cur.execute(
            """
            SELECT e.id AS carrier_event_id, e.tracking_number
            FROM fake_vendor.carrier_track_event e
            JOIN shipment s ON s.tracking_number = e.tracking_number
            WHERE s.carrier_account_id = %(account_id)s
              AND NOT (s.polling_state = 'over'
                     AND (s.tracking_status = 'returned'
                          OR e.released_at >= (
                            SELECT max(d.handled_at) FROM outbox p
                            JOIN outbox_delivery d ON d.message_id = p.id
                            WHERE p.aggregate_id = s.id
                              AND p.message_type = 'shipment_poll_due')))
              AND NOT EXISTS (
                SELECT 1 FROM outbox o
                WHERE o.message_type = 'carrier_event_received'
                  AND o.payload->>'shipment_id' = s.id::text
                  AND o.payload->>'carrier_event_id' = e.id)
            ORDER BY e.seq
            """,
            {"account_id": account_id},
        )
        unreached = await cur.fetchall()
    assert unreached == [], f"kept labels' events never reached: {unreached}"
    await _check_released_statuses(conn, account_id)
    match mode:
        case CarrierTrackingMode.PUSH_FAT | CarrierTrackingMode.PUSH_THIN:
            async with conn.cursor(row_factory=class_row(_Missing)) as cur:
                await cur.execute(
                    """
                    SELECT e.id AS carrier_event_id, e.tracking_number
                    FROM fake_vendor.carrier_track_event e
                    JOIN fake_vendor.carrier_shipment c USING (tracking_number)
                    WHERE c.reference IN (
                      SELECT id::text FROM shipment
                      WHERE carrier_account_id = %(account)s)
                    AND NOT EXISTS (
                      SELECT 1 FROM shipment s
                      WHERE s.tracking_number = e.tracking_number)
                    AND NOT EXISTS (
                      SELECT 1 FROM carrier_event_unmatched u
                      WHERE u.account_id = %(account)s
                        AND u.carrier_event_id = e.id
                        AND u.tracking_number = e.tracking_number)
                    ORDER BY e.seq
                    """,
                    {"account": account_id},
                )
                lost = await cur.fetchall()
            assert lost == [], f"other labels' events neither kept nor sent on: {lost}"
        case CarrierTrackingMode.POLL:
            unmatched = await one_value(
                conn,
                "SELECT count(*)::int FROM carrier_event_unmatched"
                " WHERE account_id = %(account)s",
                {"account": account_id},
                int,
            )
            assert unmatched == 0, "a poll fetches only our own labels"


async def tracking_reached(conn: Connection, mode: CarrierTrackingMode) -> set[str]:
    """The tracking milestones a run reached before its final drain."""
    reached: set[str] = set()
    tracked = await one_value(
        conn,
        "SELECT count(*)::int FROM outbox WHERE message_type IN"
        " ('carrier_event_received', 'shipment_events_wanted')",
        {},
        int,
    )
    if tracked:
        reached.add(f"tracked by {mode.value}")
    matched = await one_value(
        conn,
        "SELECT count(*)::int FROM outbox WHERE actor_id = 'carrier_event_match'",
        {},
        int,
    )
    if matched:
        reached.add("an event before its label was ours, matched")
    # Both sides ran the match after both had committed: the same event (or
    # a thin notice's fetch) sent on twice.
    twice = await one_value(
        conn,
        """
        SELECT count(*)::int FROM (
          SELECT 1 FROM outbox WHERE actor_id = 'carrier_event_match'
          GROUP BY message_type, payload->>'shipment_id',
                   payload->>'carrier_event_id'
          HAVING count(*) > 1) twice
        """,
        {},
        int,
    )
    if twice:
        reached.add("matched by both sides")
    never_ours = await one_value(
        conn,
        """
        SELECT count(*)::int FROM carrier_event_unmatched u
        WHERE NOT EXISTS (
          SELECT 1 FROM shipment s WHERE s.tracking_number = u.tracking_number)
        """,
        {},
        int,
    )
    if never_ours:
        reached.add("an extra label's event kept unmatched")
    again = await one_value(
        conn,
        "SELECT count(*)::int FROM shipment_milestone"
        " WHERE milestone = 'delivered' AND number > 1",
        {},
        int,
    )
    if again:
        reached.add("delivered again after a withdrawal")
    return reached
