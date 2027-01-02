"""Refunds (docs/design-refunds.md §11) as a Hypothesis state machine against mor_test,
the fake PSP and the worker: from what an order's units are worth to the PSP's last word
and its settlement.

The run starts deep: one or two buyers have paid, each order with its invoice or still
without, or beside a capture the PSP made after the attempt had ended. The account's
wiring is drawn: how news arrives, its duplicate guard, whether refunds are paid at
once or stay pending, whether it gives parts back, how it settles.
Actions: units are refunded for any reason, right or wrong, once or twice; the buyer's
bank ends a pending refund, or the money comes back days later; a person looks at the
PSP and tries a stuck refund again, by a form that may be old or go out twice; a person
refunds on the PSP's own dashboard; the PSP fails, or a call for a refund is still on
its way when we give up on it and arrives later; the PSP sends every event again, and
cuts a settlement; run a delivery, crash a refund step, or let one meet its fact again;
the clock moves.

A model beside it holds the units asked back and the tries a person was granted. After
every action, the rules in payment_checks.py and refund_checks.py. After draining with
faults off and a person trying again what the PSP can still pay: each buyer has their
money once, each refund its credit note, and `psp_clearing` is empty but for what
settled lines a person has to look at.
"""

import asyncio
import random
from collections import Counter
from collections.abc import Coroutine
from dataclasses import dataclass
from datetime import timedelta
from typing import Literal

from fuzz_check import replay
from hypothesis import settings, strategies
from hypothesis.stateful import (
    RuleBasedStateMachine,
    initialize,
    invariant,
    precondition,
    rule,
)
from postgresql_kit.connection import transaction
from postgresql_kit.rows import fetch_all, has_row

from mor.db.connect import Connection, connect
from mor.ids import OrderId, RefundId
from mor.messaging.delivery import Candidate
from mor.messaging.guard import DuplicateGuard
from mor.messaging.routing import ConsumerName
from mor.messaging.worker import find_candidates
from mor.money.amount import Money
from mor.orders.store import lock_order
from mor.psp.port import CaptureMode, SettlementMode, StatusMode
from mor.refunds.records import OrderRefundReason, RefundReason
from mor.refunds.requests import (
    DisputeOpen,
    NotRefundable,
    NotStuck,
    RefundMade,
    RefundUnits,
    TriedAgain,
    TriedSince,
    request_refund,
)
from mor.settlement.fetch import start_settlement_reading
from tests.budget import Profile, examples
from tests.flow import reach
from tests.flow.payment_checks import (
    catch_up,
    check_drained,
    check_every_action,
    check_settlement_drained,
    crash_in_a_local_step,
    handled_of,
    meet_again,
    psp_faults_waiting,
)
from tests.flow.refund_actions import (
    KINDS,
    KINDS_ONCE,
    PRICES,
    PUSHES,
    REFUND_CALLS,
    REFUND_FAULTS,
    REFUND_LOCAL_STEPS,
    Kind,
    Push,
    Refunding,
    a_held_call_arrives,
    books_but,
    cut,
    dashboard_refund,
    drain_refunds,
    end_refund,
    refunds_there,
    run_only,
    script_fault,
    send_events_again,
    send_try_again,
    stuck_refunds,
    take_payment,
)
from tests.flow.refund_checks import (
    REFUND_REACHED,
    check_refunds,
    check_refunds_drained,
    refunds_reached,
)
from tests.flow.run_rng import run_rngs
from tests.flow.settlement_checks import lines_waiting
from tests.helpers import (
    TEST_URL,
    crash_around_a_call,
    deliver,
    due_of,
    empty_tables,
    trace_state,
    wire,
)
from tests.payments.support import ACTOR, Wiring, make_shop
from tests.run_clock import RUN_START, check_moments


