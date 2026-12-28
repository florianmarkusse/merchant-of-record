"""Shipments with tracking under real concurrency (docs/design-architecture.md
§10, layer 3): what the serial shipment fuzzer cannot show, such as a
missing lock, a match reading rows it does not lock, or a webhook landing
inside a worker's step.

A run starts with four quoted sessions of one shop over two carriers,
each with its own account: two of the three duplicate guards and two of
the three tracking modes, drawn from the seed, and a buyer in four whose
address the carrier refuses. Then up to eight workers, a monitor and the driver
run at once. The driver's actions, drawn from the seed: a buyer pays (or
presses pay again); the PSP releases a payment; the carrier releases a
label's next events, the rest, or a later step out of turn, pushed once,
twice or badly signed, in some runs dated hours ahead; failed pushes
redelivered; a carrier fault scripted; the next
connection refused; the next worker to call out dies; a local step crashes
before its commit; a handled fact met again by its consumer, or a due event met
by two tasks, beside the workers; a label booked met by two tasks, each about to
start its polling; a person books a stuck shipment again, or corrects
what a carrier said, shown first and confirmed a turn later; a changed rule run
again over every shipment, one of them misread before; the clock moves. In one run
in two, orders are cancelled (cancel_actions.py), mostly beside their booking or right
after a scan the workers are about to take in, a person asks a carrier that has no
call for it, and units were refunded before. A person refunds an order whose parcel
never arrived, at times beside the event that says it turned up after all.

The monitor checks, one snapshot at a time, the payment rules
(payment_checks.py), the label rules per account (label_checks.py), the
tracking rule (tracking_checks.py), the polling rules (polling_checks.py), the rules
of a cancellation (cancel_checks.py) and
that the rule run again changes nothing (rule_run_actions.py).
After the driver, faults off: every
buyer pays (one whose quote lapsed is refused) and every payment is
released; drained; every stuck shipment
booked again and drained; then hours to weeks pass while the carriers go on, a
person polling the stopped shipments again; failed pushes redelivered, every
stopped shipment polled again; drained; and months without news. Then the
fuzzer's drained checks, per account, and
no delivery raised (a deadlock, a serialization failure or an unexpected
unique violation raises) and no advisory lock held.
"""

import asyncio
import random
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Literal

import httpx2
import psycopg
from fuzz_check import parallel_run, postgresql_scheduler, rounds, scheduler
from hypothesis import Phase, example, given, settings, strategies
from postgresql_kit.connection import transaction
from postgresql_kit.rows import fetch_all, one_value

from mor.carriers.accounts import create_carrier_account
from mor.carriers.records import CarrierProvider, CarrierTrackingMode, PriceExpiry
from mor.checkout import addresses
from mor.db.connect import Connection, connect
from mor.ids import (
    CarrierAccountId,
    CarrierCode,
    ServiceCode,
    ShipmentId,
)
from mor.messaging.guard import DuplicateGuard
from mor.messaging.routing import ConsumerName
from mor.messaging.worker import drain_once
from mor.provider_accounts import ProviderAccountKind
from mor.psp.port import CaptureMode, StatusMode
from mor.seed import carrier_flavour
from mor.shipments.cancelling import OnItsWay
from mor.shipments.corrections import (
    STATABLE,
    Corrected,
    NotCorrectable,
    Outcome,
    correct,
    preview_correction,
    shown_as,
)
from mor.shipments.flow import book_again
from mor.shipments.polling import poll_again
from mor.shipments.records import BookingState, Change, State
from mor.shipments.rule_run import Unchanged, record_run, run_rule
from mor.shipments.store import labelled_shipments, lock_shipment, read_shipment
from tests.budget import Profile, examples
from tests.concurrent.actions import (
    a_due_fact_is_met_twice,
    a_fact_is_met_again,
    a_local_step_crashes,
    all_paid,
    press_pay,
    release_payment,
    run_all_but,
    the_psp_releases_a_payment,
    waiting_payments,
)
from tests.concurrent.run import (
    Run,
    answered,
    drain,
    move_clock,
    new_run,
    open_ours,
    run_concurrently,
    stream,
    until_quiet,
)
from tests.flow import reach
from tests.flow.cancel_actions import (
    ASKERS,
    EARLIER,
    Cancellable,
    ask,
    ask_the_carrier,
    cancel_mode_of,
    left_to_people,
    not_asked,
    refund_before,
    silent_labels,
)
from tests.flow.cancel_checks import (
    CANCEL_REACHED,
    cancels_reached,
    check_cancellations,
    check_cancelled_drained,
)
from tests.flow.correction_actions import (
    CORRECTION_REACHED,
    HOW_CORRECTED,
    Correctable,
    HowCorrected,
    check_outcome,
    correctable,
    reached_by,
    turns,
    undoing,
)
from tests.flow.fake_labels import FakeLabel, live_labels, unreleased
from tests.flow.label_checks import check_every_booking_ended, check_labels
from tests.flow.payment_checks import (
    check_drained,
    check_every_action,
    check_every_moment,
)
from tests.flow.polling_checks import (
    PASSING,
    POLL_INTERVAL,
    check_polling,
    check_polling_ended,
    polling_reached,
    stopped,
)
from tests.flow.refund_checks import check_refunds, check_refunds_ended
from tests.flow.rule_run_actions import (
    KINDS,
    MISDATED,
    RULE_RUN_REACHED,
    check_put_right,
    check_rule_unchanged,
    misreadings,
)
from tests.flow.tracking_checks import (
    check_events_routed,
    check_milestones,
    check_statuses,
    check_tracking_drained,
    tracking_reached,
)
from tests.flow.undelivered_actions import (
    REASONS,
    UNDELIVERED_REACHED,
    check_undelivered,
    check_undelivered_drained,
    confirm,
    turned_up,
    undelivered_orders,
)
from tests.helpers import (
    ENV,
    KEYS,
    TEST_URL,
    VENDOR_TIMEOUT,
    RefusingTransport,
    carrier_faults_off,
    empty_tables,
    wire,
)
from tests.payments.support import (
    ACTOR,
    SG_ADDRESS,
    SGD_PRICE,
    QuotedSession,
    Wiring,
    make_shop,
    quoted_session,
)
from tests.quote.fixtures import quote_market
from tests.run_clock import RUN_START, check_moments


