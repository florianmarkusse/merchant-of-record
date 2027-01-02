"""Payouts (docs/design-payouts.md §11) as a Hypothesis state machine against mor_test,
the fake PSP, the fake rail, the fake bank and the worker: from orders that arrived to
what our bank shows of the merchant's money.

The run starts deep: one merchant or two, with orders that arrived long ago and whose
money is in our bank, on the 1st of a month, with their first payouts due, waiting for
a person, approved, sent, or lost on their way to the rail. The rail's wiring is drawn:
its duplicate guard, how it tells us of a transfer, whether a conversion settles later,
its limit per transfer; as is what its account holds, down to nothing or another
currency.
Actions: the month turns; a person approves or refuses, from a page that may be old,
and changes the terms or the currency a merchant is paid in; the rail pays, fails or
sends back a transfer, settles, fails, loses its reply, and makes what a person had
given up; a person asks it again, also for one that was paid, gives up, or says what an
entry of the bank is; the bank books, and hides a reference or takes a charge; buyers
return, dispute and are refunded beside all that; run a delivery, crash around a call or
in a step, or let one meet its fact again; the clock moves.

After every action, the rules in payment_checks.py, refund_checks.py, dispute_checks.py
and payout_checks.py. After draining, every payout ended as the rail has it, and every
in-transit account is zero, unless the bank hid what an entry was or a person said so.
"""

import asyncio
import random
import uuid
from collections import Counter
from collections.abc import Coroutine, Iterable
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
from postgresql_kit.rows import (
    all_values,
    one_value,
)

