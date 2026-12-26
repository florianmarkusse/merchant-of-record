"""`derive_status` (docs/design-shipments.md §7): the status depends on the set
of events alone, and on their order as the carrier dates them."""

import itertools
from datetime import datetime, timedelta

import pytest
from hypothesis import given, strategies

from mor.carriers.dev_client import EVENT_KINDS
from mor.carriers.port import ShipmentEventKind
from mor.dev_vendors.carrier import SCRIPTS, Script
from mor.ids import CarrierEventId, CorrectionNumber
from mor.shipments.polling import (
    PollAt,
    Polled,
    PollingOver,
    PollingStopped,
    next_poll,
)
from mor.shipments.records import (
    CarrierTarget,
    Change,
    Correction,
    CountAgain,
    Disregard,
    ShipmentEvent,
    ShipmentMilestone,
    State,
    StatedTarget,
    TrackingStatus,
)
from mor.shipments.tracking import (
    counted_at,
    derive_return_window_end,
    derive_status,
    events_in_force,
    milestones_reached,
)
from tests.payments.support import ACTOR
from tests.run_clock import RUN_START


KIND = ShipmentEventKind
STATUS = TrackingStatus
MILESTONE = ShipmentMilestone
HOUR = timedelta(hours=1)
LATER = RUN_START + timedelta(days=30)  # after every event below occurred


def _event(
    number: int,
    kind: ShipmentEventKind,
    occurred_at: datetime,
    received_at: datetime = LATER,
) -> ShipmentEvent:
    return ShipmentEvent(
        carrier_event_id=CarrierEventId(f"TE-{number}"),
        kind=kind,
        occurred_at=occurred_at,
        received_at=received_at,
    )


def _hourly(kinds: list[ShipmentEventKind]) -> list[ShipmentEvent]:
    events: list[ShipmentEvent] = []
    for number, kind in enumerate(kinds):
        events.append(_event(number, kind, RUN_START + HOUR * number))
    return events


# Few moments, so that many events share one.
EVENTS = strategies.lists(
    strategies.builds(
        _event,
        number=strategies.integers(0, 5),
        kind=strategies.sampled_from(KIND),
        occurred_at=strategies.integers(0, 3).map(lambda n: RUN_START + HOUR * n),
        received_at=strategies.integers(0, 3).map(lambda n: RUN_START + HOUR * n),
    ),
    max_size=8,
)


@given(events=EVENTS, data=strategies.data())
def test_any_order_and_repetition_gives_one_status(
    events: list[ShipmentEvent], data: strategies.DataObject
) -> None:
    again = data.draw(strategies.permutations(events + events[:3]))
    assert derive_status(frozenset(again)) == derive_status(frozenset(events))
    assert derive_return_window_end(frozenset(again), 14) == derive_return_window_end(
        frozenset(events), 14
    )


@given(events=EVENTS)
def test_a_return_window_is_open_only_from_a_delivery_that_stands(
    events: list[ShipmentEvent],
) -> None:
    ends_at = derive_return_window_end(frozenset(events), 14)
    match derive_status(frozenset(events)):
        case STATUS.DELIVERED:
            assert ends_at is not None
        case STATUS.RETURNED | STATUS.DESTROYED:
            pass  # delivered first, or never
        case (
            STATUS.NONE
            | STATUS.PICKED_UP
            | STATUS.IN_TRANSIT
            | STATUS.HELD_AT_CUSTOMS
            | STATUS.RETURNING
            | STATUS.LOST
        ):
            assert ends_at is None
    if ends_at is not None:
        delivered: list[datetime] = []
        for event in events:
            if event.kind == KIND.DELIVERED:
                delivered.append(counted_at(event))
        assert ends_at == max(delivered) + timedelta(days=15)


@given(events=EVENTS)
def test_an_unknown_code_never_moves_a_status(events: list[ShipmentEvent]) -> None:
    known: list[ShipmentEvent] = []
    for event in events:
        if event.kind != KIND.OTHER:
            known.append(event)
    assert derive_status(frozenset(events)) == derive_status(frozenset(known))


@given(events=EVENTS)
def test_an_event_never_counts_from_after_its_receipt(
    events: list[ShipmentEvent],
) -> None:
    for event in events:
        assert counted_at(event) <= event.received_at