SESSIONS = 4
# How many of them one run takes, at least and at most.
LEAST_ACTIONS = 20
MOST_ACTIONS = 40
# The seeds the replay test runs twice; 1 pauses a task at a lock.
REPLAYED = (0, 1)
# How often the driver looks for a label that is not ours before it gives up.
LABEL_LOOKS = 30
WEBHOOK_SECRET = "whsec-carrier-concurrent"
# What happens to a parcel, by its buyer's first address line.
ADDRESS_LINES = (
    "1 Example Road",
    "WITHDRAW 1 Example Road",
    "RETURN 1 Example Road",
    "LOST 1 Example Road",
    "FOUND 1 Example Road",
    "DESTROY 1 Example Road",
)
REFUSED_LINE = "REFUSE 1 Example Road"
# The quote set's two services, each carried by a carrier of its own.
CARRIERS = (
    (CarrierCode("carrier"), ServiceCode("exp")),
    (CarrierCode("carrier_b"), ServiceCode("eco")),
)
SERVICES = (
    "exp,carrier,Express,VN,express,yes,5000,0.5,30,verified,,,,,,\n"
    "eco,carrier_b,Economy,VN,economy,no,5000,0.5,2,verified,,,,,,\n"
)
FAULTS = (
    ("book", "fail_500"),
    ("book", "fail_500_after_work"),
    ("book", "timeout_after_work"),
    ("find", "fail_500"),
    ("find", "timeout_after_work"),
    ("cancel", "fail_500"),
    ("cancel", "fail_500_after_work"),
    ("cancel", "timeout_after_work"),
    ("track", "fail_500"),
    ("track", "timeout_after_work"),
)
GUARDS = (
    DuplicateGuard.VENDOR_CONSTRAINT,
    DuplicateGuard.COMPENSABLE,
    DuplicateGuard.NONE,
)
TRACKING_MODES = (
    CarrierTrackingMode.PUSH_FAT,
    CarrierTrackingMode.PUSH_THIN,
    CarrierTrackingMode.POLL,
)
STILL_BOOKING = (BookingState.BOOKING, BookingState.DEDUPLICATING)
PUSHES = ("once", "once", "twice", "bad_signature")
EARLY_PUSHES = ("once", "twice")
CONSUMERS = tuple(ConsumerName)
# How long a person reads what a correction changes, and how long an older rule's
# reading stands before the rule is run again: at once, or while the
# workers take in whole events.
READING_TURNS = (1, 60)
# Some runs start right before a rare path.
type _Focus = Literal["extra", "poll_correct", "undelivered", "cancel_refund"] | None
FOCUSES: tuple[_Focus, ...] = (
    "extra",
    "poll_correct",
    "undelivered",
    "cancel_refund",
    None,
    None,
    None,
    None,
    None,
    None,
    None,
    None,
)
# What the driver does, the likelier the more often it is listed.
ACTIONS = (
    "a buyer pays",
    "a buyer pays",
    "a buyer pays",
    "the psp releases a payment",
    "the psp releases a payment",
    "the psp releases a payment",
    "the carrier releases events",
    "the carrier releases events",
    "the carrier releases events",
    "the carrier releases events",
    "the carrier releases events",
    "the carrier releases events",
    "the carrier releases events",
    "the carrier releases events",
    "failed pushes redelivered",
    "a fault scripted",
    "a fault scripted",
    "a connection refused",
    "a worker dies at its call",
    "a local step crashes",
    "a fact met again",
    "a due event met twice",
    "a label booked met twice",
    "a label booked met twice",
    "a label booked met twice",
    "a person books again",
    "a person corrects",
    "a person corrects",
    "a changed rule runs again",
    "the clock moves",
    "the clock moves",
)
# In a run that cancels, beside them: one in five.
CANCELLING = (
    "a booking's order is cancelled",
    "a booking's order is cancelled",
    "an order is cancelled",
    "an order is cancelled after a scan",
    "a person asks the carrier",
    "units are refunded",
)
# Once every label is booked: what the carriers do while weeks pass.
FOLLOWING = (
    "the carrier releases events",
    "the carrier releases events",
    "time passes",
    "time passes",
    "time passes",
    "a person polls again",
    "a person refunds the undelivered",
    "a person refunds the undelivered",
    "a person corrects",
    "a person corrects",
    "a changed rule runs again",
    "a fact met again",
    "a local step crashes",
    "a worker dies at its call",
)
LEAST_FOLLOWING = 6
MOST_FOLLOWING = 12
MILESTONES = (
    "shipment_label_booked",
    "shipment_label_failed",
    "shipment_needs_person",
    "shipment_booking_retried",
    "an event before its label was ours, matched",
    "matched by both sides",
    "an extra label's event kept unmatched",
    "a due event met twice",
    "a label booked met twice",
    "polled until returned",
    "polled until destroyed",
    "polled until the return window closed",
    "stopped for want of news",
    "polled again",
    *CORRECTION_REACHED,
    *RULE_RUN_REACHED,
    "a correction refused as outdated",
    "an event dated ahead",
    "shipment_picked_up",
    "shipment_held_at_customs",
    "shipment_delivered",
    "shipment_delivery_withdrawn",
    "shipment_returning",
    "shipment_returned",
    "shipment_lost",
    "shipment_destroyed",
    *UNDELIVERED_REACHED,
    "delivered again after a withdrawal",
    "a worker died at its call",
    *CANCEL_REACHED,
    "asked with the parcel on its way",
    "a booking open as its order was cancelled",
    "a task paused at a lock",
)