from mor.db.connect import Connection, connect
from mor.disputes.decisions import DisputeVerdict
from mor.disputes.records import DisputeBearer, DisputeCause
from mor.ids import MerchantId, OrderId
from mor.messaging.delivery import Candidate
from mor.messaging.guard import DuplicateGuard
from mor.messaging.routing import ConsumerName
from mor.messaging.worker import find_candidates
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.orders.store import lock_order
from mor.payouts.balance import merchant_balance
from mor.payouts.records import PayoutState
from mor.psp.port import CaptureMode, SettlementMode, StatusMode
from mor.rails.port import RailStatusMode
from mor.refunds.records import RefundReason
from mor.refunds.requests import RefundUnits, request_refund
from tests.budget import Profile, examples
from tests.flow import reach
from tests.flow.dispute_actions import (
    REASONS,
    bank_moves,
    disputable,
    disputes_there,
    open_dispute,
    our_disputes,
    send_decision,
    to_decide,
)
from tests.flow.dispute_checks import check_disputes, check_disputes_drained
from tests.flow.payment_checks import (
    catch_up,
    check_bank_drained,
    check_bank_matches,
    check_drained,
    check_every_action,
    check_settlement_drained,
    crash_in_a_local_step,
    handled_of,
    meet_again,
)
from tests.flow.payout_actions import (
    BANK_LOOKS,
    BEGINS,
    DECODING,
    GATHERING,
    HOLDS,
    MOVING,
    PAYOUT_CALLS,
    PAYOUT_LOCAL_STEPS,
    RAIL_BANK_FAULTS,
    RAIL_FAULTS,
    RAIL_POLLS,
    RAIL_PUSHES,
    Begins,
    Holds,
    Link,
    OfStuck,
    OurConversion,
    OurTransfer,
    Outcome,
    Paying,
    Plan,
    RailBankFault,
    RailFault,
    RailPush,
    WaitingPayout,
    a_conversion_arrives_late,
    a_transfer_arrives_late,
    approve_open_claim,
    ask_for_a_return,
    bank_day,
    book_banks,
    claims_open,
    drain_payouts,
    end_transfer,
    links_offered,
    lose_the_first_calls,
    make_paying,
    month_turns,
    next_numbers,
    next_outcomes,
    orders_of,
    our_conversions,
    our_transfers,
    payouts_waiting,
    press_approve,
    press_conversion,
    press_destination,
    press_link,
    press_look_for_money,
    press_refuse,
    press_terms,
    press_transfer,
    run_months_payouts,
    script_bank_fault,
    script_rail_fault,
    send_rail_events_again,
    settle_conversions,
    start_paying,
    transfers_sent,
    transfers_there,
)
from tests.flow.payout_checks import (
    PAYOUT_REACHED,
    check_one_run_is_scheduled,
    check_payouts,
    check_payouts_drained,
    check_runs_took_all_that_was_payable,
    payouts_reached,
)
from tests.flow.refund_actions import Refunding, cut, run_only
from tests.flow.refund_checks import check_refunds, check_refunds_drained
from tests.flow.run_rng import run_rngs
from tests.helpers import (
    TEST_URL,
    crash_around_a_call,
    deliver,
    due_of,
    empty_tables,
    trace_state,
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
from tests.payouts.support import top_up
from tests.quote.fixtures import quote_market
from tests.run_clock import RUN_START, check_moments


MILESTONES = (
    *PAYOUT_REACHED,
    "not approved: decided before",
    "not approved: the account changed",
    "a person linked an entry",
    "a link refused",
    "crash around payout_fund",
    "crash around rail_convert",
    "crash around rail_transfer_create",
    "crash in merchant_payout_run",
    "crash in rail_event_apply",
    "crash in bank_entry_match",
    "met again: merchant_payout_run",
    "met again: rail_event_apply",
    "met again: bank_entry_match",
)
SOME_MONEY = Money(5_000, Currency.SGD)
TALLY: Counter[str] = Counter()


def _any_of[T: str](consumers: Iterable[T]) -> strategies.SearchStrategy[T]:
    """The step first, then one of its deliveries: a run has many entries of the bank
    and few events of the rail."""
    return strategies.sampled_from(sorted(set(consumers)))


class PayoutFlow(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.loop = asyncio.new_event_loop()
        self.run(empty_tables(TEST_URL))
        self.clock = [RUN_START]
        self.rng: random.Random  # drawn by the run's first action
        wired = wire(TEST_URL, lambda: self.clock[0], lambda: self.rng)
        self.wired = wired
        self.worker: Connection = self.run(connect(TEST_URL))
        self.state: Paying  # made by the run's first action
        self.started = False
        self.met: set[str] = set()

    def run[T](self, step: Coroutine[object, object, T]) -> T:
        return self.loop.run_until_complete(step)

    def teardown(self) -> None:
        try:
            if self.started:
                self.run(self._drain_and_check())
                reached = self.met | self.run(payouts_reached(self.worker))
                reach.record(TALLY, reached & set(MILESTONES))
        finally:
            self.run(self.wired.http.aclose())
            self.run(self.wired.control.aclose())
            self.run(self.worker.close())
            self.loop.close()

    # --- the deep start --------------------------------------------------

    @initialize(
        rng=run_rngs(),
        paid_in=strategies.sampled_from((Currency.SGD, Currency.SGD, Currency.VND)),
        guard=strategies.sampled_from(
            (DuplicateGuard.VENDOR_CONSTRAINT, DuplicateGuard.NONE)
        ),
        mode=strategies.sampled_from(list(RailStatusMode)),
        settles_later=strategies.booleans(),
        holds=strategies.sampled_from(HOLDS),
        most_minor=strategies.sampled_from((None, None, 3_000)),
        reserve_bps=strategies.sampled_from((0, 500, 1_000)),
        minimum_minor=strategies.sampled_from((1_000, 1_000, 6_000)),
        orders=strategies.sampled_from(((1,), (2,), (1, 1), (1, 1), (2, 1))),
        claimed=strategies.booleans(),
        begins=strategies.sampled_from(BEGINS),
        bank_fault=strategies.sampled_from((None, None, *RAIL_BANK_FAULTS)),
    )
    def orders_arrived_long_ago(
        self,
        rng: random.Random,
        paid_in: Currency,
        guard: DuplicateGuard,
        mode: RailStatusMode,
        settles_later: bool,
        holds: Holds,
        most_minor: int | None,
        reserve_bps: int,
        minimum_minor: int,
        orders: tuple[int, ...],
        claimed: bool,
        begins: Begins,
        bank_fault: RailBankFault | None,
    ) -> None:
        self.rng = rng
        plan = Plan(
            paid_in=paid_in,
            guard=guard,
            mode=mode,
            settles_later=settles_later,
            holds=holds,
            most_minor=most_minor,
            reserve_bps=reserve_bps,
            minimum_minor=minimum_minor,
            orders=orders,
            claimed=claimed,
            begins=begins,
            bank_faults=() if bank_fault is None else (bank_fault,),
        )

        async def step() -> None:
            shop = await make_shop(
                TEST_URL,
                self.wired.control,
                Wiring(
                    status_mode=StatusMode.PUSH_FAT,
                    capture_mode=CaptureMode.SALE,
                    guard=DuplicateGuard.VENDOR_CONSTRAINT,
                    settlement_mode=SettlementMode.API,
                ),
                rng,
            )
            quoted = await quoted_session(
                TEST_URL, shop.merchant_id, SGD_PRICE, rng, self.clock[0]
            )
            setup = Setup(
                url=TEST_URL,
                wired=self.wired,
                clock=self.clock,
                shop=shop,
                session_id=quoted.session_id,
                option=quoted.option,
                rng=rng,
            )
            world = Refunding(
                http=self.wired.http,
                control=self.wired.control,
                network=self.wired.network,
                clock=self.clock,
                rng=rng,
                shop=shop,
                keyed=True,
                late=set(),
            )
            self.state = await make_paying(
                self.worker, setup, world, quote_market(), plan
            )
            for consumer in await start_paying(self.worker, self.state, plan):
                self.met.add(f"crash around {consumer.value}")

        self.run(step())
        self.started = True

    # --- the month, and the people who decide -----------------------------

    @rule(rates=strategies.sampled_from(("fresh", "fresh", "fresh", "old")))
    def the_month_turns(self, rates: str) -> None:
        """The runs that are due, and no more."""

        async def step() -> None:
            if rates == "fresh":
                await month_turns(self.worker, self.state)
            else:
                self.clock[0] += timedelta(days=31)
            await run_months_payouts(self.worker, self.state)
            await check_runs_took_all_that_was_payable(
                self.worker, self.state.merchants, self.clock[0]
            )

        self.run(step())

    @precondition(lambda self: self.run(payouts_waiting(self.worker)) != [])
    @rule(
        data=strategies.data(),
        form=strategies.sampled_from(("fresh", "fresh", "fresh", "stale", "twice")),
        then=strategies.sampled_from(("nothing", "it is gathered", "it goes out")),
    )
    def a_person_approves(
        self, data: strategies.DataObject, form: str, then: str
    ) -> None:
        payout = data.draw(
            strategies.sampled_from(self.run(payouts_waiting(self.worker)))
        )
        self._approve(payout, stale=form == "stale")
        if form == "twice":
            self._approve_again(payout)
        if then == "it is gathered":
            self.run(run_only(self.worker, self.state.world, GATHERING))
        elif then == "it goes out":
            self.run(run_only(self.worker, self.state.world, PAYOUT_CALLS))

    def _approve_again(self, payout: WaitingPayout) -> None:
        note = self.run(press_approve(self.state, payout))
        assert "decided before" in note, note
        self.met.add("not approved: decided before")

    def _approve(self, payout: WaitingPayout, *, stale: bool) -> None:
        """What the page answers is worked out here from what it showed."""
        balance = self.run(
            merchant_balance(self.worker, payout.merchant_id, self.clock[0])
        )
        short = False
        for each in balance.currencies:
            short = short or each.payable_minor < 0
        note = self.run(press_approve(self.state, payout, stale=stale))
        if stale:
            assert "the account changed" in note, note
            self.met.add("not approved: the account changed")
        elif payout.currency != payout.paid_in or short:
            assert not note.startswith(("approved", "not approved")), note
        else:
            assert note.startswith("approved"), note

    @precondition(lambda self: self.run(payouts_waiting(self.worker)) != [])
    @rule(
        data=strategies.data(),
        why=strategies.sampled_from(("refunded", "paid elsewhere")),
    )
    def a_payout_no_longer_fits_when_approved(
        self, data: strategies.DataObject, why: str
    ) -> None:
        """Walked whole: a unit is refunded or the merchant is paid in another currency,
        a person approves, and the month is run again."""
        waiting = self.run(payouts_waiting(self.worker))
        payout = data.draw(strategies.sampled_from(waiting))
        if why == "refunded":
            for order_id in self.run(orders_of(self.worker, payout.id)):
                self.run(self._refund(order_id, 1))
        else:
            other = Currency.VND
            if payout.currency == Currency.VND:
                other = Currency.SGD
            numbers = self.run(next_numbers(self.worker, payout.merchant_id))
            self.run(
                press_destination(
                    self.state, payout.merchant_id, numbers.destination, other
                )
            )
        for now in self.run(payouts_waiting(self.worker)):
            if now.id == payout.id:
                self._approve(now, stale=False)
        self.run(run_months_payouts(self.worker, self.state))

    @precondition(lambda self: self.run(payouts_waiting(self.worker)) != [])
    @rule(
        data=strategies.data(),
        fault=strategies.sampled_from((None, "charge", "no_reference", "no_reference")),
        outcomes=strategies.sampled_from(
            (("paid",), ("failed",), ("paid", "returned"), ("paid", "returned"))
        ),
        dies=strategies.sampled_from(
            ("never", "never", "before it is sent", "once the rail answered")
        ),
    )
    def every_payout_goes_out(
        self,
        data: strategies.DataObject,
        fault: RailBankFault | None,
        outcomes: tuple[Outcome, ...],
        dies: Literal["never", "before it is sent", "once the rail answered"],
    ) -> None:
        """Walked whole: approved, gathered, sent and ended, and our bank shows it,
        at times so that a person has to say what it is. `dies`: every worker that
        moves the money."""
        for payout in self.run(payouts_waiting(self.worker)):
            form = data.draw(strategies.sampled_from(("fresh", "stale", "twice")))
            if form == "stale":
                self._approve(payout, stale=True)
            self._approve(payout, stale=False)
            if form == "twice":
                self._approve_again(payout)
        if fault is not None:
            self.run(script_bank_fault(self.state, fault))
        self.run(settle_conversions(self.state))
        if dies != "never":
            self.run(run_only(self.worker, self.state.world, GATHERING))
            for candidate in self._due(MOVING):
                self._crash_around(candidate, dies == "once the rail answered")
            self.clock[0] += RAIL_POLLS
        self.run(catch_up(self.worker, self.wired.http, self.clock[0], self.rng))
        for outcome in outcomes:
            for theirs in self.run(transfers_there(self.worker)):
                if outcome in next_outcomes(theirs):
                    self.run(end_transfer(self.state, theirs.id, outcome, "once"))
        self.run(bank_day(self.worker, self.state))
        offered = self.run(links_offered(self.worker, self.state))
        if offered:
            self._link(
                data.draw(strategies.sampled_from(offered)),
                twice=data.draw(strategies.booleans()),
            )

    @precondition(lambda self: self.run(payouts_waiting(self.worker)) != [])
    @rule(data=strategies.data())
    def a_person_refuses(self, data: strategies.DataObject) -> None:
        payout = data.draw(
            strategies.sampled_from(self.run(payouts_waiting(self.worker)))
        )
        self.run(press_refuse(self.state, payout.id))

    @precondition(
        lambda self: self.run(payouts_waiting(self.worker, PayoutState.FUNDING)) != []
    )
    @rule(data=strategies.data())
    def a_person_looks_for_money(self, data: strategies.DataObject) -> None:
        funding = self.run(payouts_waiting(self.worker, PayoutState.FUNDING))
        payout = data.draw(strategies.sampled_from(funding))
        self.run(press_look_for_money(self.state, payout.id))

    @rule(
        data=strategies.data(),
        what=strategies.sampled_from(("terms", "account", "account")),
        currency=strategies.sampled_from((Currency.SGD, Currency.VND)),
        percent=strategies.sampled_from((0, 5, 10)),
        stale=strategies.sampled_from((False, False, True)),
    )
    def a_person_changes_the_settings(
        self,
        data: strategies.DataObject,
        what: str,
        currency: Currency,
        percent: int,
        stale: bool,
    ) -> None:
        paid_one: MerchantId = data.draw(strategies.sampled_from(self.state.merchants))
        numbers = self.run(next_numbers(self.worker, paid_one))
        earlier = 1 if stale else 0
        if what == "terms":
            note = self.run(
                press_terms(self.state, paid_one, numbers.terms - earlier, percent)
            )
        else:
            note = self.run(
                press_destination(
                    self.state, paid_one, numbers.destination - earlier, currency
                )
            )
        assert note.startswith("not set") == stale, note

    # --- the rail ---------------------------------------------------------

    @precondition(lambda self: self.run(transfers_there(self.worker)) != [])
    @rule(data=strategies.data(), push=strategies.sampled_from(RAIL_PUSHES))
    def a_transfer_goes_on(self, data: strategies.DataObject, push: RailPush) -> None:
        theirs = data.draw(
            strategies.sampled_from(self.run(transfers_there(self.worker)))
        )
        outcome = data.draw(strategies.sampled_from(next_outcomes(theirs)))
        assert self.run(end_transfer(self.state, theirs.id, outcome, push))

    @rule()
    def the_rail_settles_its_conversions(self) -> None:
        self.run(settle_conversions(self.state))

    @rule()
    def the_rail_sends_everything_again(self) -> None:
        self.run(send_rail_events_again(self.state))

    @precondition(lambda self: self.run(self._faults_waiting()) == 0)
    @rule(fault=strategies.sampled_from(RAIL_FAULTS))
    def the_rails_next_call_goes_wrong(self, fault: RailFault) -> None:
        self.run(script_rail_fault(self.state, fault))

    @rule()
    def the_next_connection_is_refused(self) -> None:
        self.wired.network.refuse_next = 1

    @precondition(lambda self: self._due(MOVING) != [])
    @rule()
    def the_rail_never_gets_the_first_calls(self) -> None:
        """Walked whole: a rail without keys leaves them to a person."""
        for consumer in self.run(lose_the_first_calls(self.worker, self.state)):
            self.met.add(f"crash around {consumer.value}")

    @precondition(lambda self: self.run(self._stuck()) != [])
    @rule(
        data=strategies.data(),
        step=strategies.sampled_from(("look-again", "give-up", "give-up")),
        then=strategies.sampled_from(("nothing", "made after all")),
    )
    def a_person_sees_to_what_is_stuck(
        self, data: strategies.DataObject, step: OfStuck, then: str
    ) -> None:
        """`made after all`: its first call was still on its way to the rail."""
        stuck = data.draw(strategies.sampled_from(self.run(self._stuck())))
        match stuck:
            case OurTransfer():
                note = self.run(press_transfer(self.state, stuck, step))
            case OurConversion():
                note = self.run(press_conversion(self.state, stuck, step))
        assert "nothing done" not in note, note
        if then == "made after all" and step == "give-up" and stuck.made == 0:
            self._make_late(stuck)

    @precondition(lambda self: self.run(transfers_sent(self.worker)) != [])
    @rule(data=strategies.data(), answered=strategies.booleans())
    def a_person_looks_again_at_one_that_went_out(
        self, data: strategies.DataObject, answered: bool
    ) -> None:
        sent = self.run(transfers_sent(self.worker))
        transfer = data.draw(strategies.sampled_from(sent))
        note = self.run(press_transfer(self.state, transfer, "look-again"))
        assert "nothing done" not in note, note
        if answered:
            self.run(run_only(self.worker, self.state.world, MOVING))

    @precondition(lambda self: self.run(self._stuck()) != [])
    @rule(late=strategies.booleans(), money=strategies.booleans())
    def a_person_gives_up_all_that_is_stuck(self, late: bool, money: bool) -> None:
        """Walked whole: what is missing is bought or sent anew, and what was given up
        may be made after all, as our bank then shows. `money`: put there meanwhile."""
        given_up = self.run(self._stuck())
        for stuck in given_up:
            match stuck:
                case OurTransfer():
                    self.run(press_transfer(self.state, stuck, "give-up"))
                case OurConversion():
                    self.run(press_conversion(self.state, stuck, "give-up"))
        if money:
            self.run(top_up(self.state.setup, self.state.rail, SOME_MONEY))
        if late:
            for stuck in given_up:
                if stuck.made == 0:
                    self._make_late(stuck)
        self.run(catch_up(self.worker, self.wired.http, self.clock[0], self.rng))
        for _ in range(2):  # what the bank shows, and what the rail says of it
            self.run(bank_day(self.worker, self.state))

    @precondition(lambda self: self.run(self._given_up()) != [])
    @rule(data=strategies.data(), looks=strategies.booleans())
    def what_was_given_up_is_made(
        self, data: strategies.DataObject, looks: bool
    ) -> None:
        """`looks`: a person sees it at the rail, and has us look again."""
        given_up = data.draw(strategies.sampled_from(self.run(self._given_up())))
        self._make_late(given_up)
        if not looks:
            return
        match given_up:
            case OurTransfer():
                note = self.run(press_transfer(self.state, given_up, "look-again"))
            case OurConversion():
                note = self.run(press_conversion(self.state, given_up, "look-again"))
        assert "needs nobody" not in note, note
        self.run(run_only(self.worker, self.state.world, MOVING))

    def _make_late(self, given_up: OurTransfer | OurConversion) -> None:
        match given_up:
            case OurTransfer():
                self.run(a_transfer_arrives_late(self.state, given_up))
            case OurConversion():
                self.run(a_conversion_arrives_late(self.state, given_up))

    # --- the bank ---------------------------------------------------------

    @rule()
    def the_bank_books(self) -> None:
        self.run(book_banks(self.state))

    @rule()
    def a_bank_day_passes(self) -> None:
        self.run(bank_day(self.worker, self.state))

    @rule(fault=strategies.sampled_from(RAIL_BANK_FAULTS))
    def the_bank_gets_the_next_movement_wrong(self, fault: RailBankFault) -> None:
        self.run(script_bank_fault(self.state, fault))

    @precondition(lambda self: self.run(links_offered(self.worker, self.state)) != [])
    @rule(data=strategies.data(), twice=strategies.booleans())
    def a_person_links_an_entry(self, data: strategies.DataObject, twice: bool) -> None:
        offered = self.run(links_offered(self.worker, self.state))
        self._link(data.draw(strategies.sampled_from(offered)), twice=twice)

    def _link(self, link: Link, *, twice: bool) -> None:
        assert self.run(press_link(self.state, link)) == "linked", link
        self.met.add("a person linked an entry")
        if twice:
            note = self.run(press_link(self.state, link))
            assert note.startswith("not linked"), note
            self.met.add("a link refused")

    # --- the buyers -------------------------------------------------------

    @rule(data=strategies.data(), claims=strategies.booleans())
    def a_buyer_asks_to_return(self, data: strategies.DataObject, claims: bool) -> None:
        order_id = data.draw(strategies.sampled_from(self.run(self._orders())))
        self.run(ask_for_a_return(self.worker, self.state, order_id, claims=claims))

    @precondition(lambda self: self.run(claims_open(self.worker)) != [])
    @rule(data=strategies.data())
    def a_claim_is_approved(self, data: strategies.DataObject) -> None:
        claim = data.draw(strategies.sampled_from(self.run(claims_open(self.worker))))
        self.run(approve_open_claim(self.worker, self.state, claim))

    @rule(data=strategies.data(), units=strategies.sampled_from((1, 1, 2)))
    def units_are_refunded(self, data: strategies.DataObject, units: int) -> None:
        order_id = data.draw(strategies.sampled_from(self.run(self._orders())))
        self.run(self._refund(order_id, units))

    @precondition(lambda self: self.run(disputable(self.worker)) != [])
    @rule(
        data=strategies.data(),
        ends=strategies.sampled_from(("not yet", "won", "lost", "lost")),
    )
    def a_buyer_disputes(self, data: strategies.DataObject, ends: str) -> None:
        disputed = data.draw(strategies.sampled_from(self.run(disputable(self.worker))))

        async def step() -> None:
            assert await open_dispute(
                self.state.world,
                disputed.id,
                disputed.room,
                REASONS[0],
                "dispute",
                "with_notice",
                "once",
            )
            theirs = (await disputes_there(self.worker))[-1]
            match ends:
                case "won" | "lost":
                    await bank_moves(
                        self.state.world, theirs.id, ends, "with_notice", "once"
                    )
                case _:
                    pass

        self.run(step())

    @precondition(lambda self: self.run(self._losses()) > 0)
    @rule(bearer=strategies.sampled_from((DisputeBearer.MERCHANT, DisputeBearer.OURS)))
    def a_person_decides_who_bears_a_loss(self, bearer: DisputeBearer) -> None:
        """Refused until its fee is settled."""

        async def step() -> None:
            await cut(self.state.world)
            row = to_decide(await our_disputes(self.worker))[0]
            await send_decision(
                self.worker,
                self.state.world,
                row.id,
                row.decisions + 1,
                DisputeVerdict(bearer, DisputeCause.NOT_RECEIVED, ""),
            )

        self.run(step())

    # --- the worker and the clock -----------------------------------------

    @rule(data=strategies.data())
    def run_a_delivery(self, data: strategies.DataObject) -> None:
        due = self.run(find_candidates(self.worker, self.clock[0], 50))
        if due:
            self._run(data.draw(strategies.sampled_from(due)))

    @rule()
    def the_worker_catches_up(self) -> None:
        self.run(catch_up(self.worker, self.wired.http, self.clock[0], self.rng))

    @precondition(lambda self: self._due(PAYOUT_CALLS) != [])
    @rule(data=strategies.data(), with_call=strategies.booleans())
    def crash_around_a_payout_call(
        self, data: strategies.DataObject, with_call: bool
    ) -> None:
        candidate = data.draw(strategies.sampled_from(self._due(PAYOUT_CALLS)))
        self._crash_around(candidate, with_call)

    def _crash_around(self, candidate: Candidate, with_call: bool) -> None:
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

    @precondition(lambda self: self._due((*DECODING, *PAYOUT_LOCAL_STEPS)) != [])
    @rule(data=strategies.data())
    def crash_inside_a_payout_step(self, data: strategies.DataObject) -> None:
        self.run(run_only(self.worker, self.state.world, DECODING))
        due = self._due(PAYOUT_LOCAL_STEPS)
        if not due:
            return
        consumer = data.draw(_any_of(candidate.consumer for candidate in due))
        candidate = data.draw(
            strategies.sampled_from(
                [candidate for candidate in due if candidate.consumer == consumer]
            )
        )
        self.met.add(f"crash in {candidate.consumer.value}")
        self.run(crash_in_a_local_step(candidate, self.clock[0], self.rng))

    @precondition(
        lambda self: self.run(handled_of(self.worker, PAYOUT_LOCAL_STEPS)) != []
    )
    @rule(data=strategies.data())
    def a_payout_step_meets_its_fact_again(self, data: strategies.DataObject) -> None:
        handled = self.run(handled_of(self.worker, PAYOUT_LOCAL_STEPS))
        consumer = data.draw(_any_of(stored.consumer for stored in handled))
        chosen = data.draw(
            strategies.sampled_from(
                [stored for stored in handled if stored.consumer == consumer]
            )
        )
        self.met.add(f"met again: {chosen.consumer}")
        self.run(meet_again(chosen, self.clock[0], self.rng))

    @rule(
        by=strategies.sampled_from(
            (timedelta(minutes=2), RAIL_POLLS, BANK_LOOKS, timedelta(days=1))
        )
    )
    def clock_moves(self, by: timedelta) -> None:
        self.clock[0] += by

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
        await check_refunds(self.worker, self.state.world.late)
        await check_disputes(
            self.worker, self.wired.network.arrived, self.state.world.keyed
        )
        await check_payouts(self.worker, self.state.late)
        await check_bank_matches(self.worker, {})

    async def _drain_and_check(self) -> None:
        await drain_payouts(self.worker, self.state)
        await self._check_now()
        await check_drained(self.worker)
        await check_refunds_drained(self.worker, self.state.world.late)
        await check_settlement_drained(self.worker)
        await check_disputes_drained(self.worker)
        await check_bank_drained(self.worker, {})
        await check_payouts_drained(self.worker)
        await check_one_run_is_scheduled(self.worker)
        await check_moments(self.worker, RUN_START, self.clock[0])
        await trace_state(self.worker)

    # --- helpers ---------------------------------------------------------

    def _run(self, candidate: Candidate) -> None:
        self.run(
            deliver(self.worker, self.wired.http, candidate, self.clock[0], self.rng)
        )

    def _due(self, among: tuple[ConsumerName, ...]) -> list[Candidate]:
        return self.run(due_of(self.worker, self.clock[0], among))

    async def _refund(self, order_id: OrderId, units: int) -> None:
        async with transaction(self.worker):
            order = await lock_order(self.worker, order_id)
            await request_refund(
                self.worker,
                order,
                RefundReason.WITHDRAWAL,
                [RefundUnits(0, units)],
                ACTOR,
                self.clock[0],
                self.rng,
            )

    async def _stuck(self) -> list[OurTransfer | OurConversion]:
        return [
            *await our_transfers(self.worker, "needs_person"),
            *await our_conversions(self.worker, "needs_person"),
        ]

    async def _given_up(self) -> list[OurTransfer | OurConversion]:
        """What the rail never made."""
        found: list[OurTransfer | OurConversion] = []
        for transfer in await our_transfers(self.worker, "given_up"):
            if transfer.made == 0:
                found.append(transfer)
        for conversion in await our_conversions(self.worker, "given_up"):
            if conversion.made == 0:
                found.append(conversion)
        return found

    async def _orders(self) -> list[OrderId]:
        found = await all_values(
            self.worker, "SELECT id FROM order_ ORDER BY id", {}, uuid.UUID
        )
        return [OrderId(row) for row in found]

    async def _losses(self) -> int:
        return len(to_decide(await our_disputes(self.worker)))

    async def _faults_waiting(self) -> int:
        return await one_value(
            self.worker, "SELECT count(*) FROM fake_vendor.rail_fake_scripted", {}, int
        )


def test_each_payout_is_paid_once_and_reaches_our_bank_through_crashes_and_faults(
    migrated_test_database: str,
    hypothesis_profile: Profile,
) -> None:
    TALLY.clear()
    replay.run_rounds(
        "payout-flow",
        PayoutFlow,
        MILESTONES,
        TALLY,
        settings(deadline=None),
        examples=examples(hypothesis_profile, 30),
        reach_dir=reach.REACH_DIR,
    )
