"""Disputes (docs/design-disputes.md §5) as a Hypothesis state machine against
mor_test, the fake PSP and the worker: from the bank's first word to who bears the loss.

The run starts deep: one or two buyers have paid, beside a bigger payment that keeps the
PSP paying out, and the first payment's bank has moved already: an inquiry or a dispute
that we heard of or not, or one lost and settled, which a person can decide on. The
account's wiring is drawn: how news arrives, its duplicate guard, how it settles, and
whether the market charges for a conversion.
Actions: a buyer's bank asks, takes all or part of the money, before its notice, with it
or later, decides, and turns its decision around; a person answers with evidence or
accepts, and decides who bears a loss, by a form that may be old or go out twice; units
are refunded, a refund ends or is tried again, and an order is cancelled beside all
that; the PSP fails or loses its reply, sends every event again, and cuts a settlement,
at times before we heard why; run a delivery, crash a step, or let one meet its fact
again; the clock moves, past a deadline too.

After every action, the rules in payment_checks.py, refund_checks.py and
dispute_checks.py. After draining, each dispute ended by its bank: ours stand as the
PSP's do, every line is booked, `psp_clearing` is empty, and what a dispute held up was
refunded, unless it took the money.
"""

import asyncio
import random
from collections import Counter
from collections.abc import Coroutine
from dataclasses import dataclass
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
from postgresql_kit.rows import fetch_all, has_row, one_value
from postgresql_test_kit.digest import table_digests_async

from mor.carriers.records import CarrierTrackingMode
from mor.db.connect import Connection, connect
from mor.disputes.answers import AnswerDecided, AnswerKind, AnswerNotDecided
from mor.disputes.decisions import DisputeDecided, DisputeNotDecided, DisputeVerdict
from mor.disputes.polling import start_dispute_listing
from mor.disputes.records import DisputeBearer, DisputeCause, is_open
from mor.ids import OrderId, PspDisputeId, PspPaymentId
from mor.messaging.delivery import Candidate
from mor.messaging.guard import DuplicateGuard
from mor.messaging.routing import ConsumerName
from mor.messaging.worker import find_candidates, run_one
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.orders.store import lock_order
from mor.psp.port import CaptureMode, DisputeStatus, SettlementMode, StatusMode
from mor.refunds.records import RefundReason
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
from tests.flow import cancel_actions, reach
from tests.flow.dispute_actions import (
    ANSWER_FAULTS,
    DEBITS,
    DISPUTE_CALLS,
    DISPUTE_LOCAL_STEPS,
    REASONS,
    STAGES,
    Debit,
    Disputable,
    DisputeRow,
    Stage,
    TheirDispute,
    bank_moves,
    bears,
    disputable,
    disputes_there,
    drain_disputes,
    next_outcomes,
    open_dispute,
    our_disputes,
    send_answer,
    send_decision,
    to_answer,
    to_decide,
)
from tests.flow.dispute_checks import (
    BEGINNING,
    DISPUTE_REACHED,
    check_disputes,
    check_disputes_drained,
    check_no_refund_started_beside_a_dispute,
    disputes_reached,
    moment_now,
)
from tests.flow.payment_checks import (
    StoredDelivery,
    catch_up,
    check_drained,
    check_every_action,
    check_settlement_drained,
    crash_in_a_local_step,
    handled_locally,
    meet_again,
)
from tests.flow.refund_actions import (
    KINDS,
    KINDS_ONCE,
    PRICES,
    PUSHES,
    Kind,
    Push,
    Refunding,
    StuckRefund,
    books_but,
    cut,
    end_refund,
    refunds_there,
    run_only,
    script_fault,
    send_events_again,
    send_try_again,
    stuck_refunds,
    take_payment,
)
from tests.flow.refund_checks import check_refunds, check_refunds_drained
from tests.flow.run_rng import run_rngs
from tests.flow.settlement_checks import lines_waiting
from tests.helpers import ENV, KEYS, TEST_URL, crash_around_a_call, empty_tables, wire
from tests.payments.support import ACTOR, Setup, Wiring, make_shop, quoted_session
from tests.quote.fixtures import CONVERTED, quote_market
from tests.run_clock import RUN_START, check_moments
from tests.shipments.support import make_carrier