@dataclass(frozen=True)
class ShipmentRun:
    steps: list[str]
    reached: set[str]


@dataclass(frozen=True, kw_only=True)
class _Account:
    id: CarrierAccountId
    guard: DuplicateGuard
    mode: CarrierTrackingMode
    base: str  # the fake's account, under its flavour


@dataclass(kw_only=True)
class _Shipments:
    """One run: what its tasks share, its accounts and its sessions."""

    run: Run
    network: RefusingTransport
    control: httpx2.AsyncClient
    rng: random.Random
    accounts: list[_Account]
    sessions: list[QuotedSession]
    cancels: bool  # orders are cancelled
    dates_ahead: bool  # the carriers may date an event hours too late
    misread: set[ShipmentId]  # by an older rule, once: run right since, or not yet
    met: set[str]


# --- the deep start -------------------------------------------------------------


async def _make_accounts(
    rng: random.Random,
    control: httpx2.AsyncClient,
    ids: random.Random,
    focus: _Focus,
) -> list[_Account]:
    """One account per carrier, two guards and two tracking modes apart."""
    by_hand = True if focus == "cancel_refund" else rng.randrange(2) == 0
    guards = rng.sample(GUARDS, 2)
    if focus == "extra":
        other_guard = rng.choice(
            (DuplicateGuard.VENDOR_CONSTRAINT, DuplicateGuard.NONE)
        )
        guards = [DuplicateGuard.COMPENSABLE, other_guard]
    modes = rng.sample(TRACKING_MODES, 2)
    if focus in ("extra", "undelivered"):
        first_mode = rng.choice(
            (CarrierTrackingMode.PUSH_FAT, CarrierTrackingMode.PUSH_THIN)
        )
        other_modes = [mode for mode in TRACKING_MODES if mode != first_mode]
        modes = [first_mode, rng.choice(other_modes)]
    elif focus == "poll_correct":
        modes = [
            CarrierTrackingMode.POLL,
            rng.choice((CarrierTrackingMode.PUSH_FAT, CarrierTrackingMode.PUSH_THIN)),
        ]
    accounts: list[_Account] = []
    for (carrier, _), guard, mode in zip(CARRIERS, guards, modes, strict=True):
        base = f"http://mor/_fake/carrier/{carrier_flavour(guard)}/{carrier}"
        async with await connect(TEST_URL) as conn, transaction(conn):
            account_id = await create_carrier_account(
                conn,
                carrier,
                CarrierProvider.FAKE,
                ProviderAccountKind.FAKE,
                base,
                VENDOR_TIMEOUT,
                timedelta(hours=24),
                PriceExpiry.CARRIER_FIRST,
                RUN_START,
                ids,
                book_guard=guard,
                cancel_mode=cancel_mode_of(guard, by_hand),
                tracking_mode=mode,
                poll_interval=POLL_INTERVAL,
                webhook_secret=WEBHOOK_SECRET,
            )
        match mode:
            case CarrierTrackingMode.PUSH_FAT | CarrierTrackingMode.PUSH_THIN:
                subscribed = await control.post(
                    f"{base}/webhooks",
                    json={
                        "url": f"http://mor/webhooks/carrier/{account_id}",
                        "secret": WEBHOOK_SECRET,
                        "payload": (
                            "fat" if mode == CarrierTrackingMode.PUSH_FAT else "thin"
                        ),
                    },
                )
                assert subscribed.status_code == 204, subscribed.text
            case CarrierTrackingMode.POLL:
                pass
        accounts.append(_Account(id=account_id, guard=guard, mode=mode, base=base))
    return accounts


# --- the driver's actions -------------------------------------------------------


def _account_of(state: _Shipments, label: FakeLabel) -> _Account:
    for account in state.accounts:
        if account.base.endswith(f"/{label.flavour}/{label.account}"):
            return account
    raise AssertionError(f"no account for {label}")


