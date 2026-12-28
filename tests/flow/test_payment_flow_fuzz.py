"""The payment flow up to the capture as a Hypothesis state machine
against mor_test, the fake PSP and the worker (docs/design-payments.md §8,
docs/design-architecture.md §10). Each run draws the account's wiring: how news
arrives (fat or thin webhooks, polling), how it captures (sale, or
authorise then capture) and its duplicate guard. What follows the capture
is fuzzed in depth by the order machine (test_order_flow_fuzz.py); this
one drains through it and checks it.

Setup draws the wiring and up to two PSP faults planned for the whole run.
Actions: the buyer pays (also twice at once), pays and answers at once
(approve, decline, let it expire, choose another way, leave), pays another
way, answers at the PSP; the PSP pushes again every event, newest first;
run a delivery; the worker catches up; crash after an effect's `prepare`,
or after its call, or inside a local step before its commit; script a PSP
fault; refuse the next connection; move the clock, now and then past a
QR's life, and once a payment was tried past a quote's hold or a
session's life.

After every action, the rules in payment_checks.py: a session's state
matches its attempts; each order has its one capture entry and
`psp_clearing` holds exactly the captured amounts; the PSP charged no
reference twice and nothing we did not see; at most one PSP payment per
attempt; invoice numbers without a gap, each for what its payment
captured; no advisory lock left held. After draining with faults off: no
attempt stuck, every charge booked or with a person, every order invoiced.
Each run's reach is recorded (reach.py).
"""

import asyncio
import random
from collections import Counter
from collections.abc import Coroutine
from dataclasses import dataclass
from datetime import timedelta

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
from postgresql_kit.rows import fetch_all, maybe_value, one_value
from postgresql_test_kit.digest import table_digests_async

from mor.checkout.flow import QUOTE_VALID_FOR, refresh_quote
from mor.checkout.records import SESSION_LIFETIME
from mor.db.connect import Connection, connect
from mor.dev_vendors.psp import QR_LIFETIME
from mor.ids import CheckoutSessionId, PspPaymentId
from mor.messaging.delivery import (
    Candidate,
)
from mor.messaging.guard import DuplicateGuard
from mor.messaging.routing import Effect, Local, consumer_kind
from mor.messaging.worker import find_candidates, run_one
from mor.payments.flow import Paying, pay, pay_another_way
from mor.psp.port import CaptureMode, StatusMode
from tests.budget import Profile, examples
from tests.flow import reach
from tests.flow.payment_checks import (
    PlannedFault,
    catch_up,
    check_drained,
    check_every_action,
    crash_in_a_local_step,
    psp_faults_off,
)
from tests.flow.run_rng import run_rngs
from tests.flow.taking_checks import check_none_left_open, takings_reached
from tests.helpers import ENV, KEYS, TEST_URL, crash_around_a_call, empty_tables, wire
from tests.payments.support import (
    ACTOR,
    SGD_PRICE,
    Wiring,
    make_shop,
    quoted_session,
)
from tests.races import new_race, run_race, waited_at_a_lock
from tests.run_clock import RUN_START, check_moments


@dataclass(frozen=True)
class _WaitingPayment:
    id: PspPaymentId


T0 = RUN_START
FAULTS = ("fail_500", "fail_500_after_work", "timeout_after_work", "decline")
OPERATIONS = ("create", "capture", "cancel", "get")

# The fact types a run should reach, read from its outbox before the final
# drain, and what its actions met. Several orders at once are the order
# machine's.
DOUBLE_PAY_WAITED = "one press of a double pay waited while the other paid"
MILESTONES = (
    "payment_attempt_created",
    "payment_action_required",
    "payment_captured",
    "payment_declined",
    "payment_expired",
    "payment_cancelled",
    "payment_needs_person",
    "order_paid",
    "invoice_issued",
    "checkout_session_expired",
    DOUBLE_PAY_WAITED,
    "a payment left open ended",
)
TALLY: Counter[str] = Counter()


