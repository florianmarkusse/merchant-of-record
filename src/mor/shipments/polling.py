"""Fetching a shipment's events by its tracking number
(docs/design-shipments.md §7):

    shipment_label_booked ─▶ shipment_tracking_start: on a `poll` account,
        the first shipment_poll_due
    shipment_poll_due      ┐
    shipment_events_wanted ┴▶ carrier_poll (effect): the page into the carrier
        inbox, decoded there as a webhook is; a poll also schedules the next,
        or ends the polling

    not_polled ─label booked─▶ polling ─┬─▶ over: returned, destroyed, or the return
                                  ▲     │         window closed, or a return was
                                  │     │         delivered, or no news for long
                                  │     │         of a label nobody has to use
                                  │     └─▶ stopped: no news for long
                                  └── a person polls again ◀┘

A person's correction starts it again from either end (mor.shipments.corrections),
and so does a return opened again (mor.returns.requests).

A shipment has one poll due at a time, the one with its `poll_number`, so a
fact met again starts no second chain, nor does a return opened again while a poll
was due or its page on the way. Time only starts a poll: whether there
is another is decided under the shipment's lock, after a page was read. A
fetch only reads at the carrier, so one repeated after a crash needs no
request row and no guard: it stores the same bytes.
"""

import random
from dataclasses import dataclass
from datetime import datetime, timedelta

import httpx2
from messaging_kit.outcome import (
    Applied,
    ConsumerOutcome,
    Done,
    NoCall,
    RetryLater,
    Stale,
)

from mor.audit import Actor, ActorKind
from mor.carriers import registry
from mor.carriers.accounts import read_carrier_account
from mor.carriers.port import FetchResult, Page
from mor.carriers.records import CarrierAccount, CarrierTrackingMode
from mor.config import Environment
from mor.db.connect import Connection
from mor.ids import ActorId, CarrierEventId, ShipmentId, TrackingNumber
from mor.messaging.facts import ShipmentEventsWantedV1, ShipmentPollDueV1
from mor.messaging.store import append_fact
from mor.shipments.inbound import store_inbox
from mor.shipments.records import (
    BookingState,
    LockedShipment,
    OfReturn,
    PollingState,
    ShipmentEvent,
    TrackingStatus,
    label_of,
)
from mor.shipments.store import (
    count_poll,
    end_polls,
    lock_shipment,
    shipment_events,
    start_polls,
)
from mor.vendor_failures import OutcomeUnknown, Unavailable, UndecodableBody


POLLER = Actor(ActorKind.SYSTEM, ActorId("carrier_poll"))

# Without news for so long, a parcel is polled less often, and in the end no
# more. Up to `SLOWER_AFTER` the account's own interval holds, which no later
# one is shorter than.
SLOWER_AFTER = timedelta(days=3)
SLOWER = timedelta(hours=12)
SLOWEST_AFTER = timedelta(days=14)
SLOWEST = timedelta(days=1)
STOPPED_AFTER = timedelta(days=45)


@dataclass(frozen=True)
class PollAt:
    moment: datetime


@dataclass(frozen=True)
class PollingOver:
    """Nothing the carrier may still say changes anything."""


@dataclass(frozen=True)
class PollingStopped:
    """No news for so long that a person looks into it."""


# The parcel goes nowhere from here, so its carrier has no more to say.
JOURNEY_ENDED = (TrackingStatus.RETURNED, TrackingStatus.DESTROYED)


def journey_ended(status: TrackingStatus, of_return: bool) -> bool:
    """A return's delivery ends it too: it opens no window to be watched."""
    if of_return and status == TrackingStatus.DELIVERED:
        return True
    return status in JOURNEY_ENDED


type NextPoll = PollAt | PollingOver | PollingStopped


@dataclass(frozen=True, kw_only=True)
class Polled:
    """What a poll knows once it has read the carrier's page."""

    status: TrackingStatus
    return_window_ends_at: datetime | None
    last_news_at: datetime  # when the latest event came, or polling started
    has_news: bool  # the page holds an event not recorded yet
    cancelled: bool  # the label, so that no news is what it should bring
    of_return: bool  # whose buyer may never send it: no news is no worry either
    interval: timedelta  # the account's