async def _with_news(state: _Shipments, *, not_ours: bool) -> list[FakeLabel]:
    """The live labels with steps left; with `not_ours`, those no shipment of
    ours keeps, on accounts that push, and a few turns of waiting for one to be
    booked."""
    for _ in range(LABEL_LOOKS if not_ours else 1):
        async with await open_ours(state.run) as conn:
            labels = await live_labels(conn)
        found: list[FakeLabel] = []
        for label in labels:
            if not unreleased(label):
                continue
            pushes = _account_of(state, label).mode != CarrierTrackingMode.POLL
            if not not_ours or (pushes and not label.ours):
                found.append(label)
        if found:
            return found
        await postgresql_scheduler.gate(state.run.schedule, "turn: waits for a label")
    return []


async def _the_carrier_releases_events(state: _Shipments) -> None:
    """A live label's next step, the rest of its script, or a later step
    out of turn; pushed once, twice or badly signed where its account
    pushes. Mostly of a label that is not ours, as one just booked is
    not until its booking is committed, and an extra one never is. What
    another action released or cancelled meanwhile is refused by the fake
    (409)."""
    early = state.rng.randrange(3) != 2
    with_news = await _with_news(state, not_ours=True) if early else []
    if not with_news:
        with_news = await _with_news(state, not_ours=False)
    if not with_news:
        return
    label = state.rng.choice(with_news)
    steps = unreleased(label)
    account = _account_of(state, label)
    body: dict[str, object] = {"tracking_number": label.tracking_number}
    how = state.rng.choice(("next", "next", "all", "later"))
    if how == "all":
        body["all"] = True
    elif how == "later" and len(steps) > 1:
        body["step"] = state.rng.choice(steps[1:])
    if account.mode != CarrierTrackingMode.POLL:
        body["push"] = state.rng.choice(EARLY_PUSHES if early else PUSHES)
    if state.dates_ahead and state.rng.randrange(2) == 0:
        body["dated_ahead"] = True
    response = await state.control.post(f"{account.base}/events/release", json=body)
    assert response.status_code in (200, 409), response.text
    if response.status_code == 200 and "dated_ahead" in body:
        state.met.add("an event dated ahead")


async def _redeliver(state: _Shipments) -> None:
    for account in state.accounts:
        if account.mode != CarrierTrackingMode.POLL:
            response = await state.control.post(
                f"{account.base}/events/redeliver", json={}
            )
            assert response.status_code == 200, response.text


async def _a_fault_is_scripted(state: _Shipments) -> None:
    async with await open_ours(state.run) as conn:
        waiting = await one_value(
            conn, "SELECT count(*)::int FROM fake_vendor.carrier_fault", {}, int
        )
    if waiting < 2:
        operation, fault = state.rng.choice(FAULTS)
        response = await state.control.post(
            "http://mor/_fake/carrier/faults",
            json={"operation": operation, "fault": fault},
        )
        assert response.status_code == 204, response.text


@dataclass(frozen=True)
class _StuckShipment:
    id: ShipmentId


@dataclass(frozen=True)
class _Correction:
    shipment_id: ShipmentId
    change: Change


async def _stuck(state: _Shipments) -> list[ShipmentId]:
    async with await open_ours(state.run) as conn:
        shipments = await fetch_all(
            conn,
            "SELECT id FROM shipment"
            " WHERE booking_state IN ('label_failed', 'needs_person')"
            " ORDER BY (SELECT min(o.seq) FROM outbox o"
            "           WHERE o.aggregate_id = shipment.id), id",
            {},
            _StuckShipment,
        )
    found: list[ShipmentId] = []
    for shipment in shipments:
        found.append(shipment.id)
    return found


async def _book_again(state: _Shipments, shipment_id: ShipmentId) -> None:
    async with await open_ours(state.run) as conn, transaction(conn):
        await book_again(
            conn, shipment_id, ACTOR, state.run.clock[0], stream(state.run)
        )


async def _cancel(state: _Shipments, order: Cancellable) -> None:
    async with await open_ours(state.run) as conn:
        asked = await ask(
            conn,
            order.id,
            state.rng.choice(ASKERS),
            state.run.clock[0],
            stream(state.run),
        )
    if isinstance(asked, OnItsWay):
        state.met.add("asked with the parcel on its way")


async def _an_order_is_cancelled(state: _Shipments, *, booking: bool) -> None:
    """`booking`: one whose label may be made at this moment, and a few turns of
    waiting for one."""
    for _ in range(LABEL_LOOKS if booking else 1):
        async with await open_ours(state.run) as conn:
            found = await not_asked(conn)
        if booking:
            found = [order for order in found if order.booking_state in STILL_BOOKING]
        if found:
            if booking:
                state.met.add("a booking open as its order was cancelled")
            await _cancel(state, state.rng.choice(found))
            return
        await postgresql_scheduler.gate(state.run.schedule, "turn: waits for a booking")


async def _an_order_is_cancelled_after_a_scan(state: _Shipments) -> None:
    """The workers may take the scan in beside the request."""
    async with await open_ours(state.run) as conn:
        found = await silent_labels(conn)
        labels = await live_labels(conn)
    if not found:
        return
    order = state.rng.choice(found)
    for label in labels:
        if label.tracking_number == order.tracking_number:
            response = await state.control.post(
                f"{_account_of(state, label).base}/events/release",
                json={"tracking_number": label.tracking_number},
            )
            assert response.status_code == 200, response.text
    await _cancel(state, order)


async def _people_ask_the_carrier(state: _Shipments) -> None:
    async with await open_ours(state.run) as conn:
        for waiting in await left_to_people(conn):
            await ask_the_carrier(
                conn, state.control, waiting, state.run.clock[0], stream(state.run)
            )


