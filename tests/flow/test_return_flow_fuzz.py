"""Returns (docs/design-refunds.md §8, §11) as a Hypothesis state machine against
mor_test, the fake carrier and PSP and the worker: from what a buyer asks to the money
back, or to a return that closes as it was never sent.

The run starts deep: one or two orders of one shop whose parcel left, mostly delivered,
some still on their way, one that its buyer cancelled too late; and in most runs a first
return is asked. Drawn are what the merchant wants done with the goods, the carrier
account's duplicate guard and tracking mode, whether the PSP gives parts back, and up
to two carrier faults. Actions: the buyer asks, for any reason and units, right or
wrong, by a form that may go out twice or be old; the merchant or staff judge a claim;
the merchant chooses otherwise, or refunds units itself; a person opens a closed return
again, refunds one without a label or books its label again; the carrier tells of any
parcel, there or back, in any order; our account with it ends and comes back; a person
corrects what it said, polls again, or refunds a parcel that never reached the buyer;
hours to weeks pass; run a delivery, crash a step or let one meet its fact again. Three
paths have a rule that walks them: a label that is not used in time, a parcel sent by
its last day whose buyer waits, and a scan taken back once its last day is past.

What may be refused, and why, is worked out beside the code from what is stored. After
every action, the rules of return_checks.py, and those of the payments, refunds, labels,
tracking and polling. After draining with faults off and people deciding what waited on
them: every return is refunded, rejected or closed, and every refund paid.
"""

import asyncio
import random
from collections import Counter
from collections.abc import Coroutine, Sequence
from datetime import timedelta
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
from postgresql_kit.rows import one_value
from postgresql_test_kit.digest import table_digests_async