@given(
    kinds=strategies.lists(strategies.sampled_from(KIND), max_size=8),
    hours=strategies.integers(0, 14),
)
def test_a_page_whose_dates_are_all_hours_ahead_gives_the_same_status(
    kinds: list[ShipmentEventKind], hours: int
) -> None:
    """The mistake to expect, a time zone misread: every event counts from the
    page's receipt, and the carrier's own dates still order them."""
    received_at = RUN_START + HOUR * len(kinds)
    right: list[ShipmentEvent] = []
    ahead: list[ShipmentEvent] = []
    for event in _hourly(kinds):
        number = len(right)
        right.append(_event(number, event.kind, event.occurred_at, received_at))
        ahead.append(
            _event(number, event.kind, event.occurred_at + HOUR * hours, received_at)
        )
    assert derive_status(frozenset(ahead)) == derive_status(frozenset(right))


@pytest.mark.parametrize(
    ("script", "statuses"),
    [
        (
            "delivered",
            [
                STATUS.PICKED_UP,
                STATUS.IN_TRANSIT,
                STATUS.HELD_AT_CUSTOMS,
                STATUS.IN_TRANSIT,
                STATUS.IN_TRANSIT,
                STATUS.DELIVERED,
            ],
        ),
        ("lost", [STATUS.PICKED_UP, STATUS.IN_TRANSIT, STATUS.LOST]),
        (
            "found",
            [STATUS.PICKED_UP, STATUS.IN_TRANSIT, STATUS.LOST, STATUS.DELIVERED],
        ),
        (
            "destroyed",
            [
                STATUS.PICKED_UP,
                STATUS.IN_TRANSIT,
                STATUS.IN_TRANSIT,
                STATUS.DESTROYED,
            ],
        ),
        (
            "return",
            [
                STATUS.PICKED_UP,
                STATUS.IN_TRANSIT,
                STATUS.HELD_AT_CUSTOMS,
                STATUS.RETURNING,
                STATUS.RETURNED,
            ],
        ),
        (
            "withdrawn",
            [
                STATUS.PICKED_UP,
                STATUS.IN_TRANSIT,
                STATUS.DELIVERED,
                STATUS.IN_TRANSIT,
                STATUS.IN_TRANSIT,
                STATUS.DELIVERED,
            ],
        ),
    ],
)
def test_a_script_goes_through_its_statuses(
    script: Script, statuses: list[TrackingStatus]
) -> None:
    kinds: list[ShipmentEventKind] = []
    for code in SCRIPTS[script]:
        kinds.append(EVENT_KINDS[code])
    events = _hourly(kinds)
    seen: list[TrackingStatus] = []
    for count in range(1, len(events) + 1):
        seen.append(derive_status(frozenset(events[:count])))
    assert seen == statuses


@pytest.mark.parametrize(
    ("kinds", "status"),
    [
        ([], STATUS.NONE),
        ([KIND.OTHER], STATUS.NONE),
        # A second hold after a release.
        (
            [KIND.HELD_AT_CUSTOMS, KIND.CUSTOMS_RELEASED, KIND.HELD_AT_CUSTOMS],
            STATUS.HELD_AT_CUSTOMS,
        ),
        # A stray scan after the end.
        ([KIND.DELIVERED, KIND.IN_TRANSIT], STATUS.DELIVERED),
        ([KIND.RETURNED, KIND.IN_TRANSIT], STATUS.RETURNED),
        # A lost parcel turned up.
        ([KIND.LOST, KIND.IN_TRANSIT, KIND.DELIVERED], STATUS.DELIVERED),
        # Sent back after a delivery nobody corrected.
        ([KIND.DELIVERED, KIND.RETURNING], STATUS.DELIVERED),
        ([KIND.DELIVERED, KIND.RETURNING, KIND.RETURNED], STATUS.RETURNED),
        ([KIND.LOST, KIND.DELIVERED, KIND.DELIVERY_WITHDRAWN], STATUS.LOST),
        # What the carrier destroyed is not with its buyer, whatever was scanned.
        ([KIND.DELIVERED, KIND.DESTROYED], STATUS.DESTROYED),
        ([KIND.DESTROYED, KIND.DELIVERED], STATUS.DESTROYED),
        ([KIND.LOST, KIND.DESTROYED], STATUS.DESTROYED),
        ([KIND.DESTROYED, KIND.RETURNED], STATUS.RETURNED),
    ],
)
def test_the_end_of_a_journey_wins_and_else_the_latest_event(
    kinds: list[ShipmentEventKind], status: TrackingStatus
) -> None:
    assert derive_status(frozenset(_hourly(kinds))) == status


