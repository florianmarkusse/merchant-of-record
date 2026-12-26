"""Booking labels for paid orders and taking in what the carrier says
about them, as a Hypothesis state machine against mor_test, the fake
carrier and the worker (docs/design-shipments.md §9, docs/design-architecture.md
§10), each event applied and each milestone sent.

The run starts deep: one to three paid orders of one shop, with their
shipments not made yet; everything else after the payment has run. Setup
draws the carrier account's duplicate guard and tracking mode, which
buyers give an address the carrier refuses, and up to two carrier faults
planned for the run. In one run in three the start goes on: the shipments
are made, and a booking's answer is lost and the carrier pushes first (as
the action below), so the orders the match must survive come in many runs,
not only where the actions happen to line them up. Actions: run a
delivery; the worker catches up; crash around an effect's call, and around
a booking while one is due; crash inside a local step before its commit; a
handled fact met again by its consumer; script a carrier fault; a
booking's answer lost while the worker runs on; a booking's answer lost
and the carrier pushing the label's first event before we know it; the
carrier releasing a label's next events, the rest, or a later step out of
turn, pushed once, twice or badly signed; failed pushes redelivered; refuse
the next connection; a person books a failed or stuck shipment again; the
clock moves. Where the carrier is polled: hours to weeks pass; a delivery is
withdrawn just as its return window closes; a polled label's booking met again,
which must start no second chain of polls; a person polls a stopped shipment
again. A person states what happened to a parcel, disregards an event or counts
one again. An older rule misreads an event, and the rule is run again. In one run
in two, orders are cancelled (cancel_actions.py): in any state, once a booking's
answer was lost, or after a scan we have not heard of; a person asks a carrier
that has no call for it; a cancelled label is scanned; and units were
refunded before. A parcel ends without its buyer, and a person refunds the order, at
times once it turned up after all, or twice.

After every action, the payment rules (payment_checks.py) and the label
rules: a carrier that keeps keys, or none, never holds two labels for one
shipment; only a `compensable` one may hold extras, and only while the
shipment is booking or sorting them out; a labelled shipment's label is
live at the carrier, with both documents stored; a failed or stuck one has
no live label; and the tracking rule (tracking_checks.py): an event
reaches a shipment only if it is its kept label's; and the polling rules
(polling_checks.py); and the rules of a cancellation (cancel_checks.py); and the
rule run again changes nothing (rule_run_actions.py). After draining with
faults off, a person booking every stuck shipment again and asking the carrier
about every cancellation left to them: every shipment is labelled with exactly one
live label, or cancelled and its buyer refunded, or its address was
refused; then, failed pushes redelivered and every stopped shipment polled
again, every event the carrier released for a kept label reached its
shipment, and under pushes every other label's event is kept unmatched; and
when months pass without news, no shipment is polled any more.
"""

import asyncio
import random
from collections import Counter
from collections.abc import Coroutine
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from fuzz_check import replay, rounds
from hypothesis import settings, strategies
from hypothesis.stateful import (
    RuleBasedStateMachine,
    initialize,
    invariant,
    precondition,
    rule,
)
from messaging_kit.outcome import Failed
from postgresql_kit.connection import transaction
from postgresql_kit.rows import fetch_all, one_value
from postgresql_test_kit.digest import table_digests_async
from psycopg.rows import class_row

from mor.audit import Actor
from mor.carriers.accounts import create_carrier_account
from mor.carriers.port import ShipmentEventKind
from mor.carriers.records import CarrierProvider, CarrierTrackingMode, PriceExpiry
from mor.checkout import addresses
from mor.db.connect import Connection, connect
from mor.dev_vendors.carrier import SCRIPTS, Script
from mor.ids import CarrierAccountId, CarrierCode, ShipmentId
from mor.messaging.delivery import Candidate
from mor.messaging.guard import DuplicateGuard
from mor.messaging.routing import ConsumerName, Effect, Local, consumer_kind
from mor.messaging.worker import find_candidates, run_one
from mor.payments.flow import Paying, pay
from mor.provider_accounts import ProviderAccountKind
from mor.psp.port import CaptureMode, StatusMode
from mor.refunds.records import OrderRefundReason
from mor.refunds.undelivered import UndeliveredReason
from mor.seed import carrier_flavour
from mor.shipments.cancelling import OnItsWay
from mor.shipments.corrections import (
    STATABLE,
    Corrected,
    Outcome,
    correct,
    preview_correction,
    shown_as,
)
from mor.shipments.flow import book_again
from mor.shipments.polling import PolledAgain, poll_again
from mor.shipments.records import Change, State
from mor.shipments.rule_run import record_run, run_rule
from mor.shipments.store import lock_shipment, read_shipment
from tests.budget import Profile, examples
from tests.flow import reach
from tests.flow.cancel_actions import (
    AFTER,
    ASKERS,
    CRASHED,
    EARLIER,
    After,
    ByHand,
    Cancellable,
    ask,
    ask_the_carrier,
    cancel_mode_of,
    follow,
    left_to_people,
    not_asked,
    refund_before,
    silent_labels,
)
from tests.flow.cancel_checks import (
    CANCEL_REACHED,
    CANCELLED_AND_SILENT,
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
from tests.flow.label_checks import check_every_booking_ended, check_labels
from tests.flow.payment_checks import (
    PlannedFault,
    StoredDelivery,
    check_drained,
    check_every_action,
    crash_in_a_local_step,
    handled_locally,
    meet_again,
)
from tests.flow.polling_checks import (
    PASSING,
    POLL_INTERVAL,
    POLLING_REACHED,
    check_polling,
    check_polling_ended,
    delivering_to_withdraw,
    polling_reached,
    stopped,
)
from tests.flow.refund_checks import check_refunds, check_refunds_ended
from tests.flow.rule_run_actions import (
    KINDS,
    MISDATED,
    RULE_RUN_REACHED,
    Misreading,
    check_put_right,
    check_rule_unchanged,
    misreadings,
)
from tests.flow.run_rng import run_rngs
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
    Failing,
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
    carrier_faults_off,
    crash_around_a_call,
    empty_tables,
    wire,
)
from tests.payments.support import (
    ACTOR,
    SG_ADDRESS,
    SGD_PRICE,
    Wiring,
    make_shop,
    quoted_session,
)
from tests.run_clock import RUN_START, check_moments