def next_poll(polled: Polled, now: datetime) -> NextPoll:
    """When to poll again, if ever. News just read is not in the status yet,
    so the next poll follows soon and decides with it. A standing delivery is
    polled until its return window closes, with one last look at the close: a
    withdrawal not seen by then would release the merchant's money."""
    if journey_ended(polled.status, polled.of_return):
        return PollingOver()
    if polled.has_news:
        return PollAt(now + polled.interval)
    quiet = now - polled.last_news_at
    if quiet < SLOWER_AFTER:
        wait = polled.interval
    elif quiet < SLOWEST_AFTER:
        wait = max(polled.interval, SLOWER)
    else:
        wait = max(polled.interval, SLOWEST)
    closes_at = polled.return_window_ends_at
    if closes_at is not None:
        if closes_at <= now:
            return PollingOver()
        return PollAt(min(now + wait, closes_at))
    if quiet >= STOPPED_AFTER:
        unused = polled.cancelled or polled.of_return
        if unused and polled.status == TrackingStatus.NONE:
            return PollingOver()
        return PollingStopped()
    return PollAt(now + wait)


async def _account(conn: Connection, shipment: LockedShipment) -> CarrierAccount:
    """A labelled shipment has an account (`shipment`'s CHECK)."""
    assert shipment.carrier_account_id is not None
    account = await read_carrier_account(conn, shipment.carrier_account_id)
    assert account is not None  # the shipment's foreign key
    return account


async def start_tracking(
    conn: Connection, shipment: LockedShipment, now: datetime, rng: random.Random
) -> ConsumerOutcome:
    """Consumer `shipment_tracking_start`: the first poll, now, once per
    shipment. A carrier that pushes is waited for."""
    if shipment.polling_state != PollingState.NOT_POLLED:
        return Stale()
    account = await _account(conn, shipment)
    match account.tracking_mode:
        case CarrierTrackingMode.PUSH_FAT | CarrierTrackingMode.PUSH_THIN:
            return Stale()
        case CarrierTrackingMode.POLL:
            pass
    await _poll_now(conn, shipment, POLLER, now, rng)
    return Applied()


@dataclass(frozen=True)
class PolledAgain:
    """The shipment is polled from now on, as if just booked."""


@dataclass(frozen=True)
class PollingNotStopped:
    """It is polled already, or has no poll to start again."""