async def _units_are_refunded(state: _Shipments) -> None:
    async with await open_ours(state.run) as conn:
        found = await not_asked(conn)
        if found:
            await refund_before(
                conn,
                state.rng.choice(found).order_id,
                state.rng.choice(EARLIER),
                state.rng.choice((1, 2)),
                state.run.clock[0],
                stream(state.run),
            )


async def _people_refund_the_undelivered(state: _Shipments) -> None:
    """Each a few turns after they read what became of the parcel. A lost one may turn
    up meanwhile, or beside the refund."""
    async with await open_ours(state.run) as conn:
        for order in await undelivered_orders(conn):
            released = False
            for label in await live_labels(conn):
                if label.tracking_number == order.tracking_number and unreleased(label):
                    response = await state.control.post(
                        f"{_account_of(state, label).base}/events/release",
                        json={"tracking_number": label.tracking_number, "all": True},
                    )
                    assert response.status_code == 200, response.text
                    released = True
            if released and state.rng.randrange(2) == 0:
                await until_quiet(state.run)
            else:
                for _ in range(state.rng.choice(READING_TURNS)):
                    await postgresql_scheduler.gate(state.run.schedule, "turn: refunds")
            state.met |= await confirm(
                conn,
                order,
                state.rng.choice(REASONS),
                state.run.clock[0],
                stream(state.run),
            )


async def _poll_again(state: _Shipments) -> None:
    """Every stopped shipment."""
    async with await open_ours(state.run) as conn:
        found = await stopped(conn)
        for shipment_id in found:
            state.met.add("stopped for want of news")
            state.met.add("polled again")
            async with transaction(conn):
                await poll_again(
                    conn, shipment_id, ACTOR, state.run.clock[0], stream(state.run)
                )


async def _correction(state: _Shipments, conn: Connection) -> _Correction | None:
    """What a person finds to correct, if anything."""
    shipments = await correctable(conn)
    if not shipments:
        return None
    shipment: Correctable = state.rng.choice(shipments)
    how: HowCorrected = state.rng.choice(HOW_CORRECTED)
    match how:
        case "state":
            ago = timedelta(hours=state.rng.choice((0, 1, 24, 24 * 20)))
            occurred_at = max(state.run.clock[0] - ago, shipment.created_at)
            return _Correction(
                shipment.id, State(state.rng.choice(STATABLE), occurred_at)
            )
        case "turn":
            changes = await turns(conn, shipment.id)
        case "undo":
            changes = await undoing(conn, shipment.id)
    if not changes:
        return None
    return _Correction(shipment.id, state.rng.choice(changes))


async def _a_person_corrects(state: _Shipments) -> None:
    """Shown, then confirmed some turns later: the workers may have taken in an event
    between the two, and may take one in beside the confirmation."""
    async with await open_ours(state.run) as conn:
        found = await _correction(state, conn)
        if found is None:
            return
        shipment = await read_shipment(conn, found.shipment_id)
        assert shipment is not None
        outcome = await preview_correction(
            conn, shipment, found.change, ACTOR, state.run.clock[0]
        )
        assert isinstance(outcome, Outcome), (found, outcome)
        for _ in range(state.rng.choice(READING_TURNS)):
            await postgresql_scheduler.gate(state.run.schedule, "turn: confirms")
        async with transaction(conn):
            corrected = await correct(
                conn,
                found.shipment_id,
                found.change,
                "the carrier called",
                shown_as(outcome),
                ACTOR,
                state.run.clock[0],
                stream(state.run),
            )
            match corrected:
                case Corrected():
                    await check_outcome(conn, found.shipment_id, outcome)
                    state.met |= reached_by(found.change, outcome)
                case NotCorrectable(reason=reason):
                    assert reason == "outcome_changed", (found, reason)
                    state.met.add("a correction refused as outdated")


async def _a_changed_rule_runs_again(state: _Shipments) -> None:
    """An older rule misreads an event; some turns later the rule as it is runs over
    every shipment, as the command does, the workers taking in events beside it."""
    kind = state.rng.choice(KINDS)
    off = state.rng.choice(MISDATED)
    async with await open_ours(state.run) as conn:
        found = await misreadings(conn, kind, off, state.run.clock[0])
        if not found:
            return
        misreading = state.rng.choice(found)
        state.misread.add(misreading.shipment_id)
        async with transaction(conn):
            await record_run(
                conn,
                await lock_shipment(conn, misreading.shipment_id),
                (misreading.reading,),
                "an older rule",
                ACTOR,
                state.run.clock[0],
                stream(state.run),
            )
        for _ in range(state.rng.choice(READING_TURNS)):
            await postgresql_scheduler.gate(state.run.schedule, "turn: a new rule")
        for shipment_id in await labelled_shipments(conn):
            async with transaction(conn):
                ran = await run_rule(
                    conn,
                    shipment_id,
                    "a changed rule",
                    ACTOR,
                    state.run.clock[0],
                    stream(state.run),
                )
                if shipment_id == misreading.shipment_id:
                    state.met |= await check_put_right(conn, misreading, ran)
                else:
                    assert ran == Unchanged(), (shipment_id, ran)