REASONS: tuple[OrderRefundReason, ...] = (
    RefundReason.WITHDRAWAL,
    RefundReason.DEFECTIVE,
    RefundReason.NOT_AS_DESCRIBED,
    RefundReason.CANCELLED,
    RefundReason.LOST,
    RefundReason.UNDELIVERABLE,
)
# What the start leaves for the run's steps, once a second capture is heard of.
LEFT_DUE = (ConsumerName.INVOICE_ISSUE, ConsumerName.REFUND_SECOND_CAPTURE)
CREATE_ONLY = (ConsumerName.PSP_REFUND_CREATE,)
# A thin notice is fetched before its events are applied.
NEWS_ONLY = (
    ConsumerName.PSP_INBOX_DECODE,
    ConsumerName.PSP_REFUND_POLL,
    ConsumerName.REFUND_EVENT_APPLY,
)
SETTLEMENT_ONLY = (
    ConsumerName.PSP_SETTLEMENT_FETCH,
    ConsumerName.PSP_INBOX_DECODE,
    ConsumerName.SETTLEMENT_LINE_BOOK,
)
# When a call we gave up on arrives.
type Arrives = Literal[
    "before a person looks", "before the next try", "after the next try"
]
# Some runs start with one: left to the rules, a refund is hardly ever paid twice.
SLOW_FIRST: tuple[Arrives | None, ...] = (
    *(None,) * 10,
    "before a person looks",
    "after the next try",
)
LOOKUP_FAULTS = ("fail_500", "timeout_after_work")
MILESTONES = (
    *REFUND_REACHED,
    "refund_failed",
    "refund_needs_person",
    "refund refused: more_than_left",
    "refund refused: not_everything",
    "refund refused: whole_only",
    "asked before the invoice",
    "a form sent twice",
    "a stale form",
    "a person saw it paid at the psp",
    "a late call arrived",
    "an older try held the next one back",
    "a refund made on the dashboard",
    "a refund's line waited",
    "crash around psp_refund_create",
    "crash around psp_refund_poll",
    "crash in refund_second_capture",
    "crash in refund_event_apply",
    "crash in credit_note_issue",
    "crash in settlement_line_book",
    "met again: refund_second_capture",
    "met again: refund_event_apply",
    "met again: credit_note_issue",
    "met again: settlement_line_book",
)
TALLY: Counter[str] = Counter()


@dataclass(frozen=True)
class _OrderRow:
    id: OrderId
    invoiced: bool


@dataclass(frozen=True, kw_only=True)
class _UnitRow:
    order_id: OrderId
    line_no: int
    quantity: int


@dataclass(frozen=True, kw_only=True)
class _MadeRow:
    id: RefundId
    order_id: OrderId | None
    tries: int


