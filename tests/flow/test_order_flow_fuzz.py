"""What follows a payment the buyer approved, as a Hypothesis state machine
against mor_test, the fake PSP and the worker (docs/design-architecture.md §10):
the PSP's news decoded, the capture, the order with its ledger entry, the
invoice. Settlement, refunds and payouts join here as they are built.

The run starts deep: one to three sessions of one shop, each paid by card
and approved at the PSP, with everything after the approval still to run.
Its actions are the delivery machinery's own faults: run one delivery;
the worker catches up; crash inside a local step before its commit, or
around an effect's call (a capture, while one is due); a handled fact met
again by its consumer, past the inbox and committed, as a broker's
redelivery would; the PSP sends every event again; the clock moves, now
and then past the sessions' life.

After every action, the rules in payment_checks.py. After draining: the
same, and every session completed with one order and one invoice, numbered
1…n, or (only with no duplicate guard, after a crash around a call) its
attempt waiting on a person.
"""

import asyncio
import random
from collections import Counter
from collections.abc import Coroutine
from dataclasses import dataclass
from datetime import timedelta

from fuzz_check import replay, replay_postgresql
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

from mor.checkout.records import SESSION_LIFETIME
from mor.db.connect import Connection, connect
from mor.ids import CheckoutSessionId
from mor.messaging.delivery import (
    Candidate,
)
from mor.messaging.guard import DuplicateGuard
from mor.messaging.routing import ConsumerName, Effect, Local, consumer_kind
from mor.messaging.worker import find_candidates, run_one
from mor.payments.flow import Paying, pay
from mor.psp.port import CaptureMode, StatusMode
from tests.budget import Profile, examples
from tests.flow import reach
from tests.flow.payment_checks import (
    catch_up,
    check_drained,
    check_every_action,
    crash_in_a_local_step,
    handled_locally,
    meet_again,
)
from tests.flow.run_rng import run_rngs
from tests.helpers import ENV, TEST_URL, crash_around_a_call, empty_tables, wire
from tests.payments.support import (
    ACTOR,
    SGD_PRICE,
    Wiring,
    make_shop,
    quoted_session,
)
from tests.run_clock import RUN_START, check_moments


@dataclass(frozen=True, kw_only=True)
class _SessionEnd:
    state: str
    orders: int
    invoices: int
    attempts: str | None


@dataclass(frozen=True)
class _Invoice:
    number: int


T0 = RUN_START

# What a run should reach before its final drain: the facts in its outbox,
# and what its actions met on the way.
MILESTONES = (
    "payment_captured",
    "order_paid",
    "invoice_issued",
    "several orders",
    "crash in order_create",
    "crash in invoice_issue",
    "crash around a capture",
    "met again: order_create",
    "met again: invoice_issue",
    "events sent again after an order",
    "sessions' life passed",
)
TALLY: Counter[str] = Counter()