async def _act(state: _Shipments, action: str) -> None:
    rng = state.rng
    match action:
        case "a buyer pays":
            await press_pay(state.run, rng.choice(state.sessions))
        case "the psp releases a payment":
            await the_psp_releases_a_payment(state.run, state.control, rng)
        case "the carrier releases events":
            await _the_carrier_releases_events(state)
        case "failed pushes redelivered":
            await _redeliver(state)
        case "a fault scripted":
            await _a_fault_is_scripted(state)
        case "a connection refused":
            state.network.refuse_next = min(state.network.refuse_next + 1, 2)
        case "a worker dies at its call":
            state.network.crash_next = rng.choice(("before_send", "after_answer"))
        case "a local step crashes":
            await a_local_step_crashes(state.run, rng, CONSUMERS)
        case "a fact met again":
            await a_fact_is_met_again(state.run, rng, CONSUMERS)
        case "a due event met twice":
            if await a_due_fact_is_met_twice(
                state.run, rng, ConsumerName.SHIPMENT_EVENT_APPLY
            ):
                state.met.add("a due event met twice")
        case "a label booked met twice":
            if await a_due_fact_is_met_twice(
                state.run, rng, ConsumerName.SHIPMENT_TRACKING_START
            ):
                state.met.add("a label booked met twice")
        case "time passes":
            move_clock(state.run, rng.choice(PASSING))
        case "a person polls again":
            await _poll_again(state)
        case "a person books again":
            stuck = await _stuck(state)
            if stuck:
                await _book_again(state, rng.choice(stuck))
        case "a booking's order is cancelled":
            await _an_order_is_cancelled(state, booking=True)
        case "an order is cancelled":
            await _an_order_is_cancelled(state, booking=False)
        case "an order is cancelled after a scan":
            await _an_order_is_cancelled_after_a_scan(state)
        case "a person asks the carrier":
            await _people_ask_the_carrier(state)
        case "units are refunded":
            await _units_are_refunded(state)
        case "a person refunds the undelivered":
            await _people_refund_the_undelivered(state)
        case "a person corrects":
            await _a_person_corrects(state)
        case "a changed rule runs again":
            await _a_changed_rule_runs_again(state)
        case "the clock moves":
            move_clock(state.run, timedelta(seconds=rng.randint(0, 120)))
        case _:
            raise AssertionError(f"unknown action {action!r}")


async def _pay_sessions(
    state: _Shipments,
    conn: Connection,
    http: httpx2.AsyncClient,
    sessions: Sequence[QuotedSession],
    withheld: Sequence[ConsumerName],
) -> None:
    if not sessions:
        return
    now = state.run.clock[0]
    for session in sessions:
        await press_pay(state.run, session)
    await drain_once(conn, http, ENV, KEYS, now, stream(state.run))
    waiting = await waiting_payments(conn)
    assert len(waiting) == len(sessions)
    for payment_id in waiting:
        await release_payment(state.control, payment_id, "once")
    await run_all_but(state.run, conn, http, withheld)


async def _start_with_orders(
    state: _Shipments, http: httpx2.AsyncClient, focus: _Focus
) -> None:
    """Before the tasks start: some buyers have paid, and all is done for them
    but the booking of their labels. Without it most labels were booked after
    the driver's last action, and no event met one being booked."""
    paid = 1 + state.rng.randrange(SESSIONS)
    extra_paid = max(3, paid)
    async with await open_ours(state.run) as conn:
        match focus:
            case "extra":
                await _pay_sessions(
                    state,
                    conn,
                    http,
                    state.sessions[:1],
                    (ConsumerName.CARRIER_BOOK,),
                )
                fault = await state.control.post(
                    "http://mor/_fake/carrier/faults",
                    json={"operation": "book", "fault": "timeout_after_work"},
                )
                assert fault.status_code == 204, fault.text
                await drain_once(
                    conn, http, ENV, KEYS, state.run.clock[0], stream(state.run)
                )
                move_clock(state.run, timedelta(minutes=5))
                await run_all_but(state.run, conn, http, ())
                await _pay_sessions(
                    state,
                    conn,
                    http,
                    state.sessions[1:extra_paid],
                    (ConsumerName.CARRIER_BOOK,),
                )
            case "poll_correct":
                await _pay_sessions(state, conn, http, state.sessions[:1], ())
                await _pay_sessions(
                    state,
                    conn,
                    http,
                    state.sessions[1:extra_paid],
                    (ConsumerName.CARRIER_BOOK,),
                )
                labels = await live_labels(conn)
                if labels:
                    released = await state.control.post(
                        f"{state.accounts[0].base}/events/release",
                        json={
                            "tracking_number": labels[0].tracking_number,
                            "all": True,
                        },
                    )
                    assert released.status_code == 200, released.text
                    for _ in range(2):
                        move_clock(state.run, POLL_INTERVAL)
                        await run_all_but(
                            state.run, conn, http, (ConsumerName.CARRIER_BOOK,)
                        )
            case "undelivered":
                await _pay_sessions(state, conn, http, state.sessions[:1], ())
                labels = await live_labels(conn)
                if labels:
                    for _ in range(3):
                        released = await state.control.post(
                            f"{state.accounts[0].base}/events/release",
                            json={"tracking_number": labels[0].tracking_number},
                        )
                        assert released.status_code == 200, released.text
                    await run_all_but(state.run, conn, http, ())
                await _pay_sessions(
                    state,
                    conn,
                    http,
                    state.sessions[1:extra_paid],
                    (ConsumerName.CARRIER_BOOK,),
                )
            case "cancel_refund":
                await _pay_sessions(
                    state,
                    conn,
                    http,
                    state.sessions[:paid],
                    (ConsumerName.CARRIER_BOOK,),
                )
                for order in await not_asked(conn):
                    await refund_before(
                        conn,
                        order.order_id,
                        state.rng.choice(EARLIER),
                        1,
                        state.run.clock[0],
                        stream(state.run),
                    )
            case None:
                await _pay_sessions(
                    state,
                    conn,
                    http,
                    state.sessions[:paid],
                    (ConsumerName.CARRIER_BOOK,),
                )