def test_a_withdrawal_dated_with_its_delivery_voids_it() -> None:
    delivered = _event(1, KIND.DELIVERED, RUN_START)
    withdrawn = _event(2, KIND.DELIVERY_WITHDRAWN, RUN_START)
    assert derive_status(frozenset({delivered, withdrawn})) == STATUS.IN_TRANSIT


def test_scans_of_one_moment_go_by_how_far_along_the_parcel_was() -> None:
    along = [
        KIND.PICKED_UP,
        KIND.IN_TRANSIT,
        KIND.HELD_AT_CUSTOMS,
        KIND.CUSTOMS_RELEASED,
        KIND.RETURNING,
    ]
    for earlier, later in itertools.pairwise(along):
        both = frozenset({_event(2, earlier, RUN_START), _event(1, later, RUN_START)})
        alone = frozenset({_event(1, later, RUN_START)})
        assert derive_status(both) == derive_status(alone)


def test_an_event_dated_ahead_gives_way_to_one_received_after_it() -> None:
    held = _event(1, KIND.HELD_AT_CUSTOMS, RUN_START + 8 * HOUR, RUN_START)
    released = _event(2, KIND.CUSTOMS_RELEASED, RUN_START + HOUR, RUN_START + 2 * HOUR)
    assert derive_status(frozenset({held, released})) == STATUS.IN_TRANSIT


def _milestones(events: list[ShipmentEvent]) -> list[ShipmentMilestone]:
    """What the events reach, applied one by one in this order."""
    reached: list[ShipmentMilestone] = []
    status = STATUS.NONE
    for count in range(1, len(events) + 1):
        after = derive_status(frozenset(events[:count]))
        reached.extend(milestones_reached(status, after))
        status = after
    return reached


@given(events=EVENTS)
def test_deliveries_and_withdrawals_take_turns_whatever_the_order(
    events: list[ShipmentEvent],
) -> None:
    """So a consumer hears of every delivery that stands and of every one that
    no longer does. After a delivery only a return ends without a withdrawal."""
    delivered = False
    for milestone in _milestones(events):
        if milestone == MILESTONE.DELIVERED:
            assert not delivered
            delivered = True
        if milestone == MILESTONE.DELIVERY_WITHDRAWN:
            assert delivered
            delivered = False
    status = derive_status(frozenset(events))
    if status != STATUS.RETURNED:
        assert delivered == (status == STATUS.DELIVERED)


@pytest.mark.parametrize(
    ("kinds", "milestones"),
    [
        ([KIND.IN_TRANSIT, KIND.OTHER], []),
        (
            [KIND.HELD_AT_CUSTOMS, KIND.CUSTOMS_RELEASED, KIND.HELD_AT_CUSTOMS],
            [MILESTONE.HELD_AT_CUSTOMS, MILESTONE.HELD_AT_CUSTOMS],
        ),
        (
            [KIND.DELIVERED, KIND.DELIVERY_WITHDRAWN, KIND.DELIVERED],
            [MILESTONE.DELIVERED, MILESTONE.DELIVERY_WITHDRAWN, MILESTONE.DELIVERED],
        ),
        # Lost again once the delivery that ended it is withdrawn.
        (
            [KIND.LOST, KIND.DELIVERED, KIND.DELIVERY_WITHDRAWN],
            [
                MILESTONE.LOST,
                MILESTONE.DELIVERED,
                MILESTONE.DELIVERY_WITHDRAWN,
                MILESTONE.LOST,
            ],
        ),
        # The parcel was delivered, then came back: nothing is withdrawn.
        (
            [KIND.DELIVERED, KIND.RETURNED, KIND.DELIVERY_WITHDRAWN],
            [MILESTONE.DELIVERED, MILESTONE.RETURNED],
        ),
        # The merchant's money is held again.
        (
            [KIND.DELIVERED, KIND.DESTROYED],
            [MILESTONE.DELIVERED, MILESTONE.DELIVERY_WITHDRAWN, MILESTONE.DESTROYED],
        ),
        # A withdrawal with no delivery to withdraw.
        ([KIND.PICKED_UP, KIND.DELIVERY_WITHDRAWN], [MILESTONE.PICKED_UP]),
    ],
)
def test_each_change_of_the_status_reaches_its_milestones(
    kinds: list[ShipmentEventKind], milestones: list[ShipmentMilestone]
) -> None:
    assert _milestones(_hourly(kinds)) == milestones