class OrderFlow(RuleBasedStateMachine):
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
        self.sessions: list[CheckoutSessionId] = []
        self.guard = DuplicateGuard.VENDOR_CONSTRAINT
        self.met: set[str] = set()

    def run[T](self, step: Coroutine[object, object, T]) -> T:
        return self.loop.run_until_complete(step)

    def teardown(self) -> None:
        try:
            if self.sessions:
                reach.record(TALLY, self.run(self._reached()))
                self.run(self._drain_and_check())
        finally:
            self.run(self.http.aclose())
            self.run(self.control.aclose())
            self.run(self.worker.close())
            self.loop.close()

    # --- the deep start --------------------------------------------------

    @initialize(
        rng=run_rngs(),
        status_mode=strategies.sampled_from(list(StatusMode)),
        capture_mode=strategies.sampled_from(list(CaptureMode)),
        guard=strategies.sampled_from(
            (DuplicateGuard.VENDOR_CONSTRAINT, DuplicateGuard.NONE)
        ),
        count=strategies.integers(1, 3),
    )
    def approved_payments(
        self,
        rng: random.Random,
        status_mode: StatusMode,
        capture_mode: CaptureMode,
        guard: DuplicateGuard,
        count: int,
    ) -> None:
        """`count` sessions, each paid by card and approved at the PSP. The
        worker has made each payment; nothing after the approval has run."""
        self.rng = rng
        self.guard = guard

        async def step() -> None:
            shop = await make_shop(
                TEST_URL,
                self.control,
                Wiring(status_mode=status_mode, capture_mode=capture_mode, guard=guard),
                self.rng,
            )
            for _ in range(count):
                quoted = await quoted_session(
                    TEST_URL, shop.merchant_id, SGD_PRICE, self.rng, self.now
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
                await catch_up(self.worker, self.http, self.now, self.rng)
                # The payment waits on the buyer.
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
                self.sessions.append(quoted.session_id)

        self.run(step())

    # --- actions ---------------------------------------------------------

    @rule(data=strategies.data())
    def run_a_delivery(self, data: strategies.DataObject) -> None:
        candidate = self._draw(data, None)
        if candidate is None:
            return
        result = self.run(
            run_one(self.worker, self.http, ENV, candidate, self.now, self.rng)
        )
        assert not isinstance(result, Failed), result

    @rule()
    def the_worker_catches_up(self) -> None:
        self.run(catch_up(self.worker, self.http, self.now, self.rng))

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
        if candidate.consumer == ConsumerName.PSP_PAYMENT_CAPTURE:
            self.met.add("crash around a capture")
        self.run(
            crash_around_a_call(
                candidate, with_call, self.http, self.network, self.now, self.rng
            )
        )

    @precondition(lambda self: self.run(self._captures_due()) != [])
    @rule(data=strategies.data(), with_call=strategies.booleans())
    def crash_around_a_capture(
        self, data: strategies.DataObject, with_call: bool
    ) -> None:
        """Only drawn while a capture is due: its moment is short, and the
        lost capture is the case the duplicate guard exists for."""
        candidate = data.draw(strategies.sampled_from(self.run(self._captures_due())))
        self.met.add("crash around a capture")
        self.run(
            crash_around_a_call(
                candidate, with_call, self.http, self.network, self.now, self.rng
            )
        )

    @rule(data=strategies.data())
    def a_consumer_meets_its_fact_again(self, data: strategies.DataObject) -> None:
        """See payment_checks.meet_again."""
        handled = self.run(handled_locally(self.worker))
        if not handled:
            return
        chosen = data.draw(strategies.sampled_from(handled))
        self.met.add(f"met again: {chosen.consumer}")
        self.run(meet_again(chosen, self.now, self.rng))

    @rule()
    def the_psp_sends_everything_again(self) -> None:
        if self.run(self._orders()) > 0:
            self.met.add("events sent again after an order")
        response = self.run(
            self.control.post(
                "http://mor/_fake/psp/acct/events/redeliver", json={"all": True}
            )
        )
        assert response.status_code == 200

    @rule(seconds=strategies.integers(min_value=0, max_value=600))
    def clock_moves(self, seconds: int) -> None:
        self.now += timedelta(seconds=seconds)

    @precondition(lambda self: self.now < T0 + SESSION_LIFETIME)
    @rule()
    def clock_passes_the_sessions_life(self) -> None:
        self.met.add("sessions' life passed")
        self.now = T0 + SESSION_LIFETIME

    # --- checks ----------------------------------------------------------

    @invariant()
    def every_stored_moment_lies_within_the_run(self) -> None:
        self.run(check_moments(self.worker, T0, self.now))

    @invariant()
    def the_trace_holds_the_state(self) -> None:
        self.run(replay_postgresql.trace_state_async(self.worker))

    @invariant()
    def the_payment_rules_hold(self) -> None:
        self.run(check_every_action(self.worker))

    # --- helpers ---------------------------------------------------------

    def _draw(
        self, data: strategies.DataObject, kind: type[Local] | type[Effect] | None
    ) -> Candidate | None:
        found = self.run(find_candidates(self.worker, self.now, 50))
        if kind is not None:
            found = [c for c in found if isinstance(consumer_kind(c.consumer), kind)]
        if not found:
            return None
        return data.draw(strategies.sampled_from(found))

    async def _captures_due(self) -> list[Candidate]:
        found: list[Candidate] = []
        for candidate in await find_candidates(self.worker, self.now, 50):
            if candidate.consumer == ConsumerName.PSP_PAYMENT_CAPTURE:
                found.append(candidate)
        return found

    async def _orders(self) -> int:
        return await one_value(self.worker, "SELECT count(*) FROM order_", {}, int)

    async def _reached(self) -> set[str]:
        reached = await reach.facts_sent(self.worker) & set(MILESTONES)
        if await self._orders() >= 2:
            reached.add("several orders")
        return reached | (self.met & set(MILESTONES))

    async def _drain_and_check(self) -> None:
        await self.control.post(
            "http://mor/_fake/psp/acct/events/redeliver", json={"all": False}
        )
        for _ in range(20):
            self.now += timedelta(minutes=5)
            await catch_up(self.worker, self.http, self.now, self.rng)
        await check_every_action(self.worker)
        await check_drained(self.worker)
        ends = await fetch_all(
            self.worker,
            """
            SELECT s.state::text AS state,
              (SELECT count(*) FROM order_ o WHERE o.session_id = s.id) AS orders,
              (SELECT count(*) FROM order_ o JOIN invoice i ON i.order_id = o.id
                WHERE o.session_id = s.id) AS invoices,
              (SELECT string_agg(a.state::text, ',' ORDER BY a.number)
                FROM payment_attempt a WHERE a.session_id = s.id) AS attempts
            FROM checkout_session s
            ORDER BY s.id
            """,
            {},
            _SessionEnd,
        )
        assert len(ends) == len(self.sessions)
        invoiced = 0
        for end in ends:
            # Every approved payment ends in its order and invoice, or, on
            # an account with no duplicate guard whose call may or may not
            # have gone out, with a person (design-architecture §5).
            if end.state == "completed":
                assert end.orders == 1 and end.invoices == 1, ends
                assert end.attempts == "captured", ends
                invoiced += 1
            else:
                assert end.state == "paying" and end.orders == 0, ends
                assert end.attempts == "needs_person", ends
                assert self.guard == DuplicateGuard.NONE, ends
        invoices = await fetch_all(
            self.worker, "SELECT number FROM invoice ORDER BY number", {}, _Invoice
        )
        numbers = [issued.number for issued in invoices]
        assert numbers == list(range(1, invoiced + 1)), numbers
        await check_moments(self.worker, T0, self.now)
        await replay_postgresql.trace_state_async(self.worker)


def test_what_follows_an_approval_survives_crashes_and_redeliveries(
    migrated_test_database: str,
    hypothesis_profile: Profile,
) -> None:
    TALLY.clear()
    replay.run_machine(
        OrderFlow,
        settings(max_examples=examples(hypothesis_profile, 30), deadline=None),
    )
    reach.finish("order-flow", MILESTONES, TALLY)