# --- the run --------------------------------------------------------------------


async def _every_moment(state: _Shipments, conn: Connection) -> None:
    await check_every_moment(conn)
    for account in state.accounts:
        await check_labels(conn, account.id, account.guard)
    await check_events_routed(conn)
    await check_statuses(conn)
    await check_milestones(conn)
    await check_polling(conn)
    await check_rule_unchanged(conn, frozenset(state.misread))
    await check_cancellations(conn)
    await check_undelivered(conn)


def _with_cancelling(
    actions: Sequence[str], cancels: bool, rng: random.Random
) -> list[str]:
    planned: list[str] = []
    for action in actions:
        planned.append(action)
        if cancels and rng.randrange(4) == 0:
            planned.append(rng.choice(CANCELLING))
    return planned


async def _drive(state: _Shipments, actions: Sequence[str]) -> None:
    for action in actions:
        await postgresql_scheduler.gate(state.run.schedule, f"turn: {action}")
        await _act(state, action)
    # Faults off; a crash scripted and never met is dropped too.
    async with await open_ours(state.run) as conn, transaction(conn):
        await carrier_faults_off(conn)
    state.network.refuse_next = 0
    state.network.crash_next = None
    await all_paid(state.run, state.control, state.sessions)
    await drain(state.run, 10)
    # Not one shipment left booking; a person books the stuck ones again
    # (on a carrier without keys, after checking it holds no label).
    for shipment_id in await _stuck(state):
        await _book_again(state, shipment_id)
    await _people_ask_the_carrier(state)
    await drain(state.run, 10)
    # Weeks pass while the carriers go on, the workers beside them; some of it
    # is awaited, and some finds them behind.
    following = state.rng.choices(
        FOLLOWING, k=state.rng.randint(LEAST_FOLLOWING, MOST_FOLLOWING)
    )
    for action in _with_cancelling(following, state.cancels, state.rng):
        await postgresql_scheduler.gate(state.run.schedule, f"turn: {action}")
        await _act(state, action)
        if state.rng.randrange(2) == 0:
            await until_quiet(state.run)
    state.network.crash_next = None
    # What the carrier said reaches us: pushes that failed are sent again, and
    # a person has every stopped shipment polled again. A poll reads the page,
    # and the next one what came of it.
    await _people_ask_the_carrier(state)
    await _redeliver(state)
    await until_quiet(state.run)
    await _poll_again(state)
    for _ in range(3):
        move_clock(state.run, timedelta(days=1))
        await until_quiet(state.run)
    await _people_refund_the_undelivered(state)
    move_clock(state.run, timedelta(days=1))
    await until_quiet(state.run)
    # Any order whose status changed during the wait above is confirmed now.
    await _people_refund_the_undelivered(state)
    await until_quiet(state.run)
    # Months pass without news: every polling ends.
    state.met |= await _polling_reached(state)
    move_clock(state.run, timedelta(days=46))
    await until_quiet(state.run)


async def _polling_reached(state: _Shipments) -> set[str]:
    async with await open_ours(state.run) as conn:
        return await polling_reached(conn)


async def _check_drained(state: _Shipments) -> None:
    async with await connect(TEST_URL) as conn:
        await check_every_action(conn)
        await check_drained(conn)
        await check_events_routed(conn)
        await check_milestones(conn)
        await check_polling(conn)
        await check_polling_ended(conn)
        await check_rule_unchanged(conn, frozenset())
        await check_cancellations(conn)
        await check_cancelled_drained(conn)
        await check_undelivered_drained(conn)
        await check_refunds(conn, ())
        await check_refunds_ended(conn, ())
        shipments = 0
        for account in state.accounts:
            await check_labels(conn, account.id, account.guard)
            await check_tracking_drained(conn, account.id, account.mode)
            shipments += await check_every_booking_ended(conn, account.id)
        orders = await one_value(conn, "SELECT count(*)::int FROM order_", {}, int)
        assert shipments == orders
        due = await one_value(
            conn,
            "SELECT count(*)::int FROM outbox_delivery"
            " WHERE handled_at IS NULL AND not_before <= %(now)s",
            {"now": state.run.clock[0]},
            int,
        )
        assert due == 0, f"{due} deliveries left due"
        await check_moments(
            conn, RUN_START, state.run.clock[0], dated_ahead=state.dates_ahead
        )


async def _reached(state: _Shipments) -> set[str]:
    async with await connect(TEST_URL) as conn:
        reached = await reach.facts_sent(conn) & set(MILESTONES)
        reached |= await tracking_reached(conn, state.accounts[0].mode)
        reached |= await cancels_reached(conn)
        reached |= await turned_up(conn)
    if postgresql_scheduler.waited_at_a_lock(state.run.schedule["core"]["steps"]):
        reached.add("a task paused at a lock")
    if state.run.crashes:
        reached.add("a worker died at its call")
    return (reached | state.met) & set(MILESTONES)