T0 = RUN_START
# What each carrier operation can be scripted to do (mor.dev_vendors.carrier).
FAULTS = (
    PlannedFault("book", "fail_500"),
    PlannedFault("book", "fail_500_after_work"),
    PlannedFault("book", "timeout_after_work"),
    PlannedFault("find", "fail_500"),
    PlannedFault("find", "timeout_after_work"),
    PlannedFault("cancel", "fail_500"),
    PlannedFault("cancel", "fail_500_after_work"),
    PlannedFault("cancel", "timeout_after_work"),
    PlannedFault("track", "fail_500"),
    PlannedFault("track", "timeout_after_work"),
)
REFUSED_LINE = "REFUSE 1 Example Road"
# The buyers' first address lines: the carrier refuses one in four, and the
# others pick what happens to the parcel (mor.dev_vendors.carrier, SCRIPTS).
ADDRESS_LINES = (
    "1 Example Road",
    "1 Example Road",
    "WITHDRAW 1 Example Road",
    "WITHDRAW 1 Example Road",
    "RETURN 1 Example Road",
    "LOST 1 Example Road",
    "FOUND 1 Example Road",
    "DESTROY 1 Example Road",
    REFUSED_LINE,
    REFUSED_LINE,
)
# Polling twice: it has rules of its own, of weeks without news.
TRACKING_MODES = (
    CarrierTrackingMode.PUSH_FAT,
    CarrierTrackingMode.PUSH_THIN,
    CarrierTrackingMode.POLL,
    CarrierTrackingMode.POLL,
)
PUSHES = ("once", "twice", "bad_signature")
# What follows on a person's reading that a parcel never arrived. Only a lost one can
# turn up.
type Confirmed = Literal["nothing", "sent twice", "it turned up first", "it turns up"]
CONFIRMED: tuple[Confirmed, ...] = (
    "nothing",
    "sent twice",
    "it turned up first",
    "it turns up",
)
type Then = Literal[
    "nothing", "decode", "decode and match", "decode and book", "decode, book and match"
]
THEN: tuple[Then, ...] = (
    "nothing",
    "decode",
    "decode and match",
    "decode and book",
    "decode, book and match",
)
WEBHOOK_SECRET = "whsec-carrier-fuzz"
# Not run while the deep start pays: the run starts before them.
HELD_BACK = (ConsumerName.SHIPMENT_CREATE, ConsumerName.CARRIER_BOOK)

# What a run should reach before its final drain: the facts in its outbox,
# and what its actions met on the way.
MILESTONES = (
    "shipment_label_booked",
    "shipment_label_failed",
    "shipment_needs_person",
    "shipment_booking_retried",
    "labelled: vendor_constraint",
    "labelled: compensable",
    "labelled: none",
    "an extra label cancelled",
    "several shipments",
    "crash around a booking",
    "a booking answer lost",
    "crash in shipment_create",
    "met again: shipment_create",
    # Tracking (docs/design-shipments.md §7).
    "tracked by push_fat",
    "tracked by push_thin",
    "tracked by poll",
    "an event pushed before its label was ours",
    "an event before its label was ours, matched",
    "an event's match before its label",
    "matched by both sides",
    "an extra label's event kept unmatched",
    "a push sent twice",
    "a badly signed push",
    "a step released out of turn",
    "crash in carrier_inbox_decode",
    "crash in carrier_event_match",
    "crash in shipment_event_apply",
    "met again: carrier_inbox_decode",
    "met again: carrier_event_match",
    "met again: shipment_event_apply",
    "crash in shipment_tracking_start",
    "met again: shipment_tracking_start",
    "a polled label booked met again",
    *POLLING_REACHED,
    *CORRECTION_REACHED,
    *RULE_RUN_REACHED,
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
    *CANCEL_REACHED,
    CANCELLED_AND_SILENT,
    "asked with the parcel on its way",
    "crash in shipment_cancel_refund",
    "met again: shipment_cancel_refund",
)
TALLY: Counter[str] = Counter()


@dataclass(frozen=True, kw_only=True)
class _FakeLabel:
    """A label at the fake carrier, with the steps it released."""

    tracking_number: str
    script: str
    released: list[int]


def _script(text: str) -> Script:
    for script in SCRIPTS:
        if script == text:
            return script
    raise AssertionError(f"unknown script {text!r}")


def _unreleased(label: _FakeLabel) -> list[int]:
    steps: list[int] = []
    for step in range(len(SCRIPTS[_script(label.script)])):
        if step not in label.released:
            steps.append(step)
    return steps


@dataclass(frozen=True)
class _Tracked:
    tracking_number: str


@dataclass(frozen=True)
class _StuckShipment:
    id: ShipmentId