from mor.audit import Actor
from mor.carriers.records import CarrierTrackingMode
from mor.db.connect import Connection, connect
from mor.ids import OrderId
from mor.merchants.return_settings import Wanted
from mor.messaging.delivery import Candidate
from mor.messaging.guard import DuplicateGuard
from mor.messaging.routing import ConsumerName, Effect, Local, consumer_kind
from mor.messaging.worker import find_candidates, run_one
from mor.orders.store import lock_order
from mor.psp.port import CaptureMode, StatusMode
from mor.refunds.records import RefundReason
from mor.refunds.requests import RefundMade, RefundUnits, request_refund
from mor.refunds.undelivered import UndeliveredReason
from mor.returns.records import ReturnReason, ReturnState, ReturnUnits
from mor.returns.requests import (
    AskedBefore,
    ClaimDecided,
    NotRefundedWithout,
    NotReturnable,
    ReturnAsked,
    approve_claim,
    ask_return,
    refund_without_return,
    reject_claim,
)
from mor.returns.store import order_returns
from mor.shipments.corrections import STATABLE
from mor.shipments.flow import NotRetryable, book_again
from mor.shipments.polling import PolledAgain, poll_again
from mor.shipments.records import Change, State, TrackingStatus
from tests.budget import Profile, examples
from tests.flow import reach
from tests.flow.correction_actions import (
    HOW_CORRECTED,
    HowCorrected,
    correct_as_shown,
    correctable,
    turns,
    undoing,
)
from tests.flow.fake_labels import FakeLabel, labels_with_news, unreleased
from tests.flow.label_checks import check_labels
from tests.flow.payment_checks import (
    PlannedFault,
    catch_up,
    check_drained,
    check_every_action,
    crash_in_a_local_step,
    handled_locally,
    meet_again,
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
from tests.flow.return_actions import (
    RETURN_LOCAL_STEPS,
    SENT,
    WANTED,
    Asked,
    Sent,
    buyer_of,
    closed,
    crash_first,
    drain_returns,
    goes_back,
    never_labelled,
    open_again,
    refusals,
    release,
    run_all_but,
    send_order,
    take_scans_back,
    to_judge,
    to_send,
    tracking_number_of,
    with_news_of_returns,
    without_label,
)
from tests.flow.return_checks import (
    RETURN_REACHED,
    ReturnRow,
    check_returns,
    check_returns_drained,
    in_open_returns,
    owes,
    read_books,
    returns_reached,
    units_free,
)
from tests.flow.run_rng import run_rngs
from tests.flow.tracking_checks import (
    check_events_routed,
    check_milestones,
    check_statuses,
    check_tracking_drained,
)
from tests.flow.undelivered_actions import (
    REASONS,
    check_undelivered,
    check_undelivered_drained,
    confirm,
    undelivered_orders,
)
from tests.helpers import (
    ENV,
    KEYS,
    TEST_URL,
    carrier_faults_off,
    crash_around_a_call,
    empty_tables,
    wire,
)
from tests.payments.support import (
    ACTOR,
    SGD_PRICE,
    Setup,
    Wiring,
    make_shop,
    quoted_session,
)
from tests.returns.support import (
    BUYER,
    DAY,
    HOUR,
    MERCHANT,
    STAFF,
    carrier_is_back,
    carrier_leaves,
    want,
)
from tests.run_clock import RUN_START, check_moments
from tests.shipments.support import Carrier, make_carrier


FAULTS = (
    PlannedFault("book", "fail_500"),
    PlannedFault("book", "fail_500_after_work"),
    PlannedFault("book", "timeout_after_work"),
    PlannedFault("find", "timeout_after_work"),
    PlannedFault("cancel", "timeout_after_work"),
    PlannedFault("track", "fail_500"),
)
TRACKING_MODES = (
    CarrierTrackingMode.PUSH_FAT,
    CarrierTrackingMode.PUSH_THIN,
    CarrierTrackingMode.POLL,
)
CLAIMS: tuple[ReturnReason, ...] = (
    RefundReason.DEFECTIVE,
    RefundReason.NOT_AS_DESCRIBED,
)
REASONED: tuple[ReturnReason, ...] = (
    RefundReason.WITHDRAWAL,
    RefundReason.WITHDRAWAL,
    *CLAIMS,
)
# Which number a buyer's form names: the next, one that was made, or one ahead.
type Form = Literal["next", "old", "ahead"]
FORMS: tuple[Form, ...] = ("next", "next", "next", "next", "old", "ahead")
type Judged = Literal["approved", "approved", "rejected", "blank"]
JUDGED: tuple[Judged, ...] = ("approved", "approved", "rejected", "blank")
# What the run's start leaves of its first return.
# `labelled at a second try`: its last day was set by a step that crashed first.
# `sent back`: it arrives, and the refund is for the run to make or to find made; in
# part, where units went back beside it. `unlabelled`: our account had ended, and is
# back.
type First = Literal[
    "none",
    "withdrawn",
    "labelled",
    "labelled at a second try",
    "sent back",
    "unlabelled",
    "claimed",
]
FIRST: tuple[First, ...] = (
    "none",
    "withdrawn",
    "labelled",
    "labelled",
    "labelled at a second try",
    "sent back",
    "sent back",
    "unlabelled",
    "claimed",
    "claimed",
)
# What follows on a label that was not used in time.
type AfterClose = Literal[
    "nothing",
    "opened again",
    "refunded and opened again",
    "sent",
    "sent and opened again",
]
AFTER_CLOSE: tuple[AfterClose, ...] = (
    "nothing",
    "opened again",
    "refunded and opened again",
    "sent",
    "sent and opened again",
)
# A run asks for no more: past it a unit was asked for and freed many times over.
MOST_RETURNS = 6
TAKEN_BACK = "a scan taken back after the last day"
MILESTONES = (
    *RETURN_REACHED,
    "refused: more_than_left",
    "refused: number_ahead",
    "refused: not_delivered",
    "refused: not_explained",
    "refused: not_with_buyer",
    "refused: no_units",
    "refused: unknown_line",
    "refused: whole_only",
    "refused: window_closed",
    "a form sent twice",
    "asked after a cancel that came too late",
    "asked before the delivery",
    "a claim answered by staff after 3 days",
    "a claim no more the merchant's to answer",
    "a claim about units refunded since",
    "sent after its close",
    "opened again",
    "not opened again: units_gone",
    "no label, and booked again",
    "no label booked, as its buyer was refunded",
    "no label came as our account had ended",
    TAKEN_BACK,
    "crash in return_label_create",
    "crash in return_send_by",
    "crash in return_close",
    "crash in return_refund",
    "met again: return_label_create",
    "met again: return_send_by",
    "met again: return_close",
    "met again: return_refund",
    "polled until a return arrived",
)
TALLY: Counter[str] = Counter()


class ReturnFlow(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.loop = asyncio.new_event_loop()
        self.run(empty_tables(TEST_URL))
        self.clock = [RUN_START]
        self.rng: random.Random  # drawn by the run's first action
        self.wired = wire(TEST_URL, lambda: self.clock[0], lambda: self.rng)
        self.worker: Connection = self.run(connect(TEST_URL))
        self.setup: Setup  # made by the run's first action, as is the carrier
        self.carrier: Carrier
        self.guard = DuplicateGuard.VENDOR_CONSTRAINT
        self.mode = CarrierTrackingMode.POLL
        self.partial = True
        self.orders: list[OrderId] = []
        self.too_late = False
        self.wanted: Wanted | None = None
        self.account_ended = False
        self.met: set[str] = set()

    def run[T](self, step: Coroutine[object, object, T]) -> T:
        return self.loop.run_until_complete(step)

    def teardown(self) -> None:
        try:
            if self.orders:
                self.met |= self.run(polling_reached(self.worker))
                self.run(self._drain_and_check())
                self.met |= self.run(returns_reached(self.worker))
                reach.record(TALLY, self.met & set(MILESTONES))
        finally:
            self.run(self.wired.http.aclose())
            self.run(self.wired.control.aclose())
            self.run(self.worker.close())
            self.loop.close()

    # --- the deep start --------------------------------------------------

    @initialize(
        rng=run_rngs(),
        guard=strategies.sampled_from(list(DuplicateGuard)),
        mode=strategies.sampled_from(TRACKING_MODES),
        partial=strategies.sampled_from((True, True, True, False)),
        sent=strategies.lists(strategies.sampled_from(SENT), min_size=1, max_size=2),
        too_late=strategies.sampled_from((False, False, False, True)),
        lines=strategies.integers(1, 2),
        wanted=strategies.sampled_from(WANTED),
        first=strategies.sampled_from(FIRST),
        units=strategies.integers(1, 2),
        beside=strategies.booleans(),
        planned=strategies.lists(strategies.sampled_from(FAULTS), max_size=2),
    )
    def parcels_have_left(
        self,
        rng: random.Random,
        guard: DuplicateGuard,
        mode: CarrierTrackingMode,
        partial: bool,
        sent: list[Sent],
        too_late: bool,
        lines: int,
        wanted: Wanted | None,
        first: First,
        units: int,
        beside: bool,
        planned: list[PlannedFault],
    ) -> None:
        """`too_late`: the last order was to be cancelled, and only the carrier knew
        that it had the parcel. `first`: what was asked about the first order, `units`
        of its first line; `beside`: the merchant refunded one as it travelled."""
        self.rng = rng
        self.guard = guard
        self.mode = mode
        self.partial = partial
        # A carrier without a call for it is asked by a person (cancel_actions.py).
        self.too_late = too_late and guard != DuplicateGuard.NONE
        if self.too_late:
            sent = [*sent[:-1], "kept too late"]

        async def step() -> None:
            shop = await make_shop(
                TEST_URL,
                self.wired.control,
                Wiring(
                    status_mode=StatusMode.PUSH_FAT,
                    capture_mode=CaptureMode.SALE,
                    guard=DuplicateGuard.VENDOR_CONSTRAINT,
                    partial_refunds=partial,
                ),
                rng,
            )
            made = False
            for parcel in sent:
                quoted = await quoted_session(
                    TEST_URL,
                    shop.merchant_id,
                    SGD_PRICE,
                    rng,
                    self.clock[0],
                    buyer=buyer_of(parcel),
                    line_count=lines,
                )
                self.setup = Setup(
                    url=TEST_URL,
                    wired=self.wired,
                    clock=self.clock,
                    shop=shop,
                    session_id=quoted.session_id,
                    option=quoted.option,
                    rng=rng,
                )
                if not made:
                    self.carrier = await make_carrier(
                        self.setup, mode, guard, poll_interval=POLL_INTERVAL
                    )
                    made = True
                self.orders.append(
                    await send_order(
                        self.worker, self.setup, self.carrier, mode, parcel
                    )
                )
            await self._choose(wanted)
            await self._ask_first(first, units, beside)
            for waiting in planned:
                await self._script_fault(waiting)

        self.run(step())

    async def _ask_first(self, first: First, units: int, beside: bool) -> None:
        reason: ReturnReason = RefundReason.WITHDRAWAL
        match first:
            case "none":
                return
            case "withdrawn" | "labelled" | "labelled at a second try" | "sent back":
                pass
            case "unlabelled":
                await self._account_turns()
            case "claimed":
                reason = RefundReason.DEFECTIVE
        await self._ask(
            Asked(
                order_id=self.orders[0],
                number=1,
                reason=reason,
                explanation="a seam is open",
                units=(ReturnUnits(0, units),),
            )
        )
        if first == "labelled at a second try":
            step = ConsumerName.RETURN_SEND_BY
            await run_all_but(
                self.worker, self.wired.http, (step,), self.clock[0], self.rng
            )
            await self._crash_first(step)
        if first in ("labelled", "labelled at a second try", "sent back", "unlabelled"):
            await self._catch_up()
        if first == "unlabelled":
            await self._account_turns()
        if first == "sent back":
            if beside:
                await self._refund_beside(self.orders[0], [RefundUnits(0, 1)])
            for row in to_send(await read_books(self.worker)):
                number = await tracking_number_of(self.worker, row.id)
                await release(self.wired.control, self.carrier, number, whole=True)
                # A page read, what came of it, and the poll that finds it arrived.
                for _ in range(3):
                    self.clock[0] += POLL_INTERVAL
                    await self._catch_up()

    # --- the buyer -------------------------------------------------------

    @precondition(lambda self: self.run(self._returns_made()) < MOST_RETURNS)
    @rule(
        data=strategies.data(),
        form=strategies.sampled_from(FORMS),
        reason=strategies.sampled_from(REASONED),
        explained=strategies.sampled_from((True, True, True, False)),
        all_free=strategies.booleans(),
        twice=strategies.sampled_from((False, False, True)),
        looked=strategies.booleans(),
    )
    def a_buyer_asks(
        self,
        data: strategies.DataObject,
        form: Form,
        reason: ReturnReason,
        explained: bool,
        all_free: bool,
        twice: bool,
        looked: bool,
    ) -> None:
        """Up to one more of a line than it ever had, and now and then of a line there
        is none of."""
        order_id = data.draw(strategies.sampled_from(self.orders))
        books = self.run(read_books(self.worker))
        made = 0
        for row in books.returns:
            if row.order_id == order_id:
                made += 1
        number = made + 1
        if form == "old" and made > 0:
            number = data.draw(strategies.integers(1, made))
        if form == "ahead":
            number = made + 2
        units: list[ReturnUnits] = []
        for line_no, free in units_free(books, order_id).items():
            quantity = free
            if not all_free:
                quantity = data.draw(strategies.sampled_from((0, 1, 1, 1, 2, 3)))
            if quantity > 0:
                units.append(ReturnUnits(line_no, quantity))
        if not all_free and data.draw(strategies.integers(0, 9)) == 0:
            units.append(ReturnUnits(len(books.sold[order_id]), 1))
        asked = Asked(
            order_id=order_id,
            number=number,
            reason=reason,
            explanation="it is blue" if explained else " ",
            units=tuple(units),
        )
        self.run(self._ask(asked))
        if twice:
            self.run(self._ask(asked))
        if looked:
            self.run(self._catch_up())

    async def _ask(self, asked: Asked) -> None:
        """What comes of it is what the design says of what is stored."""
        async with transaction(self.worker):
            books = await read_books(self.worker)
            right = await refusals(
                self.worker, books, asked, self.partial, self.clock[0]
            )
            order = await lock_order(self.worker, asked.order_id)
            assert order is not None
            answer = await ask_return(
                self.worker,
                order,
                asked.number,
                asked.reason,
                asked.explanation,
                asked.units,
                ENV,
                BUYER,
                self.clock[0],
                self.rng,
            )
            known = {row.id for row in books.returns}
            match answer:
                case AskedBefore(made=made):
                    assert made.id in known and made.number == asked.number, made
                    self.met.add("a form sent twice")
                case NotReturnable(reason=why):
                    assert why in right, (asked, why, right)
                    self.met.add(f"refused: {why}")
                case ReturnAsked(return_id=return_id):
                    assert right == set(), (asked, right)
                    await self._check_made(asked, return_id not in known)

    async def _check_made(self, asked: Asked, new: bool) -> None:
        assert new, asked
        made = (await order_returns(self.worker, asked.order_id))[-1]
        withdrawal = asked.reason == RefundReason.WITHDRAWAL
        assert made.state == (
            ReturnState.APPROVED if withdrawal else ReturnState.REQUESTED
        ), made
        assert made.goes_back == goes_back(self.wanted), (made, self.wanted)
        due = None if withdrawal else self.clock[0] + 3 * DAY
        assert made.answer_due_at == due, made
        books = await read_books(self.worker)
        open_now = 0
        for row in books.returns:
            if (
                row.order_id == asked.order_id
                and row.refund_id is None
                and row.state in (ReturnState.REQUESTED, ReturnState.APPROVED)
            ):
                open_now += 1
        if open_now > 1:
            self.met.add("two returns of an order open at once")
        assert in_open_returns(books, asked.order_id) != {}
        delivered = await one_value(
            self.worker,
            "SELECT tracking_status = 'delivered' FROM shipment"
            " WHERE order_id = %(order_id)s AND return_id IS NULL ORDER BY id",
            {"order_id": asked.order_id},
            bool,
        )
        if not delivered:
            self.met.add("asked before the delivery")
        if self.too_late and asked.order_id == self.orders[-1]:
            self.met.add("asked after a cancel that came too late")

    # --- the merchant and people of ours --------------------------------------

    @rule(wanted=strategies.sampled_from(WANTED[1:]))
    def the_merchant_chooses(self, wanted: Wanted) -> None:
        self.run(self._choose(wanted))

    @precondition(lambda self: to_judge(self.run(read_books(self.worker))) != [])
    @rule(
        data=strategies.data(),
        actor=strategies.sampled_from((MERCHANT, MERCHANT, STAFF)),
        judged=strategies.sampled_from(JUDGED),
        late=strategies.booleans(),
        refunded=strategies.sampled_from((False, False, True)),
        twice=strategies.sampled_from((False, False, True)),
        looked=strategies.booleans(),
    )
    def a_claim_is_judged(
        self,
        data: strategies.DataObject,
        actor: Actor,
        judged: Judged,
        late: bool,
        refunded: bool,
        twice: bool,
        looked: bool,
    ) -> None:
        """`late`: once the merchant's 3 days are over. `refunded`: all its order had
        left was, before that."""
        books = self.run(read_books(self.worker))
        claim = data.draw(strategies.sampled_from(to_judge(books)))
        if refunded:
            self.run(self._refund_what_is_left(claim.order_id))
            books = self.run(read_books(self.worker))
        assert claim.answer_due_at is not None
        if late:
            self.clock[0] = max(self.clock[0], claim.answer_due_at)
        overdue = self.clock[0] >= claim.answer_due_at
        expected = ""
        if actor == MERCHANT and overdue:
            expected = "staff_decide"
        elif judged == "approved" and not owes(books, claim):
            expected = "refunded"
        elif judged == "blank":
            expected = "reason_missing"
        self.run(self._judge(claim, actor, judged, expected))
        if expected == "" and overdue:
            self.met.add("a claim answered by staff after 3 days")
        if twice:
            after = expected if expected != "" else "decided_before"
            self.run(self._judge(claim, actor, judged, after))
        if looked:
            self.run(self._catch_up())

    async def _judge(
        self, claim: ReturnRow, actor: Actor, judged: Judged, expected: str
    ) -> None:
        """`expected`: why it is not decided, or nothing."""
        now = self.clock[0]
        async with transaction(self.worker):
            if judged == "approved":
                done = await approve_claim(self.worker, claim.id, actor, now, self.rng)
            else:
                because = "worn already" if judged == "rejected" else "  "
                done = await reject_claim(
                    self.worker, claim.id, because, actor, now, self.rng
                )
        if isinstance(done, ClaimDecided):
            assert expected == "", (claim, judged, expected)
            return
        assert done.reason == expected, (claim, judged, done, expected)
        if done.reason == "staff_decide":
            self.met.add("a claim no more the merchant's to answer")
        if done.reason == "refunded":
            self.met.add("a claim about units refunded since")

    @precondition(lambda self: self.run(read_books(self.worker)).returns != [])
    @rule(data=strategies.data(), any_state=strategies.sampled_from((False, True)))
    def a_person_opens_one_again(
        self, data: strategies.DataObject, any_state: bool
    ) -> None:
        books = self.run(read_books(self.worker))
        among = closed(books)
        if any_state or not among:
            among = books.returns
        self._open_again(data.draw(strategies.sampled_from(among)))

    def _open_again(self, row: ReturnRow) -> None:
        done = self.run(open_again(self.worker, row, self.clock[0], self.rng))
        if done == "opened again":
            self.met.add("opened again")
        else:
            self.met.add(f"not opened again: {done}")

    @precondition(lambda self: self.run(read_books(self.worker)).returns != [])
    @rule(data=strategies.data(), any_state=strategies.sampled_from((False, True)))
    def a_person_refunds_without_a_label(
        self, data: strategies.DataObject, any_state: bool
    ) -> None:
        books = self.run(read_books(self.worker))
        among = without_label(books)
        if any_state or not among:
            among = books.returns
        row = data.draw(strategies.sampled_from(among))

        async def step() -> None:
            async with transaction(self.worker):
                done = await refund_without_return(
                    self.worker, row.id, STAFF, self.clock[0], self.rng
                )
            waited = row in without_label(books)
            if isinstance(done, RefundMade):
                assert waited and owes(books, row), (row, done)
                return
            assert isinstance(done, NotRefundedWithout)
            if waited:
                assert done.reason == "refunded" and not owes(books, row), (row, done)

        self.run(step())

    @precondition(lambda self: never_labelled(self.run(read_books(self.worker))) != [])
    @rule(data=strategies.data(), looked=strategies.booleans())
    def a_person_books_a_label_again(
        self, data: strategies.DataObject, looked: bool
    ) -> None:
        """Never one whose buyer has the money."""
        books = self.run(read_books(self.worker))
        row = data.draw(strategies.sampled_from(never_labelled(books)))

        async def step() -> None:
            assert row.shipment_id is not None
            async with transaction(self.worker):
                done = await book_again(
                    self.worker, row.shipment_id, STAFF, self.clock[0], self.rng
                )
            if row not in without_label(books):
                assert done == NotRetryable("refunded_without"), done
                self.met.add("no label booked, as its buyer was refunded")
            elif self.account_ended:
                assert done == NotRetryable("no_carrier_account"), done
            else:
                assert not isinstance(done, NotRetryable), done
                self.met.add("no label, and booked again")
            if looked:
                await self._catch_up()

        self.run(step())

    @rule(
        data=strategies.data(),
        quantity=strategies.integers(1, 2),
        looked=strategies.booleans(),
    )
    def units_are_refunded_beside_any_return(
        self, data: strategies.DataObject, quantity: int, looked: bool
    ) -> None:
        """By the merchant, whether they are in a return or not."""
        order_id = data.draw(strategies.sampled_from(self.orders))
        lines = len(self.run(read_books(self.worker)).sold[order_id])
        line_no = data.draw(strategies.integers(0, lines - 1))

        self.run(self._refund_beside(order_id, [RefundUnits(line_no, quantity)]))
        if looked:
            self.run(self._catch_up())

    async def _refund_what_is_left(self, order_id: OrderId) -> None:
        rest: list[RefundUnits] = []
        for line_no, quantity in (await read_books(self.worker)).left[order_id].items():
            if quantity > 0:
                rest.append(RefundUnits(line_no, quantity))
        await self._refund_beside(order_id, rest)

    async def _refund_beside(self, order_id: OrderId, units: list[RefundUnits]) -> None:
        async with transaction(self.worker):
            order = await lock_order(self.worker, order_id)
            assert order is not None
            await request_refund(
                self.worker,
                order,
                RefundReason.WITHDRAWAL,
                units,
                ACTOR,
                self.clock[0],
                self.rng,
            )

    @precondition(lambda self: self.run(undelivered_orders(self.worker)) != [])
    @rule(data=strategies.data(), reason=strategies.sampled_from(REASONS))
    def a_person_refunds_a_parcel_that_never_came(
        self, data: strategies.DataObject, reason: UndeliveredReason
    ) -> None:
        """The one to the buyer, whose units may be in a return by now."""
        failing = self.run(undelivered_orders(self.worker))
        order = data.draw(strategies.sampled_from(failing))
        self.run(confirm(self.worker, order, reason, self.clock[0], self.rng))

    @precondition(lambda self: self.run(correctable(self.worker)) != [])
    @rule(data=strategies.data(), how=strategies.sampled_from(HOW_CORRECTED))
    def a_person_corrects(self, data: strategies.DataObject, how: HowCorrected) -> None:
        shipment = data.draw(
            strategies.sampled_from(self.run(correctable(self.worker)))
        )
        changes: Sequence[Change]
        match how:
            case "state":
                ago = data.draw(strategies.sampled_from((0, 1, 24, 24 * 20)))
                occurred_at = max(
                    self.clock[0] - timedelta(hours=ago), shipment.created_at
                )
                kind = data.draw(strategies.sampled_from(STATABLE))
                changes = [State(kind, occurred_at)]
            case "turn":
                changes = self.run(turns(self.worker, shipment.id))
            case "undo":
                changes = self.run(undoing(self.worker, shipment.id))
        if not changes:
            return
        change = data.draw(strategies.sampled_from(changes))
        self.run(
            correct_as_shown(self.worker, shipment.id, change, self.clock[0], self.rng)
        )

    @precondition(lambda self: self.run(stopped(self.worker)) != [])
    @rule(data=strategies.data())
    def a_person_polls_again(self, data: strategies.DataObject) -> None:
        chosen = data.draw(strategies.sampled_from(self.run(stopped(self.worker))))

        async def step() -> None:
            async with transaction(self.worker):
                again = await poll_again(
                    self.worker, chosen, STAFF, self.clock[0], self.rng
                )
            assert again == PolledAgain()

        self.run(step())

    # --- the carrier -------------------------------------------------------

    @precondition(lambda self: self.run(labels_with_news(self.worker)) != [])
    @rule(
        data=strategies.data(),
        of_returns=strategies.sampled_from((True, True, False)),
        how=strategies.sampled_from(("next", "next", "all", "later")),
        push=strategies.sampled_from(("once", "once", "twice", "bad_signature")),
        looked=strategies.booleans(),
    )
    def the_carrier_releases_events(
        self,
        data: strategies.DataObject,
        of_returns: bool,
        how: str,
        push: str,
        looked: bool,
    ) -> None:
        labels: list[FakeLabel] = self.run(labels_with_news(self.worker))
        back = self.run(with_news_of_returns(self.worker, labels))
        if of_returns and back:
            labels = back
        label = data.draw(strategies.sampled_from(labels))
        steps = unreleased(label)
        body: dict[str, object] = {"tracking_number": label.tracking_number}
        if how == "all":
            body["all"] = True
        elif how == "later" and len(steps) > 1:
            body["step"] = data.draw(strategies.sampled_from(steps[1:]))
        if self.mode != CarrierTrackingMode.POLL:
            body["push"] = push

        async def step() -> None:
            response = await self.wired.control.post(
                f"{self.carrier.base}/events/release", json=body
            )
            assert response.status_code == 200, response.text
            if looked:
                await self._catch_up()

        self.run(step())

    @precondition(lambda self: self.mode != CarrierTrackingMode.POLL)
    @rule()
    def the_carrier_redelivers_failed_pushes(self) -> None:
        async def step() -> None:
            response = await self.wired.control.post(
                f"{self.carrier.base}/events/redeliver", json={}
            )
            assert response.status_code == 200, response.text

        self.run(step())

    @rule()
    def our_account_ends_or_is_back(self) -> None:
        self.run(self._account_turns())

    async def _account_turns(self) -> None:
        if self.account_ended:
            self.met |= await self._unbooked()
            await carrier_is_back(self.setup)
        else:
            await carrier_leaves(self.setup)
        self.account_ended = not self.account_ended

    @precondition(lambda self: self.run(self._faults_waiting()) < 2)
    @rule(planned=strategies.sampled_from(FAULTS))
    def script_a_fault(self, planned: PlannedFault) -> None:
        self.run(self._script_fault(planned))

    # --- whole paths -------------------------------------------------------

    @precondition(lambda self: to_send(self.run(read_books(self.worker))) != [])
    @rule(
        data=strategies.data(),
        then=strategies.sampled_from(AFTER_CLOSE),
        crashes=strategies.booleans(),
    )
    def a_label_is_not_used_in_time(
        self, data: strategies.DataObject, then: AfterClose, crashes: bool
    ) -> None:
        """It closes on its last day and no sooner. `crashes`: at its first try."""
        row = data.draw(
            strategies.sampled_from(to_send(self.run(read_books(self.worker))))
        )

        async def closes() -> str:
            assert row.closes_at is not None
            self.clock[0] = max(self.clock[0], row.closes_at - HOUR)
            await self._catch_up()
            self.clock[0] = max(self.clock[0], row.closes_at)
            number = await tracking_number_of(self.worker, row.id)
            if crashes:
                await self._crash_first(ConsumerName.RETURN_CLOSE)
            await self._catch_up()
            return number

        number = self.run(closes())
        after = self._again(row)
        if after.state != ReturnState.CLOSED:
            # What it said before was still on its way to us.
            assert after.tracking_status != TrackingStatus.NONE or after.refund_id, (
                after
            )
            return
        if then in ("sent", "sent and opened again"):

            async def sent() -> None:
                await release(self.wired.control, self.carrier, number)
                for _ in range(3):
                    self.clock[0] += 12 * HOUR
                    await self._catch_up()

            if self.run(self._unsent(number)):
                self.run(sent())
            if self._again(row).tracking_status != TrackingStatus.NONE:
                self.met.add("sent after its close")
        if then == "refunded and opened again":
            self.run(self._refund_what_is_left(row.order_id))
        if then in (
            "opened again",
            "refunded and opened again",
            "sent and opened again",
        ):
            self._open_again(self._again(row))
            self.run(self._catch_up())

    @precondition(lambda self: to_send(self.run(read_books(self.worker))) != [])
    @rule(
        data=strategies.data(),
        days=strategies.sampled_from((0, 0, 14, 20)),
        arrives=strategies.booleans(),
    )
    def a_buyer_sends_it_and_waits(
        self, data: strategies.DataObject, days: int, arrives: bool
    ) -> None:
        """Handed over so many days after it was asked; the money is due at the 14th
        day, or at that pickup, whatever the parcel does. `arrives`: its journey ends
        at once."""
        row = data.draw(
            strategies.sampled_from(to_send(self.run(read_books(self.worker))))
        )

        async def step() -> None:
            number = await tracking_number_of(self.worker, row.id)
            self.clock[0] = max(self.clock[0], row.requested_at + days * DAY)
            await self._catch_up()
            if await self._unsent(number):
                await release(self.wired.control, self.carrier, number, whole=arrives)
            for _ in range(2):
                self.clock[0] += 12 * HOUR
                await self._catch_up()
            self.clock[0] = max(self.clock[0], row.requested_at + 14 * DAY)
            await self._catch_up()

        self.run(step())

    @precondition(lambda self: to_send(self.run(read_books(self.worker))) != [])
    @rule(data=strategies.data())
    def its_scan_is_taken_back_after_its_last_day(
        self, data: strategies.DataObject
    ) -> None:
        """The close came due while the scan stood, and the refund had not run yet. One
        rule walks it all: apart, its steps never line up."""
        row = data.draw(
            strategies.sampled_from(to_send(self.run(read_books(self.worker))))
        )
        withheld = (ConsumerName.RETURN_REFUND,)

        async def step() -> None:
            assert row.closes_at is not None and row.shipment_id is not None
            number = await tracking_number_of(self.worker, row.id)
            self.clock[0] = max(self.clock[0], row.closes_at - 2 * DAY)
            if not await self._unsent(number) or self.clock[0] >= row.closes_at:
                return
            await release(self.wired.control, self.carrier, number)
            for moment in (12 * HOUR, 12 * HOUR, 12 * HOUR, DAY):
                await run_all_but(
                    self.worker,
                    self.wired.http,
                    withheld,
                    self.clock[0],
                    self.rng,
                )
                self.clock[0] += moment
            await run_all_but(
                self.worker, self.wired.http, withheld, self.clock[0], self.rng
            )
            scanned = await self._read(row)
            if (
                scanned.state != ReturnState.APPROVED
                or scanned.tracking_status == TrackingStatus.NONE
                or scanned.refund_id is not None
            ):
                return  # its push or its page failed
            await take_scans_back(self.worker, row.shipment_id, self.clock[0], self.rng)
            self.met.add(TAKEN_BACK)
            await check_returns(self.worker, self.clock[0])
            await self._catch_up()
            assert (await self._read(row)).state == ReturnState.CLOSED, row

        self.run(step())

    # --- the worker and time -------------------------------------------------

    @rule(data=strategies.data())
    def run_a_delivery(self, data: strategies.DataObject) -> None:
        candidate = self._draw(data, None)
        if candidate is None:
            return
        result = self.run(
            run_one(
                self.worker,
                self.wired.http,
                ENV,
                KEYS,
                candidate,
                self.clock[0],
                self.rng,
            )
        )
        assert not isinstance(result, Failed), result

    @rule()
    def the_worker_catches_up(self) -> None:
        self.run(self._catch_up())

    @precondition(lambda self: self.run(self._steps_due()) != [])
    @rule(data=strategies.data())
    def crash_a_step_of_a_return(self, data: strategies.DataObject) -> None:
        candidate = data.draw(strategies.sampled_from(self.run(self._steps_due())))
        self.met.add(f"crash in {candidate.consumer.value}")
        self.run(crash_in_a_local_step(candidate, self.clock[0], self.rng))

    @rule(data=strategies.data(), with_call=strategies.booleans())
    def crash_around_an_effects_call(
        self, data: strategies.DataObject, with_call: bool
    ) -> None:
        candidate = self._draw(data, Effect)
        if candidate is None:
            return
        self.run(
            crash_around_a_call(
                candidate,
                with_call,
                self.wired.http,
                self.wired.network,
                self.clock[0],
                self.rng,
            )
        )

    @rule(
        data=strategies.data(), of_returns=strategies.sampled_from((True, True, False))
    )
    def a_consumer_meets_its_fact_again(
        self, data: strategies.DataObject, of_returns: bool
    ) -> None:
        handled = self.run(handled_locally(self.worker))
        if of_returns:
            handled = [
                one
                for one in handled
                if ConsumerName(one.consumer) in RETURN_LOCAL_STEPS
            ]
        if not handled:
            return
        chosen = data.draw(strategies.sampled_from(handled))
        self.met.add(f"met again: {chosen.consumer}")
        self.run(meet_again(chosen, self.clock[0], self.rng))

    @rule(time=strategies.sampled_from(PASSING), looked=strategies.booleans())
    def time_passes(self, time: timedelta, looked: bool) -> None:
        """`looked`: the worker does what is then due; without, it is late."""
        self.clock[0] += time
        if looked:
            self.run(self._catch_up())
            self.met |= self.run(polling_reached(self.worker))

    # --- checks ----------------------------------------------------------

    @invariant()
    def every_stored_moment_lies_within_the_run(self) -> None:
        self.run(check_moments(self.worker, RUN_START, self.clock[0]))

    @invariant()
    def the_trace_holds_the_state(self) -> None:
        if replay.tracing():
            replay.write_table_digests(self.run(table_digests_async(self.worker)))

    @invariant()
    def the_rules_hold(self) -> None:
        if self.orders:
            self.run(self._check())

    # --- helpers ---------------------------------------------------------

    async def _check(self) -> None:
        await check_every_action(self.worker)
        await check_returns(self.worker, self.clock[0])
        await check_refunds(self.worker, ())
        await check_labels(self.worker, self.carrier.id, self.guard)
        await check_events_routed(self.worker)
        await check_statuses(self.worker)
        await check_milestones(self.worker)
        await check_polling(self.worker)
        await check_undelivered(self.worker)

    async def _returns_made(self) -> int:
        return await one_value(
            self.worker, "SELECT count(*)::int FROM return_request", {}, int
        )

    async def _crash_first(self, consumer: ConsumerName) -> None:
        if await crash_first(self.worker, consumer, self.clock[0], self.rng):
            self.met.add(f"crash in {consumer.value}")

    async def _choose(self, wanted: Wanted | None) -> None:
        if wanted is not None:
            await want(self.setup, wanted)
            self.wanted = wanted

    async def _read(self, row: ReturnRow) -> ReturnRow:
        for found in (await read_books(self.worker)).returns:
            if found.id == row.id:
                return found
        raise AssertionError(f"gone: {row}")

    def _again(self, row: ReturnRow) -> ReturnRow:
        return self.run(self._read(row))

    async def _unsent(self, tracking_number: str) -> bool:
        """The carrier has said nothing of it, whether or not we heard."""
        for label in await labels_with_news(self.worker):
            if label.tracking_number == tracking_number:
                return label.released == []
        return False

    async def _catch_up(self) -> None:
        await catch_up(self.worker, self.wired.http, self.clock[0], self.rng)

    async def _script_fault(self, planned: PlannedFault) -> None:
        response = await self.wired.control.post(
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

    async def _steps_due(self) -> list[Candidate]:
        found: list[Candidate] = []
        for candidate in await find_candidates(self.worker, self.clock[0], 50):
            if candidate.consumer in RETURN_LOCAL_STEPS:
                found.append(candidate)
        return found

    def _draw(
        self, data: strategies.DataObject, kind: type[Local] | type[Effect] | None
    ) -> Candidate | None:
        found = self.run(find_candidates(self.worker, self.clock[0], 50))
        if kind is not None:
            found = [c for c in found if isinstance(consumer_kind(c.consumer), kind)]
        if not found:
            return None
        return data.draw(strategies.sampled_from(found))

    async def _drain_and_check(self) -> None:
        async with transaction(self.worker):
            await carrier_faults_off(self.worker)
        if self.account_ended:
            self.met |= await self._unbooked()
            await carrier_is_back(self.setup)
        await drain_returns(
            self.worker,
            self.wired.http,
            self.wired.control,
            self.clock,
            self.rng,
            self.carrier,
            self.mode,
        )
        await self._check()
        await check_drained(self.worker)
        await check_returns_drained(self.worker, self.clock[0])
        await check_refunds_ended(self.worker, ())
        await check_undelivered_drained(self.worker)
        await check_polling_ended(self.worker)
        await check_tracking_drained(self.worker, self.carrier.id, self.mode)
        await check_moments(self.worker, RUN_START, self.clock[0])
        if replay.tracing():
            replay.write_table_digests(await table_digests_async(self.worker))

    async def _unbooked(self) -> set[str]:
        failed = await one_value(
            self.worker,
            "SELECT count(*)::int FROM shipment WHERE failure = 'no_carrier_account'",
            {},
            int,
        )
        return {"no label came as our account had ended"} if failed else set()


def test_every_return_is_refunded_once_or_ends_unsent(
    migrated_test_database: str,
    hypothesis_profile: Profile,
) -> None:
    TALLY.clear()
    machine_settings = settings(deadline=None)

    def one_round(each: rounds.Round) -> None:
        replay.run_machine(ReturnFlow, machine_settings, each=each)

    rounds.run(
        "return-flow",
        MILESTONES,
        TALLY,
        one_round,
        examples=examples(hypothesis_profile, 30),
        reach_dir=reach.REACH_DIR,
    )