def test_a_withdrawal_that_comes_after_the_next_delivery_reaches_nothing() -> None:
    first, withdrawn, second = _hourly(
        [KIND.DELIVERED, KIND.DELIVERY_WITHDRAWN, KIND.DELIVERED]
    )
    assert _milestones([first, second, withdrawn]) == [MILESTONE.DELIVERED]


def test_a_scan_that_comes_late_reaches_nothing() -> None:
    picked_up, delivered = _hourly([KIND.PICKED_UP, KIND.DELIVERED])
    assert _milestones([delivered, picked_up]) == [MILESTONE.DELIVERED]


@given(
    interval=strategies.integers(1, 72).map(lambda hours: HOUR * hours),
    window=strategies.none() | strategies.integers(1, 100 * 24),
)
def test_the_polls_of_a_silent_parcel_come_to_an_end(
    interval: timedelta, window: int | None
) -> None:
    """However long the account's interval: each poll is later than the one
    before, and the last is at the return window's close, or, without one, once
    45 days passed."""
    closes_at = None if window is None else RUN_START + HOUR * window
    now = RUN_START
    while True:
        following = next_poll(
            Polled(
                status=STATUS.IN_TRANSIT if closes_at is None else STATUS.DELIVERED,
                return_window_ends_at=closes_at,
                last_news_at=RUN_START,
                has_news=False,
                cancelled=False,
                of_return=False,
                interval=interval,
            ),
            now,
        )
        match following:
            case PollAt(moment=moment):
                assert now < moment <= now + max(interval, timedelta(days=1))
                now = moment
            case PollingOver():
                assert now == closes_at
                return
            case PollingStopped():
                assert closes_at is None
                quiet = timedelta(days=45)
                assert (
                    quiet <= now - RUN_START < quiet + max(interval, timedelta(days=1))
                )
                return


# --- which events are in force ------------------------------------------------

RECORDED = (
    ShipmentEvent(
        carrier_event_id=CarrierEventId("TE-1"),
        kind=KIND.PICKED_UP,
        occurred_at=RUN_START,
        received_at=RUN_START,
    ),
    ShipmentEvent(
        carrier_event_id=CarrierEventId("TE-2"),
        kind=KIND.DELIVERED,
        occurred_at=RUN_START + timedelta(hours=1),
        received_at=RUN_START + timedelta(hours=1),
    ),
)


def _corrected(changes: list[Change]) -> list[Correction]:
    corrections: list[Correction] = []
    for change in changes:
        corrections.append(
            Correction(
                number=CorrectionNumber(len(corrections) + 1),
                change=change,
                reason="made up",
                actor=ACTOR,
                created_at=RUN_START + timedelta(hours=2),
            )
        )
    return corrections


DELIVERY = CarrierTarget(CarrierEventId("TE-2"))
RETURN = State(KIND.RETURNED, RUN_START + timedelta(hours=2))


@pytest.mark.parametrize(
    ("changes", "status"),
    [
        ([], TrackingStatus.DELIVERED),
        ([Disregard(DELIVERY)], TrackingStatus.PICKED_UP),
        ([Disregard(DELIVERY), CountAgain(DELIVERY)], TrackingStatus.DELIVERED),
        ([RETURN], TrackingStatus.RETURNED),
        (
            [RETURN, Disregard(StatedTarget(CorrectionNumber(1)))],
            TrackingStatus.DELIVERED,
        ),
    ],
)
def test_the_status_follows_the_events_in_force(
    changes: list[Change], status: TrackingStatus
) -> None:
    assert derive_status(events_in_force(RECORDED, _corrected(changes))) == status


@given(turns=strategies.lists(strategies.sampled_from(("TE-1", "TE-2")), max_size=6))
def test_an_event_counts_as_its_last_correction_says(turns: list[str]) -> None:
    """Each turn disregards the event if it counts, else counts it again."""
    changes: list[Change] = []
    counted = {"TE-1", "TE-2"}
    for turn in turns:
        target = CarrierTarget(CarrierEventId(turn))
        if turn in counted:
            counted.remove(turn)
            changes.append(Disregard(target))
        else:
            counted.add(turn)
            changes.append(CountAgain(target))
    in_force: set[ShipmentEvent] = set()
    for event in RECORDED:
        if event.carrier_event_id in counted:
            in_force.add(event)
    assert events_in_force(RECORDED, _corrected(changes)) == in_force