class ShipmentFlow(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.loop = asyncio.new_event_loop()
        self.run(empty_tables(TEST_URL))
        self.now = T0
        self.rng: random.Random  # drawn by the run's first action
        wired = wire(TEST_URL, lambda: self.now, lambda: self.rng)
        self.network = wired.network
        self.http = wired.http
        self.control = wired.control
        self.worker: Connection = self.run(connect(TEST_URL))
        self.guard = DuplicateGuard.VENDOR_CONSTRAINT
        self.mode = CarrierTrackingMode.POLL
        self.account_id: CarrierAccountId | None = None
        self.dates_ahead = False
        self.base = ""
        self.orders = 0
        self.cancels = False
        self.met: set[str] = set()

    def run[T](self, step: Coroutine[object, object, T]) -> T:
        return self.loop.run_until_complete(step)

    def teardown(self) -> None:
        try:
            if self.orders:
                reached = self.run(self._reached())
                self.run(self._drain_and_check())
                reached |= self.run(cancels_reached(self.worker))
                reached |= self.run(turned_up(self.worker))
                reach.record(TALLY, reached)
        finally:
            self.run(self.http.aclose())
            self.run(self.control.aclose())
            self.run(self.worker.close())
            self.loop.close()

    # --- the deep start --------------------------------------------------

    @initialize(
        rng=run_rngs(),
        # `compensable` twice: it has the most machinery (deduplicating).
        guard=strategies.sampled_from(
            (
                DuplicateGuard.VENDOR_CONSTRAINT,
                DuplicateGuard.COMPENSABLE,
                DuplicateGuard.COMPENSABLE,
                DuplicateGuard.NONE,
            )
        ),
        lines=strategies.lists(
            strategies.sampled_from(ADDRESS_LINES), min_size=1, max_size=3
        ),
        planned=strategies.lists(strategies.sampled_from(FAULTS), max_size=2),
        mode=strategies.sampled_from(TRACKING_MODES),
        pushes_first=strategies.sampled_from((False, False, True)),
        then=strategies.sampled_from(THEN),
        dates_ahead=strategies.sampled_from((False, False, False, True)),
        cancels=strategies.booleans(),
        by_hand=strategies.booleans(),
    )
    def paid_orders(
        self,
        rng: random.Random,
        guard: DuplicateGuard,
        lines: list[str],
        planned: list[PlannedFault],
        mode: CarrierTrackingMode,
        pushes_first: bool,
        then: Then,
        dates_ahead: bool,
        cancels: bool,
        by_hand: bool,
    ) -> None:
        """One paid order per entry of `lines`, its buyer's first address
        line. Everything after each payment
        has run but the shipment. `planned`: faults waiting at the carrier
        for their operation's first call, decided for the whole run
        (docs/design-architecture.md §10). `mode`: how the carrier tells us
        what happens to a label, its webhook subscribed if it pushes.
        `pushes_first`: the shipments are made, and the first booking the
        carrier labels has its answer lost and the carrier pushing first,
        followed by `then`, before the planned faults wait. `dates_ahead`:
        the carrier may date an event hours after it happened. `cancels`: orders
        may be cancelled, by a person at the carrier with `by_hand`, where its
        fake allows either."""
        self.rng = rng
        self.guard = guard
        self.mode = mode
        self.dates_ahead = dates_ahead
        self.cancels = cancels
        self.base = f"http://mor/_fake/carrier/{carrier_flavour(guard)}/acct"

        async def step() -> None:
            shop = await make_shop(
                TEST_URL,
                self.control,
                Wiring(
                    status_mode=StatusMode.PUSH_FAT,
                    capture_mode=CaptureMode.SALE,
                    guard=DuplicateGuard.VENDOR_CONSTRAINT,
                ),
                self.rng,
            )
            async with await connect(TEST_URL) as conn, transaction(conn):
                self.account_id = await create_carrier_account(
                    conn,
                    CarrierCode("carrier"),
                    CarrierProvider.FAKE,
                    ProviderAccountKind.FAKE,
                    self.base,
                    VENDOR_TIMEOUT,
                    timedelta(hours=24),
                    PriceExpiry.CARRIER_FIRST,
                    self.now,
                    self.rng,
                    book_guard=guard,
                    cancel_mode=cancel_mode_of(guard, by_hand),
                    tracking_mode=mode,
                    poll_interval=POLL_INTERVAL,
                    webhook_secret=WEBHOOK_SECRET,
                )
            match mode:
                case CarrierTrackingMode.PUSH_FAT | CarrierTrackingMode.PUSH_THIN:
                    subscribed = await self.control.post(
                        f"{self.base}/webhooks",
                        json={
                            "url": f"http://mor/webhooks/carrier/{self.account_id}",
                            "secret": WEBHOOK_SECRET,
                            "payload": (
                                "fat"
                                if mode == CarrierTrackingMode.PUSH_FAT
                                else "thin"
                            ),
                        },
                    )
                    assert subscribed.status_code == 204, subscribed.text
                case CarrierTrackingMode.POLL:
                    pass
            for line1 in lines:
                buyer = SG_ADDRESS | {addresses.LINE1: line1}
                quoted = await quoted_session(
                    TEST_URL,
                    shop.merchant_id,
                    SGD_PRICE,
                    self.rng,
                    self.now,
                    buyer=buyer,
                )
                async with await connect(TEST_URL) as conn, transaction(conn):
                    paid = await pay(
                        conn,
                        quoted.session_id,
                        quoted.option,
                        "card",
                        "http://mor/c/back",
                        ACTOR,
                        self.now,
                        self.rng,
                    )
                assert isinstance(paid, Paying), paid
                await self._catch_up_but_shipping()
                waiting_id = await one_value(
                    self.worker,
                    "SELECT id FROM fake_vendor.psp_fake_payment"
                    " WHERE reference = %(reference)s"
                    " AND status = 'requires_action' ORDER BY id LIMIT 1",
                    {"reference": str(paid.attempt_id)},
                    str,
                )
                response = await self.control.post(
                    f"http://mor/_fake/psp/acct/payments/{waiting_id}/release",
                    json={"outcome": "paid", "push": "once"},
                )
                assert response.status_code == 200, response.text
                await self._catch_up_but_shipping()
            self.orders = len(lines)
            if pushes_first:
                await self._run_only(ConsumerName.SHIPMENT_CREATE)
                labelled = await self._bookings_the_carrier_labels()
                if labelled:
                    await self._answer_lost_then_pushed(labelled[0], then)
            for waiting in planned:
                await self._script_fault(waiting)

        self.run(step())

    # --- actions ---------------------------------------------------------

    @rule(data=strategies.data())
    def run_a_delivery(self, data: strategies.DataObject) -> None:
        candidate = self._draw(data, None)
        if candidate is None:
            return
        result = self.run(
            run_one(self.worker, self.http, ENV, KEYS, candidate, self.now, self.rng)
        )
        assert not isinstance(result, Failed), result

    @rule()
    def the_worker_catches_up(self) -> None:
        self.run(self._catch_up())

    @rule(data=strategies.data())
    def crash_inside_a_local_step(self, data: strategies.DataObject) -> None:
        candidate = self._draw(data, Local)
        if candidate is None:
            return
        self.met.add(f"crash in {candidate.consumer.value}")
        self.run(crash_in_a_local_step(candidate, self.now, self.rng))

    @rule(data=strategies.data(), with_call=strategies.booleans())
    def crash_around_an_effects_call(
        self, data: strategies.DataObject, with_call: bool
    ) -> None:
        candidate = self._draw(data, Effect)
        if candidate is None:
            return
        self.run(
            crash_around_a_call(
                candidate, with_call, self.http, self.network, self.now, self.rng
            )
        )

    @precondition(lambda self: self.run(self._bookings_due()) != [])
    @rule(data=strategies.data(), with_call=strategies.booleans())
    def crash_around_a_booking(
        self, data: strategies.DataObject, with_call: bool
    ) -> None:
        """Only drawn while a booking is due: the lost answer is the case
        the duplicate guard exists for."""
        candidate = data.draw(strategies.sampled_from(self.run(self._bookings_due())))
        self.met.add("crash around a booking")
        self.run(
            crash_around_a_call(
                candidate, with_call, self.http, self.network, self.now, self.rng
            )
        )

    @precondition(lambda self: self.run(self._bookings_due()) != [])
    @rule()
    def a_booking_answer_is_lost_and_the_worker_runs_on(self) -> None:
        """The carrier books and never answers, and the worker carries on:
        the resend, and on a `compensable` carrier the extra label and its
        cancel, all within the run where the other actions can meet them."""
        self.met.add("a booking answer lost")
        self.run(self._script_fault(PlannedFault("book", "timeout_after_work")))
        self.run(self._catch_up())

    @precondition(lambda self: self.run(self._bookings_the_carrier_labels()) != [])
    @rule(data=strategies.data(), then=strategies.sampled_from(THEN))
    def a_booking_answer_is_lost_and_the_carrier_pushes_first(
        self, data: strategies.DataObject, then: Then
    ) -> None:
        """The carrier books and never answers; before the booking is sent
        again, the parcel is picked up and the carrier says so. Only drawn
        while that booking makes a label: its address is not refused and no
        planned booking fault comes before this one. Under a
        `compensable` guard the label may never be ours: the resend's is
        kept. `then` builds the orders the match must survive
        (docs/design-shipments.md §7): `nothing` leaves the rest to the other
        actions; `decode` stores the event unmatched, its match still due;
        `decode and match` also runs that match, which finds no shipment, so
        only the label's own match can take the event on; `decode and book`
        sends the booking again instead, so both sides' matches are due once
        both have committed; `decode, book and match` then runs both."""
        candidate = data.draw(
            strategies.sampled_from(self.run(self._bookings_the_carrier_labels()))
        )
        self.run(self._answer_lost_then_pushed(candidate, then))

    @rule(
        data=strategies.data(),
        how=strategies.sampled_from(("next", "next", "all", "later")),
        push=strategies.sampled_from(PUSHES),
    )
    def the_carrier_releases_events(
        self, data: strategies.DataObject, how: str, push: str
    ) -> None:
        """What happened to a label, a cancelled one too: its next step, the rest of
        its script, or a later step out of turn; pushed once, twice or badly signed on
        a pushing account."""
        labels = self.run(self._labels_with_news())
        if not labels:
            return
        label = data.draw(strategies.sampled_from(labels))
        steps = _unreleased(label)
        body: dict[str, object] = {"tracking_number": label.tracking_number}
        if how == "all":
            body["all"] = True
        elif how == "later" and len(steps) > 1:
            body["step"] = data.draw(strategies.sampled_from(steps[1:]))
            self.met.add("a step released out of turn")
        if self.mode != CarrierTrackingMode.POLL:
            body["push"] = push
            if push == "twice":
                self.met.add("a push sent twice")
            if push == "bad_signature":
                self.met.add("a badly signed push")
        if self.dates_ahead and data.draw(strategies.booleans()):
            body["dated_ahead"] = True
            self.met.add("an event dated ahead")
        self.run(self._release(body))

    @precondition(lambda self: self.run(self._to_cancel()) != [])
    @rule(
        data=strategies.data(),
        actor=strategies.sampled_from(ASKERS),
        earlier=strategies.sampled_from(EARLIER),
        units=strategies.sampled_from((0, 0, 1, 2)),
        after=strategies.sampled_from(AFTER),
    )
    def an_order_is_cancelled(
        self,
        data: strategies.DataObject,
        actor: Actor,
        earlier: OrderRefundReason,
        units: int,
        after: After,
    ) -> None:
        """Wherever its shipment is. `units` were refunded before, for the reason
        `earlier`. `after`: what the worker does next."""
        order = data.draw(strategies.sampled_from(self.run(self._to_cancel())))
        if units > 0:
            self.run(self._refund_before(order, earlier, units))
        self.run(self._cancel(order, actor))
        self.run(self._follow(after))

    @precondition(
        lambda self: (
            self.cancels and self.run(self._bookings_the_carrier_labels()) != []
        )
    )
    @rule(data=strategies.data(), looked=strategies.booleans())
    def a_booking_answer_is_lost_and_its_order_cancelled(
        self, data: strategies.DataObject, looked: bool
    ) -> None:
        """The label it made is cancelled once we hear of it."""
        booking = data.draw(
            strategies.sampled_from(self.run(self._bookings_the_carrier_labels()))
        )
        waiting = self.run(self._to_cancel())
        found = [order for order in waiting if order.id == booking.aggregate_id]
        if not found:
            return

        async def step() -> None:
            await self._script_fault(PlannedFault("book", "timeout_after_work"))
            result = await run_one(
                self.worker, self.http, ENV, KEYS, booking, self.now, self.rng
            )
            assert not isinstance(result, Failed), result
            await self._cancel(found[0], ASKERS[0])
            if looked:
                self.now += timedelta(minutes=5)
                await self._catch_up()

        self.run(step())

    @precondition(lambda self: self.run(self._silent_labels()) != [])
    @rule(data=strategies.data(), looked=strategies.booleans())
    def an_order_is_cancelled_after_a_scan_we_have_not_heard_of(
        self, data: strategies.DataObject, looked: bool
    ) -> None:
        """Only the carrier can tell that it is too late."""
        label = data.draw(strategies.sampled_from(self.run(self._silent_labels())))
        body: dict[str, object] = {"tracking_number": label.tracking_number}
        if self.mode != CarrierTrackingMode.POLL:
            body["push"] = "bad_signature"
        self.run(self._release(body))
        self.run(self._cancel(label, ASKERS[0]))
        if looked:
            self.run(self._catch_up())

    @precondition(lambda self: self.run(left_to_people(self.worker)) != [])
    @rule(data=strategies.data())
    def a_person_asks_the_carrier(self, data: strategies.DataObject) -> None:
        waiting = self.run(left_to_people(self.worker))
        self.run(self._ask_the_carrier(data.draw(strategies.sampled_from(waiting))))

    @precondition(lambda self: self.run(self._cancelled_labels()) != [])
    @rule(data=strategies.data(), looked=strategies.booleans())
    def a_cancelled_label_is_scanned(
        self, data: strategies.DataObject, looked: bool
    ) -> None:
        """It was on the parcel already, and the carrier took it all the same."""
        label = data.draw(strategies.sampled_from(self.run(self._cancelled_labels())))
        body: dict[str, object] = {"tracking_number": label.tracking_number}
        self.run(self._release(body))
        if looked:
            self.run(self._catch_up())

    @precondition(lambda self: self.run(self._bound_to_fail()) != [])
    @rule(
        data=strategies.data(),
        reason=strategies.sampled_from(REASONS),
        then=strategies.sampled_from(CONFIRMED),
    )
    def a_parcel_never_arrives_and_a_person_refunds_it(
        self,
        data: strategies.DataObject,
        reason: UndeliveredReason,
        then: Confirmed,
    ) -> None:
        """The carrier tells the journey until it lost the parcel, brought it back or
        destroyed it. `then`: what follows on the person's reading of that."""
        label = data.draw(strategies.sampled_from(self.run(self._bound_to_fail())))
        self.run(self._never_arrives(label, reason, then))

    @precondition(lambda self: self.mode != CarrierTrackingMode.POLL)
    @rule()
    def the_carrier_redelivers_failed_pushes(self) -> None:
        self.run(self._redeliver())

    @precondition(lambda self: self.mode == CarrierTrackingMode.POLL)
    @rule(time=strategies.sampled_from(PASSING), looked=strategies.booleans())
    def time_passes(self, time: timedelta, looked: bool) -> None:
        """While a carrier is polled. `looked`: the worker does what is then
        due; without, it is late."""
        self.now += time
        if looked:
            self.run(self._catch_up())
            # How a polling ended is noted now: a correction or a rule run may
            # start it again.
            self.met |= self.run(polling_reached(self.worker))

    @precondition(lambda self: self.run(delivering_to_withdraw(self.worker)) != [])
    @rule(data=strategies.data())
    def a_delivery_is_withdrawn_as_its_window_closes(
        self, data: strategies.DataObject
    ) -> None:
        """A parcel delivered, polled until its return window closes, and the
        delivery corrected just before that last look. One rule walks it all:
        apart, its steps hardly ever line up."""
        parcel = data.draw(
            strategies.sampled_from(self.run(delivering_to_withdraw(self.worker)))
        )

        async def step() -> None:
            tracking_number = parcel.tracking_number
            await self._release({"tracking_number": tracking_number, "step": 2})
            self.now += POLL_INTERVAL
            await self._catch_up()
            async with await connect(TEST_URL) as conn, transaction(conn):
                shipment = await lock_shipment(conn, parcel.id)
            closes_at = shipment.return_window_ends_at
            if closes_at is None:
                return  # its fetch failed, or an event it stored waits
            self.now = max(self.now, closes_at)
            await self._release({"tracking_number": tracking_number, "step": 3})
            await self._catch_up()

        self.run(step())

    @precondition(lambda self: self.run(self._polls_started()) != [])
    @rule(data=strategies.data())
    def a_polled_label_booked_is_met_again(self, data: strategies.DataObject) -> None:
        """A rule of its own: among all handled facts it hardly ever came up."""
        started = self.run(self._polls_started())
        self.met.add("a polled label booked met again")
        self.run(
            meet_again(data.draw(strategies.sampled_from(started)), self.now, self.rng)
        )

    @precondition(lambda self: self.run(stopped(self.worker)) != [])
    @rule(data=strategies.data())
    def a_person_polls_again(self, data: strategies.DataObject) -> None:
        chosen = data.draw(strategies.sampled_from(self.run(stopped(self.worker))))
        self.met.add("stopped for want of news")
        self.met.add("polled again")
        self.run(self._poll_again(chosen))

    @precondition(lambda self: self.run(correctable(self.worker)) != [])
    @rule(data=strategies.data(), how=strategies.sampled_from(HOW_CORRECTED))
    def a_person_corrects(self, data: strategies.DataObject, how: HowCorrected) -> None:
        """What the carrier got wrong, as the staff page does it: shown first,
        then confirmed (docs/design-shipments.md §7, Corrections)."""
        shipment = data.draw(
            strategies.sampled_from(self.run(correctable(self.worker)))
        )
        change = self._draw_correction(data, shipment, how)
        if change is not None:
            self.run(self._correct(shipment.id, change))

    @precondition(lambda self: self.run(correctable(self.worker)) != [])
    @rule(
        data=strategies.data(),
        kind=strategies.sampled_from(KINDS),
        off=strategies.sampled_from(MISDATED),
        looked=strategies.booleans(),
    )
    def a_changed_rule_is_run_again(
        self,
        data: strategies.DataObject,
        kind: ShipmentEventKind,
        off: timedelta,
        looked: bool,
    ) -> None:
        """One event read as an older rule would have, then the rule as it is run
        again. `looked`: the worker does what the misreading brought first."""
        found = self.run(misreadings(self.worker, kind, off, self.now))
        if not found:
            return
        misreading = data.draw(strategies.sampled_from(found))
        self.run(self._run_rule_again(misreading, looked))

    @rule(data=strategies.data())
    def a_consumer_meets_its_fact_again(self, data: strategies.DataObject) -> None:
        """See payment_checks.meet_again."""
        handled = self.run(handled_locally(self.worker))
        if not handled:
            return
        chosen = data.draw(strategies.sampled_from(handled))
        self.met.add(f"met again: {chosen.consumer}")
        self.run(meet_again(chosen, self.now, self.rng))

    @precondition(lambda self: self.run(self._faults_waiting()) < 2)
    @rule(planned=strategies.sampled_from(FAULTS))
    def script_a_fault(self, planned: PlannedFault) -> None:
        self.run(self._script_fault(planned))

    @precondition(lambda self: self.network.refuse_next < 2)
    @rule()
    def refuse_the_next_connection(self) -> None:
        self.network.refuse_next += 1

    @rule(data=strategies.data())
    def a_person_books_again(self, data: strategies.DataObject) -> None:
        stuck = self.run(self._stuck())
        if not stuck:
            return
        self.run(self._book_again(data.draw(strategies.sampled_from(stuck))))

    @rule(seconds=strategies.integers(min_value=0, max_value=600))
    def clock_moves(self, seconds: int) -> None:
        self.now += timedelta(seconds=seconds)

    # --- checks ----------------------------------------------------------

    @invariant()
    def every_stored_moment_lies_within_the_run(self) -> None:
        self.run(check_moments(self.worker, T0, self.now, dated_ahead=self.dates_ahead))

    @invariant()
    def the_trace_holds_the_state(self) -> None:
        if replay.tracing():
            replay.write_table_digests(self.run(table_digests_async(self.worker)))

    @invariant()
    def the_payment_and_label_rules_hold(self) -> None:
        self.run(check_every_action(self.worker))
        self.run(check_labels(self.worker, self._account(), self.guard))
        self.run(check_events_routed(self.worker))
        self.run(check_statuses(self.worker))
        self.run(check_milestones(self.worker))
        self.run(check_polling(self.worker))
        self.run(check_rule_unchanged(self.worker, frozenset()))
        self.run(check_cancellations(self.worker))
        self.run(check_undelivered(self.worker))

    # --- helpers ---------------------------------------------------------

    def _account(self) -> CarrierAccountId:
        assert self.account_id is not None  # made by the deep start
        return self.account_id

    async def _to_cancel(self) -> list[Cancellable]:
        return await not_asked(self.worker) if self.cancels else []

    async def _cancel(self, order: Cancellable, actor: Actor) -> None:
        async with await connect(TEST_URL) as conn:
            asked = await ask(conn, order.id, actor, self.now, self.rng)
        if isinstance(asked, OnItsWay):
            self.met.add("asked with the parcel on its way")

    async def _refund_before(
        self, order: Cancellable, reason: OrderRefundReason, units: int
    ) -> None:
        async with await connect(TEST_URL) as conn:
            await refund_before(conn, order.order_id, reason, units, self.now, self.rng)

    async def _cancelled_labels(self) -> list[_Tracked]:
        """Ours, with nothing scanned at the carrier."""
        return await fetch_all(
            self.worker,
            """
            SELECT s.tracking_number FROM shipment s
            WHERE s.booking_state = 'cancelled' AND s.tracking_number IS NOT NULL
              AND NOT EXISTS (SELECT 1 FROM fake_vendor.carrier_track_event e
                              WHERE e.tracking_number = s.tracking_number)
            ORDER BY s.tracking_number, s.id
            """,
            {},
            _Tracked,
        )

    async def _bound_to_fail(self) -> list[_FakeLabel]:
        """The labels of orders that stand, whose script has a step at which the
        carrier has lost, returned or destroyed the parcel, not all told yet."""
        async with self.worker.cursor(row_factory=class_row(_FakeLabel)) as cur:
            await cur.execute(
                """
                SELECT c.tracking_number, c.script::text AS script,
                       array(SELECT e.step FROM fake_vendor.carrier_track_event e
                             WHERE e.tracking_number = c.tracking_number
                             ORDER BY e.step) AS released
                FROM fake_vendor.carrier_shipment c
                JOIN shipment s ON s.tracking_number = c.tracking_number
                WHERE s.booking_state = 'labelled'
                  AND c.script IN ('lost', 'found', 'destroyed', 'return')
                ORDER BY c.tracking_number, s.id
                """
            )
            labels = await cur.fetchall()
        found: list[_FakeLabel] = []
        for label in labels:
            if _unreleased(label):
                found.append(label)
        return found

    async def _told(self, label: _FakeLabel, step: int) -> None:
        """And taken in: a poll reads the page, and the next one what came of it."""
        await self._release({"tracking_number": label.tracking_number, "step": step})
        for _ in range(2):
            self.now += timedelta(hours=12)
            await self._catch_up()

    async def _never_arrives(
        self, label: _FakeLabel, reason: UndeliveredReason, then: Confirmed
    ) -> None:
        script = SCRIPTS[_script(label.script)]
        turns_up = script[-1] == "delivered"
        for step in _unreleased(label):
            if not (turns_up and step == len(script) - 1):
                await self._told(label, step)
        failed: Failing | None = None
        for order in await undelivered_orders(self.worker):
            if order.tracking_number == label.tracking_number:
                failed = order
        if failed is None:
            return  # corrected before, delivered, or polled no more
        if turns_up and then == "it turned up first":
            await self._told(label, len(script) - 1)
        async with await connect(TEST_URL) as conn:
            self.met |= await confirm(conn, failed, reason, self.now, self.rng)
            if then == "sent twice":
                self.met |= await confirm(conn, failed, reason, self.now, self.rng)
        if turns_up and then == "it turns up":
            await self._told(label, len(script) - 1)

    async def _refund_the_undelivered(self) -> None:
        """A person, everyone on the staff list."""
        async with await connect(TEST_URL) as conn:
            for order in await undelivered_orders(conn):
                await confirm(conn, order, REASONS[0], self.now, self.rng)

    async def _follow(self, after: After) -> None:
        if await follow(self.worker, self.http, after, self.now, self.rng):
            self.met.add(CRASHED)

    async def _ask_the_carrier(self, waiting: ByHand) -> None:
        async with await connect(TEST_URL) as conn:
            await ask_the_carrier(conn, self.control, waiting, self.now, self.rng)

    async def _silent_labels(self) -> list[Cancellable]:
        return await silent_labels(self.worker) if self.cancels else []

    async def _catch_up_but_shipping(self) -> None:
        for _ in range(100):
            due: list[Candidate] = []
            for candidate in await find_candidates(self.worker, self.now, 50):
                if candidate.consumer not in HELD_BACK:
                    due.append(candidate)
            if not due:
                return
            for candidate in due:
                result = await run_one(
                    self.worker, self.http, ENV, KEYS, candidate, self.now, self.rng
                )
                assert not isinstance(result, Failed), result
        raise AssertionError("the worker never caught up")

    async def _catch_up(self) -> None:
        for _ in range(100):
            candidates = await find_candidates(self.worker, self.now, 50)
            if not candidates:
                return
            for candidate in candidates:
                result = await run_one(
                    self.worker, self.http, ENV, KEYS, candidate, self.now, self.rng
                )
                assert not isinstance(result, Failed), result
        raise AssertionError("the worker never caught up")

    async def _script_fault(self, planned: PlannedFault) -> None:
        response = await self.control.post(
            "http://mor/_fake/carrier/faults",
            json={"operation": planned.operation, "fault": planned.fault},
        )
        assert response.status_code == 204, response.text

    async def _faults_waiting(self) -> int:
        return await one_value(
            self.worker,
            "SELECT count(*)::int FROM fake_vendor.carrier_fault",
            {},
            int,
        )

    async def _stuck(self) -> list[ShipmentId]:
        shipments = await fetch_all(
            self.worker,
            "SELECT id FROM shipment"
            " WHERE booking_state IN ('label_failed', 'needs_person')"
            " ORDER BY (SELECT min(o.seq) FROM outbox o"
            "           WHERE o.aggregate_id = shipment.id), id",
            {},
            _StuckShipment,
        )
        return [shipment.id for shipment in shipments]

    async def _book_again(self, shipment_id: ShipmentId) -> None:
        async with await connect(TEST_URL) as conn, transaction(conn):
            await book_again(conn, shipment_id, ACTOR, self.now, self.rng)

    def _draw_correction(
        self, data: strategies.DataObject, shipment: Correctable, how: HowCorrected
    ) -> Change | None:
        match how:
            case "state":
                ago = data.draw(strategies.sampled_from((0, 1, 24, 24 * 20)))
                return State(
                    data.draw(strategies.sampled_from(STATABLE)),
                    max(self.now - timedelta(hours=ago), shipment.created_at),
                )
            case "turn":
                changes = self.run(turns(self.worker, shipment.id))
            case "undo":
                changes = self.run(undoing(self.worker, shipment.id))
        if not changes:
            return None
        return data.draw(strategies.sampled_from(changes))

    async def _correct(self, shipment_id: ShipmentId, change: Change) -> None:
        async with await connect(TEST_URL) as conn, transaction(conn):
            shipment = await read_shipment(conn, shipment_id)
            assert shipment is not None
            outcome = await preview_correction(conn, shipment, change, ACTOR, self.now)
            assert isinstance(outcome, Outcome), (change, outcome)
            corrected = await correct(
                conn,
                shipment_id,
                change,
                "the carrier called",
                shown_as(outcome),
                ACTOR,
                self.now,
                self.rng,
            )
            assert corrected == Corrected(outcome.number)
            await check_outcome(conn, shipment_id, outcome)
        self.met |= reached_by(change, outcome)

    async def _run_rule_again(self, misreading: Misreading, looked: bool) -> None:
        shipment_id = misreading.shipment_id
        async with await connect(TEST_URL) as conn:
            async with transaction(conn):
                before = await lock_shipment(conn, shipment_id)
                await record_run(
                    conn,
                    before,
                    (misreading.reading,),
                    "an older rule",
                    ACTOR,
                    self.now,
                    self.rng,
                )
            await check_statuses(conn)
            await check_milestones(conn)
            await check_polling(conn)
            if looked:
                await self._catch_up()
            async with transaction(conn):
                found = await run_rule(
                    conn, shipment_id, "a changed rule", ACTOR, self.now, self.rng
                )
                self.met |= await check_put_right(conn, misreading, found)
                after = await lock_shipment(conn, shipment_id)
        if not looked:
            assert after.tracking_status == before.tracking_status, (before, after)
            window_ends_at = before.return_window_ends_at
            assert after.return_window_ends_at == window_ends_at, (before, after)

    async def _polls_started(self) -> list[StoredDelivery]:
        """The handled bookings of labels on a carrier we poll."""
        if self.mode != CarrierTrackingMode.POLL:
            return []
        found: list[StoredDelivery] = []
        for delivery in await handled_locally(self.worker):
            if delivery.consumer == ConsumerName.SHIPMENT_TRACKING_START:
                found.append(delivery)
        return found

    async def _poll_again(self, shipment_id: ShipmentId) -> None:
        async with await connect(TEST_URL) as conn, transaction(conn):
            again = await poll_again(conn, shipment_id, ACTOR, self.now, self.rng)
        assert again == PolledAgain()

    def _draw(
        self, data: strategies.DataObject, kind: type[Local] | type[Effect] | None
    ) -> Candidate | None:
        found = self.run(find_candidates(self.worker, self.now, 50))
        if kind is not None:
            found = [c for c in found if isinstance(consumer_kind(c.consumer), kind)]
        if not found:
            return None
        return data.draw(strategies.sampled_from(found))

    async def _bookings_due(self) -> list[Candidate]:
        found: list[Candidate] = []
        for candidate in await find_candidates(self.worker, self.now, 50):
            if candidate.consumer == ConsumerName.CARRIER_BOOK:
                found.append(candidate)
        return found

    async def _bookings_the_carrier_labels(self) -> list[Candidate]:
        """The due bookings that would reach the carrier and make a label:
        none while a connection is to be refused or a booking or lookup
        fault waits (the next booking meets it first), and none for a
        shipment already labelled or failed, or a refused address."""
        if self.network.refuse_next:
            return []
        faults = await one_value(
            self.worker,
            "SELECT count(*)::int FROM fake_vendor.carrier_fault"
            " WHERE operation IN ('book', 'find')",
            {},
            int,
        )
        if faults:
            return []
        found: list[Candidate] = []
        for candidate in await self._bookings_due():
            labels = await one_value(
                self.worker,
                "SELECT count(*)::int FROM shipment s"
                " JOIN checkout_address a ON a.id = s.receiver_address_id"
                " WHERE s.id = %(shipment)s AND s.booking_state = 'booking'"
                "   AND a.line1 <> %(refused)s",
                {
                    "shipment": candidate.aggregate_id,
                    "refused": REFUSED_LINE,
                },
                int,
            )
            if labels:
                found.append(candidate)
        return found

    async def _answer_lost_then_pushed(self, candidate: Candidate, then: Then) -> None:
        """See a_booking_answer_is_lost_and_the_carrier_pushes_first."""
        self.met.add("a booking answer lost")
        await self._script_fault(PlannedFault("book", "timeout_after_work"))
        result = await run_one(
            self.worker, self.http, ENV, KEYS, candidate, self.now, self.rng
        )
        assert not isinstance(result, Failed), result
        # One parcel, so one label of those its bookings made.
        for tracking_number in (await self._labels_not_ours(candidate))[:1]:
            if self.mode != CarrierTrackingMode.POLL:
                self.met.add("an event pushed before its label was ours")
            await self._release({"tracking_number": tracking_number})
        if then == "nothing":
            return
        await self._run_only(ConsumerName.CARRIER_INBOX_DECODE)
        match then:
            case "decode":
                pass
            case "decode and match":
                if self.mode != CarrierTrackingMode.POLL:
                    self.met.add("an event's match before its label")
                await self._run_only(ConsumerName.CARRIER_EVENT_MATCH)
            case "decode and book":
                await self._book_when_due()
            case "decode, book and match":
                await self._book_when_due()
                await self._run_only(ConsumerName.CARRIER_EVENT_MATCH)

    async def _run_only(self, consumer: ConsumerName) -> None:
        """Run the due deliveries of one consumer only, once each."""
        for candidate in await find_candidates(self.worker, self.now, 50):
            if candidate.consumer != consumer:
                continue
            result = await run_one(
                self.worker, self.http, ENV, KEYS, candidate, self.now, self.rng
            )
            assert not isinstance(result, Failed), result

    async def _book_when_due(self) -> None:
        """The clock to the open bookings' retry, never back, and only the
        bookings run."""
        due = await one_value(
            self.worker,
            "SELECT coalesce(max(not_before), %(now)s) FROM outbox_delivery"
            " WHERE consumer = 'carrier_book' AND handled_at IS NULL",
            {"now": self.now},
            datetime,
        )
        self.now = max(self.now, due)
        await self._run_only(ConsumerName.CARRIER_BOOK)

    async def _release(self, body: dict[str, object]) -> None:
        response = await self.control.post(f"{self.base}/events/release", json=body)
        assert response.status_code == 200, response.text

    async def _redeliver(self) -> None:
        response = await self.control.post(f"{self.base}/events/redeliver", json={})
        assert response.status_code == 200, response.text

    async def _labels_with_news(self) -> list[_FakeLabel]:
        """Labels at the fake with steps not released yet, ours or not (an extra
        label, one whose booking answer was lost, a cancelled one): but one parcel
        goes by one label, so not while the carrier has it under another."""
        async with self.worker.cursor(row_factory=class_row(_FakeLabel)) as cur:
            await cur.execute(
                """
                SELECT c.tracking_number, c.script::text AS script,
                       array(SELECT e.step FROM fake_vendor.carrier_track_event e
                             WHERE e.tracking_number = c.tracking_number
                             ORDER BY e.step) AS released
                FROM fake_vendor.carrier_shipment c
                WHERE c.account = 'acct'
                  AND (c.state = 'cancelled' OR NOT EXISTS (
                    SELECT 1 FROM fake_vendor.carrier_shipment other
                    JOIN fake_vendor.carrier_track_event e
                      ON e.tracking_number = other.tracking_number
                    WHERE other.reference = c.reference AND other.state = 'live'
                      AND other.tracking_number <> c.tracking_number))
                ORDER BY c.tracking_number
                """
            )
            labels = await cur.fetchall()
        with_news: list[_FakeLabel] = []
        for label in labels:
            if _unreleased(label):
                with_news.append(label)
        return with_news

    async def _labels_not_ours(self, candidate: Candidate) -> list[str]:
        """Live labels the fake holds for the booking's shipment that no
        shipment has as its own (yet)."""
        async with self.worker.cursor(row_factory=class_row(_Tracked)) as cur:
            await cur.execute(
                """
                SELECT c.tracking_number FROM fake_vendor.carrier_shipment c
                WHERE c.reference = %(reference)s AND c.state = 'live'
                  AND NOT EXISTS (SELECT 1 FROM shipment s
                                  WHERE s.tracking_number = c.tracking_number)
                  AND NOT EXISTS (
                    SELECT 1 FROM fake_vendor.carrier_shipment any_of
                    JOIN fake_vendor.carrier_track_event e
                      ON e.tracking_number = any_of.tracking_number
                    WHERE any_of.reference = c.reference AND any_of.state = 'live')
                ORDER BY c.tracking_number
                """,
                {"reference": str(candidate.aggregate_id)},
            )
            found = await cur.fetchall()
        numbers: list[str] = []
        for label in found:
            numbers.append(label.tracking_number)
        return numbers

    async def _reached(self) -> set[str]:
        reached = await reach.facts_sent(self.worker) & set(MILESTONES)
        labelled = await one_value(
            self.worker,
            "SELECT count(*)::int FROM shipment WHERE booking_state = 'labelled'",
            {},
            int,
        )
        if labelled:
            reached.add(f"labelled: {self.guard.value}")
        cancelled = await one_value(
            self.worker,
            "SELECT count(*)::int FROM carrier_request"
            " WHERE operation = 'cancel' AND state = 'succeeded'",
            {},
            int,
        )
        if cancelled:
            reached.add("an extra label cancelled")
        if self.orders >= 2:
            reached.add("several shipments")
        reached |= await tracking_reached(self.worker, self.mode)
        reached |= await polling_reached(self.worker)
        return reached | (self.met & set(MILESTONES))

    async def _drain_and_check(self) -> None:
        async with transaction(self.worker):
            await carrier_faults_off(self.worker)
        self.network.refuse_next = 0
        for _ in range(10):
            self.now += timedelta(minutes=5)
            await self._catch_up()
        await check_every_action(self.worker)
        await check_labels(self.worker, self._account(), self.guard)
        await check_drained(self.worker)
        # Not one shipment left booking; a person books the stuck ones again
        # (on a carrier without keys, after checking it holds no label).
        for stuck in await self._stuck():
            await self._book_again(stuck)
        for waiting in await left_to_people(self.worker):
            await self._ask_the_carrier(waiting)
        for _ in range(10):
            self.now += timedelta(minutes=5)
            await self._catch_up()
        await check_labels(self.worker, self._account(), self.guard)
        ended = await check_every_booking_ended(self.worker, self._account())
        assert ended == self.orders
        await check_cancellations(self.worker)
        await check_refunds(self.worker, ())
        await check_refunds_ended(self.worker, ())

        # What the carrier said reaches us: pushes that failed are sent
        # again, and a person has every stopped shipment polled again. Two
        # rounds: a poll reads the page, and the next one what came of it.
        if self.mode != CarrierTrackingMode.POLL:
            await self._redeliver()
        for shipment_id in await stopped(self.worker):
            await self._poll_again(shipment_id)
        for _ in range(3):
            self.now += timedelta(days=1)
            await self._catch_up()
        await check_events_routed(self.worker)
        await check_milestones(self.worker)
        await check_tracking_drained(self.worker, self._account(), self.mode)
        await check_polling(self.worker)
        # Months pass without news: every polling ends.
        self.now += timedelta(days=46)
        await self._catch_up()
        await check_polling(self.worker)
        await check_polling_ended(self.worker)
        await check_cancellations(self.worker)
        await check_cancelled_drained(self.worker)
        await self._refund_the_undelivered()
        await self._catch_up()
        await check_undelivered_drained(self.worker)
        await check_refunds(self.worker, ())
        await check_refunds_ended(self.worker, ())
        await check_tracking_drained(self.worker, self._account(), self.mode)
        await check_moments(self.worker, T0, self.now, dated_ahead=self.dates_ahead)
        if replay.tracing():
            replay.write_table_digests(await table_digests_async(self.worker))


def test_every_paid_order_gets_one_label_and_its_events_through_faults_and_crashes(
    migrated_test_database: str,
    hypothesis_profile: Profile,
) -> None:
    TALLY.clear()
    machine_settings = settings(deadline=None)

    def one_round(each: rounds.Round) -> None:
        replay.run_machine(ShipmentFlow, machine_settings, each=each)

    rounds.run(
        "shipment-flow",
        MILESTONES,
        TALLY,
        one_round,
        examples=examples(hypothesis_profile, 30),
        reach_dir=reach.REACH_DIR,
    )