async def _poll_now(
    conn: Connection,
    shipment: LockedShipment,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> None:
    number = await start_polls(conn, shipment, now)
    fact = ShipmentPollDueV1(shipment_id=shipment.id, number=number)
    await append_fact(conn, fact, actor, now, rng)


async def poll_again(
    conn: Connection,
    shipment_id: ShipmentId,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> PolledAgain | PollingNotStopped:
    """A person starts the polling of a stopped shipment again. Never
    commits."""
    shipment = await lock_shipment(conn, shipment_id)
    match shipment.polling_state:
        case PollingState.STOPPED:
            pass
        case PollingState.NOT_POLLED | PollingState.POLLING | PollingState.OVER:
            return PollingNotStopped()
    await _poll_now(conn, shipment, actor, now, rng)
    return PolledAgain()


def polled_after_correction(state: PollingState) -> bool:
    """Whether a correction has the carrier asked at once. A shipment polled no
    more may have a reason to be again, or, `stopped`, one to be `over`: the
    poll finds out. One still polled has its next poll coming."""
    match state:
        case PollingState.OVER | PollingState.STOPPED:
            return True
        case PollingState.NOT_POLLED | PollingState.POLLING:
            return False


async def poll_from_now(
    conn: Connection,
    shipment: LockedShipment,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> None:
    """As if its label was just booked, whether its polling had ended or not. One
    whose carrier pushes is waited for."""
    if shipment.polling_state != PollingState.NOT_POLLED:
        await _poll_now(conn, shipment, actor, now, rng)


async def poll_after_correction(
    conn: Connection,
    shipment: LockedShipment,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> None:
    if polled_after_correction(shipment.polling_state):
        await _poll_now(conn, shipment, actor, now, rng)


# --- carrier_poll -------------------------------------------------------------


# The consumer gets either fact; only a poll schedules the next.
type FetchWanted = ShipmentPollDueV1 | ShipmentEventsWantedV1


@dataclass(frozen=True)
class FetchCall:
    account: CarrierAccount
    tracking_number: TrackingNumber


def _due(shipment: LockedShipment, poll: ShipmentPollDueV1) -> bool:
    return (
        shipment.polling_state == PollingState.POLLING
        and shipment.poll_number == poll.number
    )


async def prepare_poll(
    conn: Connection, wanted: FetchWanted, now: datetime, rng: random.Random
) -> NoCall | FetchCall:
    """Under the shipment's lock: is a fetch still wanted? What a thin
    webhook announced always is, whatever the status."""
    shipment = await lock_shipment(conn, wanted.shipment_id)
    # Both facts are about the shipment's own label, which stays its own.
    tracking_number = label_of(shipment)
    assert tracking_number is not None, shipment.id
    match wanted:
        case ShipmentPollDueV1():
            if not _due(shipment, wanted):
                return NoCall(Stale())
            of_return = isinstance(shipment.journey, OfReturn)
            if journey_ended(shipment.tracking_status, of_return):
                await end_polls(conn, shipment, PollingState.OVER, now)
                return NoCall(Applied())
        case ShipmentEventsWantedV1():
            pass
    return FetchCall(await _account(conn, shipment), tracking_number)


async def fetch_page(
    http: httpx2.AsyncClient, environment: Environment, call: FetchCall
) -> FetchResult:
    return await registry.fetch_events(
        http, environment, call.account, call.tracking_number
    )


def _has_news(call: FetchCall, page: Page, recorded: list[ShipmentEvent]) -> bool:
    """Whether the page holds an event of the label not recorded yet. By the
    events, not the bytes: a page may carry the time it was made. One we cannot
    read brings none; its decoding fails where a person sees it."""
    events = registry.decode_events(call.account, page.body)
    if isinstance(events, UndecodableBody):
        return False
    known: set[CarrierEventId] = set()
    for event in recorded:
        known.add(event.carrier_event_id)
    for event in events:
        if (
            event.tracking_number == call.tracking_number
            and event.carrier_event_id not in known
        ):
            return True
    return False


async def complete_poll(
    conn: Connection,
    wanted: FetchWanted,
    call: FetchCall,
    result: FetchResult,
    now: datetime,
    rng: random.Random,
) -> Done | RetryLater:
    """The page stored, and after a poll the next one scheduled or the polling
    ended. A failed fetch is tried again and says nothing about the parcel, so
    only an answered one ends the polling."""
    shipment = await lock_shipment(conn, wanted.shipment_id)
    match result:
        case Page():
            page = result
        case Unavailable(detail=detail) | OutcomeUnknown(detail=detail):
            return RetryLater(f"poll: {detail}")
    await store_inbox(
        conn, call.account.id, CarrierTrackingMode.POLL, page.body, now, rng
    )
    match wanted:
        case ShipmentEventsWantedV1():
            return Done(Applied())
        case ShipmentPollDueV1():
            pass
    if not _due(shipment, wanted):
        # Its return was opened again while the carrier answered: asked anew since, by a
        # poll that schedules the next.
        return Done(Applied())
    assert shipment.polling_since is not None  # `shipment`'s CHECK
    recorded = await shipment_events(conn, shipment.id)
    last_news_at = shipment.polling_since
    for event in recorded:
        last_news_at = max(last_news_at, event.received_at)
    polled = Polled(
        status=shipment.tracking_status,
        return_window_ends_at=shipment.return_window_ends_at,
        last_news_at=last_news_at,
        has_news=_has_news(call, page, recorded),
        cancelled=shipment.booking_state == BookingState.CANCELLED,
        of_return=isinstance(shipment.journey, OfReturn),
        interval=call.account.poll_interval,
    )
    following = next_poll(polled, now)
    match following:
        case PollAt(moment=moment):
            number = await count_poll(conn, shipment)
            fact = ShipmentPollDueV1(shipment_id=shipment.id, number=number)
            await append_fact(conn, fact, POLLER, now, rng, deliver_at=moment)
        case PollingOver():
            await end_polls(conn, shipment, PollingState.OVER, now)
        case PollingStopped():
            await end_polls(conn, shipment, PollingState.STOPPED, now)
    return Done(Applied())