# How the first payment's dispute stands as the run begins.
type Begins = Literal[
    "none", "an inquiry", "not heard of", "open", "lost", "lost and settled"
]
BEGINS: tuple[Begins, ...] = (
    "none",
    "an inquiry",
    "not heard of",
    "open",
    "open",
    "lost",
    "lost and settled",
    "lost and settled",
)
# Of another buyer, so that the PSP pays out beside what disputes take.
CUSHION = Money(30_000, Currency.SGD)
CAUSES = (
    DisputeCause.NOT_RECEIVED,
    DisputeCause.NOT_AS_DESCRIBED,
    DisputeCause.NOT_AS_DESCRIBED,
    DisputeCause.FRAUD,
    DisputeCause.OTHER,
)
MERCHANTS_CAUSES = (DisputeCause.NOT_RECEIVED, DisputeCause.NOT_AS_DESCRIBED)
ANSWER_ONLY = (ConsumerName.PSP_DISPUTE_ANSWER,)
DECODE_ONLY = (ConsumerName.PSP_INBOX_DECODE,)
NEWS_ONLY = (
    ConsumerName.PSP_INBOX_DECODE,
    ConsumerName.PSP_DISPUTE_LIST,
    ConsumerName.PSP_DISPUTE_POLL,
    ConsumerName.DISPUTE_EVENT_APPLY,
)
SETTLEMENT_ONLY = (
    ConsumerName.PSP_SETTLEMENT_FETCH,
    ConsumerName.PSP_INBOX_DECODE,
    ConsumerName.SETTLEMENT_LINE_BOOK,
)
TOLD_LATE = "an inquiry's evidence was told of after its dispute ended"
LATE_NEWS = "news of a dispute heard after what came later"
READ_FAULTS = ("fail_500", "timeout_after_work")
MILESTONES = (
    *DISPUTE_REACHED,
    "refund refused: disputed",
    "refund refused: taken_by_dispute",
    "not tried again: one is open",
    "answer refused: answered_meanwhile",
    "answer refused: on_its_way",
    "answer refused: answered",
    "answer refused: past_deadline",
    "decision refused: decided_meanwhile",
    "decision refused: not_settled",
    "decision refused: no_order",
    TOLD_LATE,
    "a dispute's line waited",
    LATE_NEWS,
    "crash around psp_dispute_answer",
    "crash around psp_dispute_poll",
    "crash in dispute_event_apply",
    "crash in dispute_refunds_resume",
    "crash in settlement_line_book",
    "met again: dispute_event_apply",
    "met again: dispute_refunds_resume",
    "met again: settlement_line_book",
)
TALLY: Counter[str] = Counter()


@dataclass(frozen=True)
class _OrderRow:
    id: OrderId