async def _one_run(seed: int) -> ShipmentRun:
    """The seed decides every step: the wiring, the driver's actions and what
    each picks, the turns and the ids."""
    rng = parallel_run.seeded(seed, "picks")
    focus = rng.choice(FOCUSES)
    actions = rng.choices(ACTIONS, k=rng.randint(LEAST_ACTIONS, MOST_ACTIONS))
    cancels = True if focus == "cancel_refund" else rng.randrange(2) == 0
    await empty_tables(TEST_URL)
    clock = [RUN_START]
    run = new_run(TEST_URL, clock, seed)
    wired = wire(
        TEST_URL,
        lambda: clock[0],
        lambda: stream(run),
        open_connection=run.open_connection,
        open_at_fakes=run.open_at_fakes,
        answered=lambda: answered(run),
    )
    ids = stream(run)
    try:
        shop = await make_shop(
            TEST_URL,
            wired.control,
            Wiring(
                status_mode=StatusMode.PUSH_FAT,
                capture_mode=CaptureMode.SALE,
                guard=DuplicateGuard.VENDOR_CONSTRAINT,
            ),
            ids,
            market=quote_market({"services": SERVICES}),
        )
        accounts = await _make_accounts(rng, wired.control, ids, focus)
        sessions: list[QuotedSession] = []
        for index in range(SESSIONS):
            refuse = rng.randrange(4) == 3
            line1 = REFUSED_LINE if refuse else rng.choice(ADDRESS_LINES)
            _, service = rng.choice(CARRIERS)
            if index == 0 and focus is not None:
                service = CARRIERS[0][1]
                match focus:
                    case "extra" | "cancel_refund":
                        line1 = rng.choice(ADDRESS_LINES)
                    case "poll_correct":
                        line1 = rng.choice(
                            ("DESTROY 1 Example Road", "RETURN 1 Example Road")
                        )
                    case "undelivered":
                        line1 = "FOUND 1 Example Road"
            quoted = await quoted_session(
                TEST_URL,
                shop.merchant_id,
                SGD_PRICE,
                ids,
                clock[0],
                buyer=SG_ADDRESS | {addresses.LINE1: line1},
                service=service,
            )
            sessions.append(quoted)
        state = _Shipments(
            run=run,
            network=wired.network,
            control=wired.control,
            rng=rng,
            accounts=accounts,
            sessions=sessions,
            cancels=cancels,
            dates_ahead=rng.randrange(4) == 0,
            misread=set(),
            met=set(),
        )
        actions = _with_cancelling(actions, cancels, rng)
        match focus:
            case "extra":
                actions.append("the carrier releases events")
            case "poll_correct":
                actions.extend(("a person corrects", "a person corrects"))
            case "undelivered":
                actions.insert(min(4, len(actions)), "a person refunds the undelivered")
            case "cancel_refund":
                actions.insert(0, "an order is cancelled")
            case None:
                pass
        await _start_with_orders(state, wired.http, focus)

        async def every_moment(conn: Connection) -> None:
            await _every_moment(state, conn)

        async def drive() -> None:
            await _drive(state, actions)

        await run_concurrently(run, wired.http, every_moment, drive)
        await _check_drained(state)
        return ShipmentRun(run.schedule["core"]["steps"], await _reached(state))
    except (AssertionError, psycopg.Error, scheduler.Finding) as error:
        error.add_note(parallel_run.last_steps(run.schedule["core"]["steps"]))
        raise
    finally:
        await wired.http.aclose()
        await wired.control.aclose()


def test_shipments_run_concurrently_with_every_label_and_event_once(
    migrated_test_database: str,
    hypothesis_profile: Profile,
) -> None:
    tally: Counter[str] = Counter()

    def one_round(each: rounds.Round) -> None:
        # The seed is the only draw: Hypothesis makes many examples by copying
        # parts of earlier ones, and a run with an earlier one's seed and other
        # actions is much like it. A smaller seed is no simpler run, so nothing
        # shrinks; a failing seed goes into `@example`.
        @rounds.seeded(each)
        @settings(
            max_examples=each.examples,
            phases=[Phase.explicit, Phase.reuse, Phase.generate],
        )
        @example(seed=176226)  # a silent parcel turns up as its last poll stops it
        @given(seed=strategies.integers(0, 2**32 - 1))
        def fuzz(seed: int) -> None:
            ended = asyncio.run(_one_run(seed))
            reach.record(tally, ended.reached)

        fuzz()

    rounds.run(
        "shipment-runs",
        MILESTONES,
        tally,
        one_round,
        examples=examples(hypothesis_profile, 20),
        reach_dir=reach.REACH_DIR,
    )


def test_a_shipment_run_replays_the_same_steps_twice(
    migrated_test_database: str,
) -> None:
    """The same seed again, each run emptied before it."""
    paused = 0
    for seed in REPLAYED:
        first = asyncio.run(_one_run(seed))
        assert asyncio.run(_one_run(seed)) == first
        if "a task paused at a lock" in first.reached:
            paused += 1
    assert paused > 0, "no run paused a task"