class RefundFlow(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.loop = asyncio.new_event_loop()
        self.run(empty_tables(TEST_URL))
        self.clock = [RUN_START]
        self.rng: random.Random  # drawn by the run's first action
        wired = wire(TEST_URL, lambda: self.clock[0], lambda: self.rng)
        self.wired = wired
        self.worker: Connection = self.run(connect(TEST_URL))
        self.world: Refunding  # made by the run's first action
        self.started = False
        self.partial = True
        # The model: units not asked back yet, of each line of each order, and the
        # tries each refund was granted.
        self.left: dict[OrderId, list[int]] = {}
        self.untouched: set[OrderId] = set()
        self.tries: dict[RefundId, int] = {}
        self.met: set[str] = set()

    def run[T](self, step: Coroutine[object, object, T]) -> T:
        return self.loop.run_until_complete(step)

    def teardown(self) -> None:
        try:
            if self.started:
                self.run(self._drain_and_check())
                reach.record(TALLY, self.run(self._reached()))
        finally:
            self.run(self.wired.http.aclose())
            self.run(self.wired.control.aclose())
            self.run(self.worker.close())
            self.loop.close()

    # --- the deep start --------------------------------------------------

    @initialize(
        data=strategies.data(),
        rng=run_rngs(),
        status_mode=strategies.sampled_from(list(StatusMode)),
        capture_mode=strategies.sampled_from(
            (CaptureMode.SALE, CaptureMode.SALE, CaptureMode.AUTHORISE_CAPTURE)
        ),
        guard=strategies.sampled_from(
            (DuplicateGuard.VENDOR_CONSTRAINT, DuplicateGuard.NONE)
        ),
        settlement_mode=strategies.sampled_from(list(SettlementMode)),
        pending=strategies.booleans(),
        partial=strategies.sampled_from((True, True, True, False)),
        buyers=strategies.integers(1, 2),
        cut_first=strategies.booleans(),
        heard=strategies.booleans(),
        asked_first=strategies.sampled_from((0, 1, 1, 1)),
        slow_first=strategies.sampled_from(SLOW_FIRST),
    )
    def buyers_have_paid(
        self,
        data: strategies.DataObject,
        rng: random.Random,
        status_mode: StatusMode,
        capture_mode: CaptureMode,
        guard: DuplicateGuard,
        settlement_mode: SettlementMode,
        pending: bool,
        partial: bool,
        buyers: int,
        cut_first: bool,
        heard: bool,
        asked_first: int,
        slow_first: Arrives | None,
    ) -> None:
        """`heard`: a second capture is known, and its refund due. `asked_first`: the
        units of the first order's first line that go back at once. `slow_first`: one
        does, at a PSP without keys that gives parts back, and when its call arrives."""
        if slow_first is not None:
            guard = DuplicateGuard.NONE
            partial = True
            asked_first = 1
        self.rng = rng
        self.partial = partial
        once = status_mode == StatusMode.POLL or capture_mode != CaptureMode.SALE
        kinds: list[Kind] = []
        prices: list[Money] = []
        lines: list[int] = []
        methods: list[str] = []
        for _ in range(buyers):
            kinds.append(
                data.draw(strategies.sampled_from(KINDS_ONCE if once else KINDS))
            )
            prices.append(data.draw(strategies.sampled_from(PRICES)))
            lines.append(data.draw(strategies.integers(1, 2)))
            methods.append(data.draw(strategies.sampled_from(("card", "card", "qr"))))

        async def step() -> None:
            shop = await make_shop(
                TEST_URL,
                self.wired.control,
                Wiring(
                    status_mode=status_mode,
                    capture_mode=capture_mode,
                    guard=guard,
                    settlement_mode=settlement_mode,
                    refunds="pending" if pending else "at_once",
                    partial_refunds=partial,
                ),
                rng,
            )
            self.world = Refunding(
                http=self.wired.http,
                control=self.wired.control,
                network=self.wired.network,
                clock=self.clock,
                rng=rng,
                shop=shop,
                keyed=guard == DuplicateGuard.VENDOR_CONSTRAINT,
                late=set(),
            )
            for buyer in range(buyers):
                await take_payment(
                    self.worker,
                    self.world,
                    kinds[buyer],
                    prices[buyer],
                    lines[buyer],
                    methods[buyer],
                )
            if heard:
                await books_but(self.worker, self.world, LEFT_DUE)
            if cut_first:
                # Paid out before anything goes back.
                await cut(self.world)
            async with transaction(self.worker):
                await start_settlement_reading(
                    self.worker, shop.account.id, ACTOR, self.clock[0], rng
                )
            for unit in await self._units():
                self.left.setdefault(unit.order_id, []).append(unit.quantity)
                self.untouched.add(unit.order_id)
            if asked_first > 0 and self.left != {}:
                order_id = min(self.left)
                units = [0] * len(self.left[order_id])
                units[0] = asked_first
                await self._refund(order_id, units, RefundReason.WITHDRAWAL)

        self.run(step())
        self.started = True
        if slow_first is not None:
            self._a_slow_call_arrives_late(slow_first)

    # --- asking for money back --------------------------------------------

    @precondition(lambda self: self.left != {})
    @rule(
        data=strategies.data(),
        reason=strategies.sampled_from(REASONS),
        all_left=strategies.booleans(),
        twice=strategies.sampled_from((False, False, True)),
    )
    def units_are_refunded(
        self,
        data: strategies.DataObject,
        reason: OrderRefundReason,
        all_left: bool,
        twice: bool,
    ) -> None:
        """Up to one more of a line than it ever had."""
        order_id = data.draw(strategies.sampled_from(sorted(self.left)))
        left = self.left[order_id]
        units: list[int] = list(left)
        if not all_left:
            units = []
            for _ in left:
                units.append(data.draw(strategies.sampled_from((0, 1, 1, 2, 3))))
        self.run(self._refund(order_id, units, reason))
        if twice:
            self.run(self._refund(order_id, units, reason))

    async def _refund(
        self, order_id: OrderId, units: list[int], reason: OrderRefundReason
    ) -> None:
        """The model says what is taken, and which refusals are right."""
        left = self.left[order_id]
        refusals: set[str] = set()
        if sum(units) == 0:
            refusals.add("no_units")
        everything = units == left
        if any(asked > had for asked, had in zip(units, left, strict=True)):
            refusals.add("more_than_left")
        if reason == RefundReason.CANCELLED and not everything:
            refusals.add("not_everything")
        whole = everything and order_id in self.untouched
        if not self.partial and not whole:
            refusals.add("whole_only")
        wanted: list[RefundUnits] = []
        for line_no, quantity in enumerate(units):
            if quantity > 0:
                wanted.append(RefundUnits(line_no, quantity))
        async with transaction(self.worker):
            order = await lock_order(self.worker, order_id)
            made = await request_refund(
                self.worker, order, reason, wanted, ACTOR, self.clock[0], self.rng
            )
        match made:
            case NotRefundable(reason=why):
                assert why in refusals, (made, units, left)
                self.met.add(f"refund refused: {why}")
            case RefundMade(refund_id=refund_id):
                assert refusals == set(), (made, refusals)
                for line_no, quantity in enumerate(units):
                    left[line_no] -= quantity
                self.untouched.discard(order_id)
                self.tries[refund_id] = 1
                for known in await self._orders():
                    if known.id == order_id and not known.invoiced:
                        self.met.add("asked before the invoice")

    @precondition(lambda self: self.run(stuck_refunds(self.worker)) != [])
    @rule(
        data=strategies.data(),
        form=strategies.sampled_from(("fresh", "fresh", "stale", "twice")),
    )
    def a_person_tries_again(self, data: strategies.DataObject, form: str) -> None:
        """They look at the PSP first, and leave one alone that it paid."""
        stuck = data.draw(strategies.sampled_from(self.run(stuck_refunds(self.worker))))
        if stuck.standing > 0:
            self.met.add("a person saw it paid at the psp")
            return
        if form == "stale" and stuck.tries > 1:
            sent = self._try_again(stuck.id, stuck.tries - 1)
            assert sent == TriedSince(stuck.tries), sent
            self.met.add("a stale form")
            return
        sent = self._try_again(stuck.id, stuck.tries)
        assert sent == TriedAgain(stuck.tries + 1), sent
        self.tries[stuck.id] = stuck.tries + 1
        if form == "twice":
            again = self._try_again(stuck.id, stuck.tries)
            assert isinstance(again, NotStuck), again
            self.met.add("a form sent twice")

    @precondition(lambda self: self.run(stuck_refunds(self.worker)) != [])
    @rule(data=strategies.data())
    def the_next_try_fails_too_and_the_old_form_is_sent(
        self, data: strategies.DataObject
    ) -> None:
        """Walked whole: a second try rarely ends badly by itself."""
        stuck = data.draw(strategies.sampled_from(self.run(stuck_refunds(self.worker))))
        if stuck.standing > 0:
            return
        sent = self._try_again(stuck.id, stuck.tries)
        assert sent == TriedAgain(stuck.tries + 1), sent
        self.tries[stuck.id] = stuck.tries + 1
        self.run(run_only(self.worker, self.world, REFUND_CALLS))
        for status in ("pending", "succeeded"):
            for theirs in self.run(refunds_there(self.worker, status)):
                self.run(end_refund(self.world, theirs, "failed", "once"))
        self.run(books_but(self.worker, self.world, ()))
        again = self._try_again(stuck.id, stuck.tries)
        if isinstance(again, TriedSince):
            self.met.add("a stale form")
        else:
            assert isinstance(again, NotStuck), again

    @precondition(lambda self: not self.world.keyed and self._due(CREATE_ONLY) != [])
    @rule(
        arrives=strategies.sampled_from(
            (
                "before a person looks",
                "before the next try",
                "before the next try",
                "after the next try",
            )
        )
    )
    def a_slow_call_arrives_after_we_gave_up(self, arrives: Arrives) -> None:
        self._a_slow_call_arrives_late(arrives)

    def _a_slow_call_arrives_late(self, arrives: Arrives) -> None:
        """Walked whole: the call is not answered, the PSP does not show its refund, and
        it arrives at last. A person who looks then sees it paid. When that is before
        the next try goes out, the next one is held back, and sent only once the first
        one's money came back. After it, the buyer's bank pays both."""
        self.world.network.hold_next_refund = True
        for _ in range(3):
            self.run(run_only(self.worker, self.world, CREATE_ONLY))
            self.clock[0] += timedelta(minutes=5)
        if not self.world.network.held:
            return
        if arrives != "before a person looks":
            for stuck in self.run(stuck_refunds(self.worker)):
                if stuck.standing == 0:
                    sent = self._try_again(stuck.id, stuck.tries)
                    assert sent == TriedAgain(stuck.tries + 1), sent
                    self.tries[stuck.id] = stuck.tries + 1
        if arrives == "after the next try":
            self.run(run_only(self.worker, self.world, CREATE_ONLY))
        self.run(a_held_call_arrives(self.worker, self.world))
        self.met.add("a late call arrived")
        if arrives == "before a person looks":
            for stuck in self.run(stuck_refunds(self.worker)):
                if stuck.standing > 0:
                    self.met.add("a person saw it paid at the psp")
            return
        for theirs in self.run(refunds_there(self.worker, "pending")):
            self.run(end_refund(self.world, theirs, "succeeded", "once"))
        self.clock[0] += timedelta(minutes=5)  # a polled account's look
        self.run(run_only(self.worker, self.world, NEWS_ONLY))
        if arrives == "after the next try":
            return
        self.run(run_only(self.worker, self.world, CREATE_ONLY))
        if self.run(self._a_try_is_held_back()):
            self.met.add("an older try held the next one back")
            for theirs in self.run(refunds_there(self.worker, "succeeded")):
                self.run(end_refund(self.world, theirs, "failed", "once"))

    def _try_again(
        self, refund_id: RefundId, seen: int
    ) -> TriedAgain | NotStuck | TriedSince | DisputeOpen:
        return self.run(send_try_again(self.worker, self.world, refund_id, seen))

    # --- the PSP ----------------------------------------------------------

    @precondition(lambda self: self.run(refunds_there(self.worker, "pending")) != [])
    @rule(
        data=strategies.data(),
        outcome=strategies.sampled_from(("succeeded", "succeeded", "failed")),
        push=strategies.sampled_from(PUSHES),
    )
    def the_buyers_bank_answers(
        self, data: strategies.DataObject, outcome: str, push: Push
    ) -> None:
        pending = self.run(refunds_there(self.worker, "pending"))
        chosen = data.draw(strategies.sampled_from(pending))
        assert self.run(end_refund(self.world, chosen, outcome, push))

    @precondition(lambda self: self.run(refunds_there(self.worker, "succeeded")) != [])
    @rule(data=strategies.data(), push=strategies.sampled_from(PUSHES))
    def the_money_comes_back(self, data: strategies.DataObject, push: Push) -> None:
        paid = self.run(refunds_there(self.worker, "succeeded"))
        chosen = data.draw(strategies.sampled_from(paid))
        assert self.run(end_refund(self.world, chosen, "failed", push))

    @precondition(lambda self: "a refund made on the dashboard" not in self.met)
    @rule(amount=strategies.sampled_from((100, 2_500)))
    def a_refund_is_made_on_the_dashboard(self, amount: int) -> None:
        if self.run(dashboard_refund(self.worker, self.world, amount)):
            self.met.add("a refund made on the dashboard")

    @precondition(lambda self: self.run(psp_faults_waiting(self.worker)) < 2)
    @rule(fault=strategies.sampled_from(REFUND_FAULTS))
    def the_next_refund_call_goes_wrong(self, fault: str) -> None:
        self.run(script_fault(self.world, "refund", fault))

    @precondition(lambda self: self.run(psp_faults_waiting(self.worker)) < 2)
    @rule(fault=strategies.sampled_from(LOOKUP_FAULTS))
    def the_next_look_goes_wrong(self, fault: str) -> None:
        self.run(script_fault(self.world, "get", fault))

    @rule()
    def the_next_refund_call_is_slow(self) -> None:
        self.world.network.hold_next_refund = True

    @precondition(lambda self: self.wired.network.held != [])
    @rule()
    def a_slow_call_arrives(self) -> None:
        self.run(a_held_call_arrives(self.worker, self.world))
        self.met.add("a late call arrived")

    @rule()
    def the_next_connection_is_refused(self) -> None:
        self.world.network.refuse_next = 1

    @rule()
    def the_psp_sends_everything_again(self) -> None:
        self.run(send_events_again(self.world, everything=True))

    @precondition(lambda self: self.run(refunds_there(self.worker, "pending")) != [])
    @rule()
    def settlement_comes_before_the_news(self) -> None:
        """Walked whole: pending refunds are paid, our webhook refuses the news, and the
        batch with them is read first."""
        for theirs in self.run(refunds_there(self.worker, "pending")):
            self.run(end_refund(self.world, theirs, "succeeded", "bad_signature"))
        self.run(cut(self.world))
        for _ in range(2):  # an `api` account lists the lines a while later
            self.clock[0] += self.world.shop.account.settlement_interval
            self.run(run_only(self.worker, self.world, SETTLEMENT_ONLY))

    @rule()
    def the_news_is_decoded(self) -> None:
        """And no more, so that what applies it is due."""
        self.run(run_only(self.worker, self.world, (ConsumerName.PSP_INBOX_DECODE,)))

    @rule()
    def the_psp_cuts_a_settlement(self) -> None:
        self.run(cut(self.world))

    # --- the worker and the clock -----------------------------------------

    @rule(data=strategies.data())
    def run_a_delivery(self, data: strategies.DataObject) -> None:
        due = self.run(find_candidates(self.worker, self.clock[0], 50))
        if due:
            self._run(data.draw(strategies.sampled_from(due)))

    @rule()
    def the_worker_catches_up(self) -> None:
        self.run(catch_up(self.worker, self.wired.http, self.clock[0], self.rng))

    @precondition(lambda self: self._due(REFUND_CALLS) != [])
    @rule(data=strategies.data())
    def a_refund_call_is_made(self, data: strategies.DataObject) -> None:
        self._run(data.draw(strategies.sampled_from(self._due(REFUND_CALLS))))

    @precondition(lambda self: self._due(REFUND_CALLS) != [])
    @rule(data=strategies.data(), with_call=strategies.booleans())
    def crash_around_a_refund_call(
        self, data: strategies.DataObject, with_call: bool
    ) -> None:
        candidate = data.draw(strategies.sampled_from(self._due(REFUND_CALLS)))
        died = self.run(
            crash_around_a_call(
                candidate,
                with_call,
                self.wired.http,
                self.wired.network,
                self.clock[0],
                self.rng,
            )
        )
        if died:
            self.met.add(f"crash around {candidate.consumer.value}")

    @precondition(lambda self: self._due(REFUND_LOCAL_STEPS) != [])
    @rule(data=strategies.data())
    def crash_inside_a_refund_step(self, data: strategies.DataObject) -> None:
        candidate = data.draw(strategies.sampled_from(self._due(REFUND_LOCAL_STEPS)))
        self.met.add(f"crash in {candidate.consumer.value}")
        self.run(crash_in_a_local_step(candidate, self.clock[0], self.rng))

    @precondition(
        lambda self: self.run(handled_of(self.worker, REFUND_LOCAL_STEPS)) != []
    )
    @rule(data=strategies.data())
    def a_refund_step_meets_its_fact_again(self, data: strategies.DataObject) -> None:
        chosen = data.draw(
            strategies.sampled_from(
                self.run(handled_of(self.worker, REFUND_LOCAL_STEPS))
            )
        )
        self.met.add(f"met again: {chosen.consumer}")
        self.run(meet_again(chosen, self.clock[0], self.rng))

    @rule(seconds=strategies.integers(min_value=0, max_value=600))
    def clock_moves(self, seconds: int) -> None:
        self.clock[0] += timedelta(seconds=seconds)

    @rule()
    def clock_passes_the_settlement_interval(self) -> None:
        self.clock[0] += self.world.shop.account.settlement_interval

    # --- checks ----------------------------------------------------------

    @invariant()
    def every_stored_moment_lies_within_the_run(self) -> None:
        self.run(check_moments(self.worker, RUN_START, self.clock[0]))

    @invariant()
    def the_trace_holds_the_state(self) -> None:
        self.run(trace_state(self.worker))

    @precondition(lambda self: self.started)
    @invariant()
    def the_rules_hold(self) -> None:
        self.run(self._check_now())

    async def _check_now(self) -> None:
        await check_every_action(self.worker)
        await check_refunds(self.worker, self.world.late)
        await self._check_model()
        if await lines_waiting(self.worker):
            self.met.add("a refund's line waited")

    async def _check_model(self) -> None:
        """Every refund of an order was asked for, with the tries it was granted."""
        made = await fetch_all(
            self.worker,
            """
            SELECT r.id, r.order_id,
                   (SELECT count(*) FROM refund_request t WHERE t.refund_id = r.id)
                     AS tries
            FROM refund r ORDER BY r.id
            """,
            {},
            _MadeRow,
        )
        seen: dict[RefundId, int] = {}
        for refund in made:
            seen[refund.id] = refund.tries
            if refund.order_id is None:
                self.tries.setdefault(refund.id, 1)
        assert seen == self.tries

    # --- helpers ---------------------------------------------------------

    def _run(self, candidate: Candidate) -> None:
        self.run(
            deliver(self.worker, self.wired.http, candidate, self.clock[0], self.rng)
        )

    def _due(self, among: tuple[ConsumerName, ...]) -> list[Candidate]:
        return self.run(due_of(self.worker, self.clock[0], among))

    async def _a_try_is_held_back(self) -> bool:
        return await has_row(
            self.worker,
            "SELECT 1 FROM refund r JOIN refund_request t ON t.refund_id = r.id"
            " WHERE r.state = 'succeeded' AND t.outcome = 'requested' AND t.sends = 0"
            " LIMIT 1",
            {},
        )

    async def _orders(self) -> list[_OrderRow]:
        return await fetch_all(
            self.worker,
            """
            SELECT o.id, EXISTS (SELECT 1 FROM invoice i WHERE i.order_id = o.id)
                     AS invoiced
            FROM order_ o ORDER BY o.id
            """,
            {},
            _OrderRow,
        )

    async def _units(self) -> list[_UnitRow]:
        return await fetch_all(
            self.worker,
            """
            SELECT o.id AS order_id, s.line_no, s.quantity
            FROM order_ o JOIN checkout_session_line s ON s.session_id = o.session_id
            ORDER BY o.id, s.session_id, s.line_no
            """,
            {},
            _UnitRow,
        )

    async def _reached(self) -> set[str]:
        reached = self.met | await reach.facts_sent(self.worker)
        reached |= await refunds_reached(self.worker)
        return reached & set(MILESTONES)

    async def _drain_and_check(self) -> None:
        await drain_refunds(self.worker, self.world)
        await check_every_action(self.worker)
        await check_refunds(self.worker, self.world.late)
        await check_drained(self.worker)
        await check_refunds_drained(self.worker, self.world.late)
        await check_settlement_drained(self.worker)
        await check_moments(self.worker, RUN_START, self.clock[0])
        await trace_state(self.worker)


def test_each_buyer_gets_their_money_back_once_through_crashes_and_faults(
    migrated_test_database: str,
    hypothesis_profile: Profile,
) -> None:
    TALLY.clear()
    replay.run_rounds(
        "refund-flow",
        RefundFlow,
        MILESTONES,
        TALLY,
        settings(deadline=None),
        examples=examples(hypothesis_profile, 30),
        reach_dir=reach.REACH_DIR,
    )