class DisputeFlow(RuleBasedStateMachine):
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
        self.before = BEGINNING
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
        guard=strategies.sampled_from(
            (DuplicateGuard.VENDOR_CONSTRAINT, DuplicateGuard.NONE)
        ),
        settlement_mode=strategies.sampled_from(list(SettlementMode)),
        pending=strategies.booleans(),
        converts=strategies.booleans(),
        buyers=strategies.integers(1, 2),
        begins=strategies.sampled_from(BEGINS),
        whole=strategies.sampled_from((True, True, False)),
    )
    def buyers_have_paid(
        self,
        data: strategies.DataObject,
        rng: random.Random,
        status_mode: StatusMode,
        guard: DuplicateGuard,
        settlement_mode: SettlementMode,
        pending: bool,
        converts: bool,
        buyers: int,
        begins: Begins,
        whole: bool,
    ) -> None:
        """`converts`: the buyers pay in another currency than the merchant's, for a
        fee. `whole`: the first dispute is of all its payment."""
        self.rng = rng
        once = status_mode == StatusMode.POLL
        kinds: list[Kind] = []
        prices: list[Money] = []
        for _ in range(buyers):
            kinds.append(
                data.draw(strategies.sampled_from(KINDS_ONCE if once else KINDS))
            )
            price = Money(400_000, Currency.VND)
            if not converts:
                price = data.draw(strategies.sampled_from(PRICES))
            prices.append(price)

        async def step() -> None:
            shop = await make_shop(
                TEST_URL,
                self.wired.control,
                Wiring(
                    status_mode=status_mode,
                    capture_mode=CaptureMode.SALE,
                    guard=guard,
                    settlement_mode=settlement_mode,
                    refunds="pending" if pending else "at_once",
                ),
                rng,
                market=quote_market({"fees": CONVERTED}) if converts else None,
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
            quoted = await quoted_session(
                TEST_URL, shop.merchant_id, CUSHION, rng, self.clock[0]
            )
            await make_carrier(
                Setup(
                    url=TEST_URL,
                    wired=self.wired,
                    clock=self.clock,
                    shop=shop,
                    session_id=quoted.session_id,
                    option=quoted.option,
                    rng=rng,
                ),
                CarrierTrackingMode.PUSH_FAT,
            )
            for buyer in range(buyers):
                await take_payment(
                    self.worker, self.world, kinds[buyer], prices[buyer], 1, "card"
                )
            await take_payment(self.worker, self.world, "invoiced", CUSHION, 1, "card")
            await cut(self.world)
            async with transaction(self.worker):
                account_id = shop.account.id
                now = self.clock[0]
                await start_settlement_reading(self.worker, account_id, ACTOR, now, rng)
                await start_dispute_listing(self.worker, account_id, ACTOR, now, rng)
            await self._begin(begins, whole)

        self.run(step())
        self.started = True

    async def _begin(self, begins: Begins, whole: bool) -> None:
        if begins == "none":
            return
        disputed = (await disputable(self.worker))[0]
        amount = disputed.amount_minor if whole else disputed.amount_minor // 2
        stage: Stage = "inquiry" if begins == "an inquiry" else "dispute"
        assert await open_dispute(
            self.world, disputed.id, amount, REASONS[0], stage, "with_notice", "once"
        )
        if begins == "not heard of":
            return
        if begins in ("lost", "lost and settled"):
            theirs = (await disputes_there(self.worker))[0]
            assert await bank_moves(
                self.world, theirs.id, "lost", "with_notice", "once"
            )
        if begins == "lost and settled":
            # Of another buyer: what the dispute took is more than came in since.
            await take_payment(self.worker, self.world, "invoiced", CUSHION, 1, "card")
            await cut(self.world)
        for _ in range(2):  # a polled account's list, and an `api` account's lines
            self.clock[0] += self.world.shop.account.settlement_interval
            await books_but(self.worker, self.world, ())

    # --- the buyer's bank -------------------------------------------------

    @precondition(lambda self: self.run(disputable(self.worker)) != [])
    @rule(
        data=strategies.data(),
        part=strategies.sampled_from(("room", "room", "half")),
        reason=strategies.sampled_from(REASONS),
        stage=strategies.sampled_from(STAGES),
        debit=strategies.sampled_from(DEBITS),
        push=strategies.sampled_from(PUSHES),
    )
    def a_bank_opens_a_dispute(
        self,
        data: strategies.DataObject,
        part: str,
        reason: str,
        stage: Stage,
        debit: Debit,
        push: Push,
    ) -> None:
        disputed = data.draw(strategies.sampled_from(self.run(disputable(self.worker))))
        amount = disputed.room if part == "room" else max(1, disputed.room // 2)
        assert self.run(
            open_dispute(self.world, disputed.id, amount, reason, stage, debit, push)
        )

    @precondition(lambda self: self.run(self._movable()) != [])
    @rule(
        data=strategies.data(),
        debit=strategies.sampled_from(DEBITS),
        push=strategies.sampled_from(PUSHES),
    )
    def its_bank_goes_on(
        self, data: strategies.DataObject, debit: Debit, push: Push
    ) -> None:
        theirs = data.draw(strategies.sampled_from(self.run(self._movable())))
        outcome = data.draw(strategies.sampled_from(next_outcomes(theirs)))
        self.run(bank_moves(self.world, theirs.id, outcome, debit, push))

    @precondition(lambda self: self.run(self._lost_ones()) != [])
    @rule(data=strategies.data(), lost_again=strategies.booleans())
    def a_loss_is_decided_on_and_won_after_all(
        self, data: strategies.DataObject, lost_again: bool
    ) -> None:
        """Walked whole: a decision stands as its loss is taken back."""
        row = data.draw(strategies.sampled_from(self.run(self._lost_ones())))
        self._decide(
            row, row.decisions + 1, DisputeBearer.MERCHANT, DisputeCause.NOT_RECEIVED
        )
        outcomes: tuple[Literal["won", "lost"], ...] = ("won",)
        if lost_again:
            outcomes = ("won", "lost")
        for outcome in outcomes:
            if not self.run(
                bank_moves(
                    self.world,
                    row.provider_dispute_id,
                    outcome,
                    "with_notice",
                    "once",
                )
            ):
                return  # accepted, or its room is another's

    # --- the people -------------------------------------------------------

    @precondition(lambda self: self.run(our_disputes(self.worker)) != [])
    @rule(
        data=strategies.data(),
        kind=strategies.sampled_from(("evidence", "acceptance")),
        form=strategies.sampled_from(("fresh", "fresh", "stale", "twice")),
        any_state=strategies.sampled_from((False, False, False, True)),
        then=strategies.sampled_from(
            ("nothing", "it is sent", "crash before", "crash after")
        ),
    )
    def a_person_answers(
        self,
        data: strategies.DataObject,
        kind: AnswerKind,
        form: str,
        any_state: bool,
        then: str,
    ) -> None:
        """`then`: what the worker does with it at once."""
        rows = self.run(our_disputes(self.worker))
        if not any_state:
            rows = to_answer(rows) or rows
        row = data.draw(strategies.sampled_from(rows))
        number = row.answers + 1
        if form == "stale":
            number = max(1, row.answers)
        self._answer(row, number, kind)
        if form == "twice":
            for now in self.run(our_disputes(self.worker)):
                if now.id == row.id:
                    self._answer(now, number, kind)
        if then == "it is sent":
            self.run(run_only(self.worker, self.world, ANSWER_ONLY))
        elif then != "nothing":
            for candidate in self._due(ANSWER_ONLY):
                self._crash_around(candidate, with_call=then == "crash after")

    def _answer(
        self,
        row: DisputeRow,
        number: int,
        kind: AnswerKind,
    ) -> None:
        """What is refused, and why, is worked out here from what the page shows."""
        refusals: set[str] = set()
        if number != row.answers + 1:
            refusals.add("answered_meanwhile")
        if row.on_its_way:
            refusals.add("on_its_way")
        answered = row.dispute_answered
        match row.state:
            case DisputeStatus.INQUIRY:
                answered = row.inquiry_answered
                if kind == "acceptance":
                    refusals.add("nothing_to_accept")
            case DisputeStatus.NEEDS_RESPONSE:
                pass
            case DisputeStatus.UNDER_REVIEW:
                answered = True
            case (
                DisputeStatus.WON
                | DisputeStatus.LOST
                | DisputeStatus.ACCEPTED
                | DisputeStatus.CLOSED
            ):
                refusals.add("over")
        if answered:
            refusals.add("answered")
        if self.clock[0] >= row.respond_by:
            refusals.add("past_deadline")
        sent = self.run(send_answer(self.worker, self.world, row.id, number, kind))
        match sent:
            case AnswerDecided():
                assert refusals == set(), (row, refusals)
            case AnswerNotDecided(reason=reason):
                assert reason in refusals, (row, reason, refusals)
                self.met.add(f"answer refused: {reason}")

    @precondition(lambda self: self.run(our_disputes(self.worker)) != [])
    @rule(
        data=strategies.data(),
        bearer=strategies.sampled_from(
            (DisputeBearer.MERCHANT, DisputeBearer.MERCHANT, DisputeBearer.OURS)
        ),
        cause=strategies.sampled_from(CAUSES),
        form=strategies.sampled_from(("fresh", "fresh", "stale", "twice")),
        any_state=strategies.sampled_from((False, False, False, True)),
    )
    def a_person_decides_who_bears_it(
        self,
        data: strategies.DataObject,
        bearer: DisputeBearer,
        cause: DisputeCause,
        form: str,
        any_state: bool,
    ) -> None:
        rows = self.run(our_disputes(self.worker))
        if not any_state:
            rows = to_decide(rows) or rows
        row = data.draw(strategies.sampled_from(rows))
        number = row.decisions + 1
        if form == "stale":
            number = max(1, row.decisions)
        self._decide(row, number, bearer, cause)
        if form == "twice":
            for now in self.run(our_disputes(self.worker)):
                if now.id == row.id:
                    self._decide(now, number, bearer, cause)

    def _decide(
        self,
        row: DisputeRow,
        number: int,
        bearer: DisputeBearer,
        cause: DisputeCause,
    ) -> None:
        """As `_answer`. A merchant bears what was lost and the PSP's fee, less the
        conversion fee."""
        refusals: set[str] = set()
        if number != row.decisions + 1:
            refusals.add("decided_meanwhile")
        if row.borne_minor == 0:
            refusals.add("not_lost")
        if bearer == DisputeBearer.MERCHANT:
            if cause not in MERCHANTS_CAUSES:
                refusals.add("not_the_merchants_cause")
            if row.order_id is None:
                refusals.add("no_order")
            if not row.fees_known:
                refusals.add("not_settled")
        note = "seen at the PSP" if cause == DisputeCause.OTHER else ""
        decided = self.run(
            send_decision(
                self.worker,
                self.world,
                row.id,
                number,
                DisputeVerdict(bearer, cause, note),
            )
        )
        match decided:
            case DisputeDecided(borne=borne):
                assert refusals == set(), (row, refusals)
                assert bears(bearer, decided), (row, decided)
                if borne is not None:
                    assert borne.lost.amount_minor == row.borne_minor, (row, borne)
                    assert borne.fee_minor == row.fee_minor, (row, borne)
                    assert borne.conversion_fee_minor <= row.borne_minor, borne
            case DisputeNotDecided(reason=reason):
                assert reason in refusals, (row, reason, refusals)
                self.met.add(f"decision refused: {reason}")

    # --- refunds and cancelling beside it ---------------------------------

    @precondition(lambda self: self.run(self._orders()) != [])
    @rule(data=strategies.data(), units=strategies.sampled_from((1, 1, 2)))
    def units_are_refunded(self, data: strategies.DataObject, units: int) -> None:
        order_id = data.draw(strategies.sampled_from(self.run(self._orders())))

        async def step() -> None:
            async with transaction(self.worker):
                order = await lock_order(self.worker, order_id)
                assert order is not None
                made = await request_refund(
                    self.worker,
                    order,
                    RefundReason.WITHDRAWAL,
                    [RefundUnits(0, units)],
                    ACTOR,
                    self.clock[0],
                    self.rng,
                )
            states: set[bool] = set()
            for row in await our_disputes(self.worker):
                if row.order_id == order_id:
                    states.add(is_open(row.state))
            match made:
                case RefundMade():
                    assert True not in states, made
                case NotRefundable(reason=reason):
                    assert reason in (
                        "more_than_left",
                        "disputed",
                        "taken_by_dispute",
                    ), made
                    assert (reason == "disputed") <= (True in states), made
                    self.met.add(f"refund refused: {reason}")

        self.run(step())

    @precondition(lambda self: self.run(stuck_refunds(self.worker)) != [])
    @rule(data=strategies.data())
    def a_person_tries_a_refund_again(self, data: strategies.DataObject) -> None:
        stuck = data.draw(strategies.sampled_from(self.run(stuck_refunds(self.worker))))
        if stuck.standing == 0:
            self._try_again(stuck)

    def _try_again(self, stuck: StuckRefund) -> None:
        sent = self.run(send_try_again(self.worker, self.world, stuck.id, stuck.tries))
        match sent:
            case TriedAgain():
                pass
            case DisputeOpen():
                self.met.add("not tried again: one is open")
            case NotStuck() | TriedSince():
                raise AssertionError((stuck, sent))

    @precondition(lambda self: self.run(refunds_there(self.worker, "pending")) != [])
    @rule(
        data=strategies.data(),
        outcome=strategies.sampled_from(("succeeded", "failed")),
        push=strategies.sampled_from(PUSHES),
    )
    def a_refund_ends(
        self, data: strategies.DataObject, outcome: str, push: Push
    ) -> None:
        pending = self.run(refunds_there(self.worker, "pending"))
        chosen = data.draw(strategies.sampled_from(pending))
        assert self.run(end_refund(self.world, chosen, outcome, push))

    @precondition(lambda self: self.run(cancel_actions.not_asked(self.worker)) != [])
    @rule(data=strategies.data())
    def an_order_is_cancelled(self, data: strategies.DataObject) -> None:
        """No parcel here is ever scanned, so its carrier takes it back."""
        order = data.draw(
            strategies.sampled_from(self.run(cancel_actions.not_asked(self.worker)))
        )
        self.run(
            cancel_actions.ask(self.worker, order.id, ACTOR, self.clock[0], self.rng)
        )

    # --- the PSP ----------------------------------------------------------

    @precondition(lambda self: self.run(self._faults_waiting()) < 2)
    @rule(
        operation=strategies.sampled_from(("evidence", "evidence", "accept")),
        fault=strategies.sampled_from(ANSWER_FAULTS),
    )
    def the_next_answer_goes_wrong(self, operation: str, fault: str) -> None:
        self.run(script_fault(self.world, operation, fault))

    @precondition(lambda self: self.run(self._faults_waiting()) < 2)
    @rule(
        operation=strategies.sampled_from(("get", "get", "refund")),
        fault=strategies.sampled_from(READ_FAULTS),
    )
    def the_next_look_or_refund_goes_wrong(self, operation: str, fault: str) -> None:
        self.run(script_fault(self.world, operation, fault))

    @rule()
    def the_next_connection_is_refused(self) -> None:
        self.world.network.refuse_next = 1

    @precondition(lambda self: self.run(disputable(self.worker)) != [])
    @rule(
        data=strategies.data(),
        reply=strategies.sampled_from(("comes", "comes", "is lost", "is lost")),
        ends=strategies.sampled_from(("not yet", "not yet", "won", "lost")),
        kind=strategies.sampled_from(("evidence", "acceptance")),
    )
    def an_inquiry_is_answered_and_becomes_a_dispute(
        self,
        data: strategies.DataObject,
        reply: str,
        ends: Literal["not yet", "won", "lost"],
        kind: AnswerKind,
    ) -> None:
        """Walked whole: the PSP takes the inquiry's evidence, at times without our
        hearing so; its bank goes on, at times to the end, before we ask again with the
        same key; and the dispute is answered anew. `kind`: with what."""
        disputed = data.draw(strategies.sampled_from(self.run(disputable(self.worker))))
        assert self.run(
            open_dispute(
                self.world,
                disputed.id,
                disputed.room,
                REASONS[0],
                "inquiry",
                "with_notice",
                "once",
            )
        )
        theirs = self.run(disputes_there(self.worker))[-1].id
        row = self._hear_of(theirs)
        if row is None:
            return
        if reply == "is lost" and self.run(self._faults_waiting()) == 0:
            self.run(script_fault(self.world, "evidence", "timeout_after_work"))
        self._answer(row, row.answers + 1, "evidence")
        self.run(run_only(self.worker, self.world, ANSWER_ONLY))
        row = self._row(theirs)
        assert row is not None
        lost = row.on_its_way
        self._answer(row, row.answers + 1, "evidence")
        assert self.run(bank_moves(self.world, theirs, "opened", "with_notice", "once"))
        if ends != "not yet":
            assert self.run(bank_moves(self.world, theirs, ends, "with_notice", "once"))
            if lost:
                self.met.add(TOLD_LATE)
        self.clock[0] += timedelta(minutes=10)
        self.run(run_only(self.worker, self.world, ANSWER_ONLY))
        row = self._hear_of(theirs)
        assert row is not None
        self._answer(row, row.answers + 1, kind)

    @precondition(lambda self: self.run(stuck_refunds(self.worker)) != [])
    @rule(data=strategies.data())
    def a_dispute_opens_on_a_payment_with_a_stuck_refund(
        self, data: strategies.DataObject
    ) -> None:
        """Walked whole: a person who tries the refund again is told to wait."""
        found: list[Disputable] = []
        for disputed in self.run(disputable(self.worker)):
            if self.run(self._has_stuck_refund(disputed.id)):
                found.append(disputed)
        if not found:
            return
        disputed = data.draw(strategies.sampled_from(found))
        assert self.run(
            open_dispute(
                self.world,
                disputed.id,
                disputed.room,
                REASONS[0],
                "dispute",
                "with_notice",
                "once",
            )
        )
        if self._hear_of(self.run(disputes_there(self.worker))[-1].id) is None:
            return
        for stuck in self.run(stuck_refunds(self.worker)):
            if stuck.standing == 0:
                self._try_again(stuck)

    def _hear_of(self, theirs: PspDisputeId) -> DisputeRow | None:
        """Its news read now; none if a fault keeps it from us."""
        self.clock[0] += self.world.shop.account.settlement_interval
        self.world.network.refuse_next = 0
        self.run(run_only(self.worker, self.world, NEWS_ONLY))
        return self._row(theirs)

    def _row(self, theirs: PspDisputeId) -> DisputeRow | None:
        for row in self.run(our_disputes(self.worker)):
            if row.provider_dispute_id == theirs:
                return row
        return None

    @rule()
    def the_psp_sends_everything_again(self) -> None:
        self.run(send_events_again(self.world, everything=True))

    @precondition(lambda self: self.run(self._movable()) != [])
    @rule(data=strategies.data())
    def settlement_comes_before_the_news(self, data: strategies.DataObject) -> None:
        """Walked whole: money moves, our webhook refuses the news, and the batch with
        it is read first."""
        theirs = data.draw(strategies.sampled_from(self.run(self._movable())))
        for outcome in ("debited", "won", "lost"):
            if outcome in next_outcomes(theirs):
                self.run(
                    bank_moves(
                        self.world, theirs.id, outcome, "with_notice", "bad_signature"
                    )
                )
                break
        self.world.network.refuse_next = 0
        self.run(take_payment(self.worker, self.world, "invoiced", CUSHION, 1, "card"))
        self.run(cut(self.world))
        for _ in range(2):  # an `api` account lists the lines a while later
            self.clock[0] += self.world.shop.account.settlement_interval
            self.run(run_only(self.worker, self.world, SETTLEMENT_ONLY))

    @precondition(
        lambda self: (
            self.world.shop.account.status_mode == StatusMode.PUSH_FAT
            and self.run(self._movable()) != []
        )
    )
    @rule(data=strategies.data())
    def later_news_comes_first(self, data: strategies.DataObject) -> None:
        """Walked whole: our webhook refuses the news of one move and takes that of the
        next, and the first comes again after it. Its own words say which was last."""
        theirs = data.draw(strategies.sampled_from(self.run(self._movable()))).id
        for push in ("bad_signature", "once"):
            for now in self.run(self._movable()):
                if now.id == theirs:
                    outcome = data.draw(strategies.sampled_from(next_outcomes(now)))
                    self.run(
                        bank_moves(self.world, theirs, outcome, "with_notice", push)
                    )
            self.clock[0] += timedelta(minutes=1)
            self.run(run_only(self.worker, self.world, NEWS_ONLY))
        self.clock[0] += timedelta(minutes=1)
        self.run(send_events_again(self.world, everything=False))
        self.run(run_only(self.worker, self.world, NEWS_ONLY))

    @rule()
    def the_news_is_decoded(self) -> None:
        """And no more, so that what applies it is due."""
        self.run(run_only(self.worker, self.world, DECODE_ONLY))

    @rule()
    def the_news_is_applied(self) -> None:
        """And no more, so that what waits for a dispute's end is due."""
        self.run(run_only(self.worker, self.world, NEWS_ONLY))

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

    @precondition(lambda self: self._due(DISPUTE_CALLS) != [])
    @rule(data=strategies.data(), with_call=strategies.booleans())
    def crash_around_a_dispute_call(
        self, data: strategies.DataObject, with_call: bool
    ) -> None:
        candidate = data.draw(strategies.sampled_from(self._due(DISPUTE_CALLS)))
        self._crash_around(candidate, with_call=with_call)

    def _crash_around(self, candidate: Candidate, *, with_call: bool) -> None:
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

    @precondition(lambda self: self._due((*DECODE_ONLY, *DISPUTE_LOCAL_STEPS)) != [])
    @rule(data=strategies.data())
    def crash_inside_a_dispute_step(self, data: strategies.DataObject) -> None:
        self.run(run_only(self.worker, self.world, DECODE_ONLY))
        due = self._due(DISPUTE_LOCAL_STEPS)
        if not due:
            return
        candidate = data.draw(strategies.sampled_from(due))
        self.met.add(f"crash in {candidate.consumer.value}")
        self.run(crash_in_a_local_step(candidate, self.clock[0], self.rng))

    @precondition(lambda self: self.run(self._handled()) != [])
    @rule(data=strategies.data())
    def a_dispute_step_meets_its_fact_again(self, data: strategies.DataObject) -> None:
        chosen = data.draw(strategies.sampled_from(self.run(self._handled())))
        self.met.add(f"met again: {chosen.consumer}")
        self.run(meet_again(chosen, self.clock[0], self.rng))

    @rule(seconds=strategies.integers(min_value=0, max_value=600))
    def clock_moves(self, seconds: int) -> None:
        self.clock[0] += timedelta(seconds=seconds)

    @rule()
    def clock_passes_the_settlement_interval(self) -> None:
        self.clock[0] += self.world.shop.account.settlement_interval

    @precondition(lambda self: self.run(self._deadlines()) != [])
    @rule(before=strategies.booleans())
    def clock_comes_to_a_deadline(self, before: bool) -> None:
        """`before`: an answer decided on in time may still get there too late."""
        first = self.run(self._deadlines())[0]
        early = timedelta(minutes=1) if before else timedelta()
        self.clock[0] = max(self.clock[0], first.respond_by - early)

    # --- checks ----------------------------------------------------------

    @invariant()
    def every_stored_moment_lies_within_the_run(self) -> None:
        self.run(check_moments(self.worker, RUN_START, self.clock[0]))

    @invariant()
    def the_trace_holds_the_state(self) -> None:
        if replay.tracing():
            replay.write_table_digests(self.run(table_digests_async(self.worker)))

    @precondition(lambda self: self.started)
    @invariant()
    def the_rules_hold(self) -> None:
        self.run(self._check_now())

    async def _check_now(self) -> None:
        await check_every_action(self.worker)
        await check_refunds(self.worker, self.world.late)
        await check_disputes(self.worker, self.world.network.arrived, self.world.keyed)
        now = await moment_now(self.worker)
        await check_no_refund_started_beside_a_dispute(self.worker, self.before, now)
        self.before = now
        if await lines_waiting(self.worker):
            self.met.add("a dispute's line waited")

    # --- helpers ---------------------------------------------------------

    def _run(self, candidate: Candidate) -> None:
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

    def _due(self, among: tuple[ConsumerName, ...]) -> list[Candidate]:
        due: list[Candidate] = []
        for candidate in self.run(find_candidates(self.worker, self.clock[0], 50)):
            if candidate.consumer in among:
                due.append(candidate)
        return due

    async def _handled(self) -> list[StoredDelivery]:
        found: list[StoredDelivery] = []
        for handled in await handled_locally(self.worker):
            if ConsumerName(handled.consumer) in DISPUTE_LOCAL_STEPS:
                found.append(handled)
        return found

    async def _movable(self) -> list[TheirDispute]:
        return [
            each for each in await disputes_there(self.worker) if next_outcomes(each)
        ]

    async def _lost_ones(self) -> list[DisputeRow]:
        return to_decide(await our_disputes(self.worker))

    async def _deadlines(self) -> list[DisputeRow]:
        """Of those to answer, the nearest first."""
        waiting: list[DisputeRow] = []
        for row in to_answer(await our_disputes(self.worker)):
            if self.clock[0] < row.respond_by:
                waiting.append(row)
        return sorted(waiting, key=lambda row: (row.respond_by, row.id))

    async def _faults_waiting(self) -> int:
        return await one_value(
            self.worker,
            "SELECT count(*) FROM fake_vendor.psp_fake_fault_next",
            {},
            int,
        )

    async def _has_stuck_refund(self, payment_id: PspPaymentId) -> bool:
        return await has_row(
            self.worker,
            "SELECT 1 FROM refund r JOIN payment_attempt a ON a.id = r.attempt_id"
            " WHERE a.provider_payment_id = %(payment)s"
            " AND r.state IN ('failed', 'needs_person') LIMIT 1",
            {"payment": payment_id},
        )

    async def _orders(self) -> list[OrderId]:
        found = await fetch_all(
            self.worker, "SELECT id FROM order_ ORDER BY id", {}, _OrderRow
        )
        return [row.id for row in found]

    async def _reached(self) -> set[str]:
        reached = self.met | await disputes_reached(self.worker)
        if await has_row(
            self.worker,
            "SELECT 1 FROM dispute_event a JOIN dispute_event b"
            " ON b.dispute_id = a.dispute_id"
            " WHERE a.occurred_at < b.occurred_at AND a.recorded_at > b.recorded_at"
            " LIMIT 1",
            {},
        ):
            reached.add(LATE_NEWS)
        return reached & set(MILESTONES)

    async def _drain_and_check(self) -> None:
        await drain_disputes(self.worker, self.world)
        await self._check_now()
        await check_drained(self.worker)
        await check_refunds_drained(self.worker, self.world.late)
        await check_settlement_drained(self.worker)
        await check_disputes_drained(self.worker)
        await check_moments(self.worker, RUN_START, self.clock[0])
        if replay.tracing():
            replay.write_table_digests(await table_digests_async(self.worker))


def test_each_dispute_is_booked_answered_and_borne_once_through_crashes_and_faults(
    migrated_test_database: str,
    hypothesis_profile: Profile,
) -> None:
    TALLY.clear()
    machine_settings = settings(deadline=None)

    def one_round(each: rounds.Round) -> None:
        replay.run_machine(DisputeFlow, machine_settings, each=each)

    rounds.run(
        "dispute-flow",
        MILESTONES,
        TALLY,
        one_round,
        examples=examples(hypothesis_profile, 30),
        reach_dir=reach.REACH_DIR,
    )