class PaymentFlow(RuleBasedStateMachine):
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
        self.options: dict[CheckoutSessionId, str] = {}
        # The clock's jumps past a quote's hold or a session's life wait
        # for a first attempt: early, they leave nothing to pay for the
        # rest of the run (docs/design-architecture.md §10).
        self.attempted = False
        self.double_pay_waited = False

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

    # --- actions ---------------------------------------------------------

    @initialize(
        rng=run_rngs(),
        status_mode=strategies.sampled_from(list(StatusMode)),
        capture_mode=strategies.sampled_from(list(CaptureMode)),
        guard=strategies.sampled_from(
            (DuplicateGuard.VENDOR_CONSTRAINT, DuplicateGuard.NONE)
        ),
        planned=strategies.lists(
            strategies.builds(
                PlannedFault,
                strategies.sampled_from(OPERATIONS),
                strategies.sampled_from(FAULTS),
            ),
            max_size=2,
        ),
    )
    def a_shop_with_two_quoted_sessions(
        self,
        rng: random.Random,
        status_mode: StatusMode,
        capture_mode: CaptureMode,
        guard: DuplicateGuard,
        planned: list[PlannedFault],
    ) -> None:
        """`planned`: faults decided for the whole run, each waiting at the
        PSP for its operation's first call (as FoundationDB's BUGGIFY sites
        are on or off per run, docs/design-architecture.md §10). A fault on the
        one call that matters (a capture on an unkeyed account) is then
        common, where scripting it by a later action is rare."""
        self.rng = rng

        async def step() -> None:
            shop = await make_shop(
                TEST_URL,
                self.control,
                Wiring(status_mode=status_mode, capture_mode=capture_mode, guard=guard),
                self.rng,
            )
            for _ in range(2):
                quoted = await quoted_session(
                    TEST_URL, shop.merchant_id, SGD_PRICE, self.rng, self.now
                )
                self.sessions.append(quoted.session_id)
                self.options[quoted.session_id] = quoted.option
            for waiting in planned:
                await self._script_fault(waiting)

        self.run(step())

    @rule(
        session=strategies.integers(0, 1),
        method=strategies.sampled_from(("card", "qr")),
        twice=strategies.booleans(),
        data=strategies.data(),
    )
    def the_buyer_pays(
        self, session: int, method: str, twice: bool, data: strategies.DataObject
    ) -> None:
        """Twice: at once, each turn drawn."""
        session_id = self.sessions[session]
        started: list[Paying] = []

        async def one(conn: Connection) -> None:
            async with conn, transaction(conn):
                paid = await pay(
                    conn,
                    session_id,
                    self.options[session_id],
                    method,
                    "http://mor/c/back",
                    ACTOR,
                    self.now,
                    self.rng,
                )
            if isinstance(paid, Paying):
                self.attempted = True
                started.append(paid)

        async def step() -> None:
            if not twice:
                await one(await connect(TEST_URL))
                return

            def pick(count: int, _locks: bool) -> int:
                return data.draw(strategies.integers(0, count - 1))

            race = new_race(pick)
            steps: list[Coroutine[object, object, None]] = []
            for _ in range(2):
                conn = await connect(TEST_URL, open_connection=race.open_connection)
                steps.append(one(conn))
            await run_race(TEST_URL, race, steps)
            if started and waited_at_a_lock(race):
                self.double_pay_waited = True

        self.run(step())

    @rule(
        session=strategies.integers(0, 1),
        method=strategies.sampled_from(("card", "qr")),
        answer=strategies.sampled_from(
            ("paid", "paid", "declined", "expired", "leave", "another_way")
        ),
    )
    def the_buyer_pays_and_answers(
        self, session: int, method: str, answer: str
    ) -> None:
        """The way most buyers go, as one action, so runs reach the PSP's
        answers: pay, the worker makes the payment, the buyer answers it,
        chooses another way to pay, or leaves. What follows (the capture or
        the end, the order) is left to the other actions, crashes among
        them."""
        session_id = self.sessions[session]

        async def step() -> None:
            async with await connect(TEST_URL) as conn, transaction(conn):
                paid = await pay(
                    conn,
                    session_id,
                    self.options[session_id],
                    method,
                    "http://mor/c/back",
                    ACTOR,
                    self.now,
                    self.rng,
                )
            if not isinstance(paid, Paying):
                return
            self.attempted = True
            if answer == "leave":
                return
            await catch_up(self.worker, self.http, self.now, self.rng)
            if answer == "another_way":
                async with await connect(TEST_URL) as conn, transaction(conn):
                    await pay_another_way(conn, session_id, ACTOR, self.now, self.rng)
                return
            payment_id = await maybe_value(
                self.worker,
                "SELECT id FROM fake_vendor.psp_fake_payment"
                " WHERE reference = %(reference)s AND status = 'requires_action'"
                " ORDER BY id",
                {"reference": str(paid.attempt_id)},
                str,
            )
            if payment_id is None:  # a fault ended it, or it is still being made
                return
            response = await self.control.post(
                f"http://mor/_fake/psp/acct/payments/{payment_id}/release",
                json={"outcome": answer, "push": "once"},
            )
            assert response.status_code == 200, response.text

        self.run(step())

    @rule(session=strategies.integers(0, 1))
    def the_buyer_pays_another_way(self, session: int) -> None:
        async def step() -> None:
            async with await connect(TEST_URL) as conn, transaction(conn):
                await pay_another_way(
                    conn, self.sessions[session], ACTOR, self.now, self.rng
                )

        self.run(step())

    @rule(session=strategies.integers(0, 1))
    def the_buyer_asks_for_the_current_price(self, session: int) -> None:
        async def step() -> None:
            async with await connect(TEST_URL) as conn, transaction(conn):
                await refresh_quote(
                    conn, self.sessions[session], ENV, self.now, self.rng
                )

        self.run(step())

    @rule(
        data=strategies.data(),
        outcome=strategies.sampled_from(("paid", "paid", "declined", "expired")),
        push=strategies.sampled_from(("once", "twice", "bad_signature")),
    )
    def the_buyer_answers_at_the_psp(
        self, data: strategies.DataObject, outcome: str, push: str
    ) -> None:
        # By the fake's id, which numbers its payments as they are made: a
        # replay of the same example must draw the same payment, or
        # Hypothesis reports FlakyStrategyDefinition.
        payments = self.run(
            fetch_all(
                self.worker,
                "SELECT id FROM fake_vendor.psp_fake_payment"
                " WHERE status = 'requires_action' ORDER BY id",
                {},
                _WaitingPayment,
            )
        )
        waiting = [found.id for found in payments]
        if not waiting:
            return
        payment_id = data.draw(strategies.sampled_from(waiting))
        response = self.run(
            self.control.post(
                f"http://mor/_fake/psp/acct/payments/{payment_id}/release",
                json={"outcome": outcome, "push": push},
            )
        )
        assert response.status_code == 200, response.text

    @rule()
    def the_psp_sends_everything_again(self) -> None:
        response = self.run(
            self.control.post(
                "http://mor/_fake/psp/acct/events/redeliver", json={"all": True}
            )
        )
        assert response.status_code == 200

    @rule(data=strategies.data())
    def run_a_delivery(self, data: strategies.DataObject) -> None:
        candidate = self._draw_candidate(data)
        if candidate is None:
            return
        result = self.run(
            run_one(self.worker, self.http, ENV, KEYS, candidate, self.now, self.rng)
        )
        assert not isinstance(result, Failed), result

    @rule()
    def the_worker_catches_up(self) -> None:
        self.run(catch_up(self.worker, self.http, self.now, self.rng))

    @rule(data=strategies.data(), with_call=strategies.booleans())
    def crash_between_commits(
        self, data: strategies.DataObject, with_call: bool
    ) -> None:
        candidate = self._draw_candidate(data)
        if candidate is None or not isinstance(
            consumer_kind(candidate.consumer), Effect
        ):
            return
        self.run(
            crash_around_a_call(
                candidate, with_call, self.http, self.network, self.now, self.rng
            )
        )

    @rule(data=strategies.data())
    def crash_inside_a_local_step(self, data: strategies.DataObject) -> None:
        """Drawn among local steps only: a local step is one transaction,
        and the window before it runs is short."""
        candidates = self.run(find_candidates(self.worker, self.now, 50))
        local: list[Candidate] = []
        for found in candidates:
            if isinstance(consumer_kind(found.consumer), Local):
                local.append(found)
        if not local:
            return
        self.run(
            crash_in_a_local_step(
                data.draw(strategies.sampled_from(local)), self.now, self.rng
            )
        )

    @precondition(lambda self: self.run(self._faults_waiting()) < 2)
    @rule(
        planned=strategies.builds(
            PlannedFault,
            strategies.sampled_from(OPERATIONS),
            strategies.sampled_from(FAULTS),
        )
    )
    def script_a_fault(self, planned: PlannedFault) -> None:
        self.run(self._script_fault(planned))

    @precondition(lambda self: self.network.refuse_next < 2)
    @rule()
    def refuse_the_next_connection(self) -> None:
        self.network.refuse_next += 1

    @rule(seconds=strategies.integers(min_value=0, max_value=600))
    def clock_moves(self, seconds: int) -> None:
        self.now += timedelta(seconds=seconds)

    @precondition(lambda self: self.attempted)
    @rule()
    def clock_passes_a_quotes_hold(self) -> None:
        self.now += QUOTE_VALID_FOR

    @rule()
    def clock_passes_a_qr_codes_life(self) -> None:
        self.now += QR_LIFETIME

    @precondition(lambda self: self.attempted and self.now < T0 + SESSION_LIFETIME)
    @rule()
    def clock_passes_the_sessions_life(self) -> None:
        self.now = T0 + SESSION_LIFETIME

    # --- checks after every action ---------------------------------------

    @invariant()
    def every_stored_moment_lies_within_the_run(self) -> None:
        self.run(check_moments(self.worker, T0, self.now))

    @invariant()
    def the_trace_holds_the_state(self) -> None:
        if replay.tracing():
            replay.write_table_digests(self.run(table_digests_async(self.worker)))

    @invariant()
    def the_payment_rules_hold(self) -> None:
        self.run(check_every_action(self.worker))

    # --- helpers ---------------------------------------------------------

    async def _script_fault(self, planned: PlannedFault) -> None:
        response = await self.control.post(
            "http://mor/_fake/psp/faults",
            json={
                "account": "acct",
                "operation": planned.operation,
                "fault": planned.fault,
            },
        )
        assert response.status_code == 204

    async def _faults_waiting(self) -> int:
        return await one_value(
            self.worker,
            "SELECT count(*) FROM fake_vendor.psp_fake_fault_next",
            {},
            int,
        )

    def _draw_candidate(self, data: strategies.DataObject) -> Candidate | None:
        candidates = self.run(find_candidates(self.worker, self.now, 50))
        if not candidates:
            return None
        return data.draw(strategies.sampled_from(candidates))

    async def _reached(self) -> set[str]:
        reached = await reach.facts_sent(self.worker) & set(MILESTONES)
        reached |= await takings_reached(self.worker) & set(MILESTONES)
        if self.double_pay_waited:
            reached.add(DOUBLE_PAY_WAITED)
        return reached

    async def _drain_and_check(self) -> None:
        async with transaction(self.worker):
            await psp_faults_off(self.worker)
        self.network.refuse_next = 0
        # Webhooks the PSP could not deliver are sent again, as it would.
        await self.control.post(
            "http://mor/_fake/psp/acct/events/redeliver", json={"all": False}
        )
        for _ in range(20):
            self.now += timedelta(minutes=5)
            await catch_up(self.worker, self.http, self.now, self.rng)
        await check_drained(self.worker)
        await check_none_left_open(self.worker, self.now)
        await check_moments(self.worker, T0, self.now)
        if replay.tracing():
            replay.write_table_digests(await table_digests_async(self.worker))


def test_payments_survive_faults_crashes_double_submits_and_deadlines(
    migrated_test_database: str,
    hypothesis_profile: Profile,
) -> None:
    TALLY.clear()
    machine_settings = settings(deadline=None)

    def one_round(each: rounds.Round) -> None:
        replay.run_machine(PaymentFlow, machine_settings, each=each)

    rounds.run(
        "payment-flow",
        MILESTONES,
        TALLY,
        one_round,
        examples=examples(hypothesis_profile, 30),
        reach_dir=reach.REACH_DIR,
    )
