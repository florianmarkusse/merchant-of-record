"""The duty lookup flow as a Hypothesis state machine against mor_test and
the fake duty vendor in-process (docs/design-quote.md §3, 4b-2).

Actions: ask about a combination (also one already asked); run a
delivery; the worker catches up; crash after `prepare` committed, with or
without the call made; script a vendor fault; refuse the next connection;
redeliver a handled message; move the clock.

After every action: one `duty_rate_needed` per lookup; a lookup holds
answers exactly when it is answered, one per charge; the vendor was never
called more often than we counted; every counted call beyond the first
per lookup has a cause (a fault that loses the answer, a refused
connection, or a crash); and a lookup ends without an answer only after
a fault that ends it. After draining with faults off: no lookup is still
waiting.
"""

import asyncio
import random
import uuid
from collections.abc import Coroutine
from dataclasses import dataclass
from datetime import timedelta

from fuzz_check import replay
from hypothesis import settings, strategies
from hypothesis.stateful import (
    RuleBasedStateMachine,
    initialize,
    invariant,
    precondition,
    rule,
)
from messaging_kit.outcome import Failed, Skipped
from postgresql_kit.connection import transaction
from postgresql_kit.rows import fetch_all, one_value
from postgresql_test_kit.digest import table_digests_async
from psycopg.rows import class_row

from mor.audit import Actor, ActorKind
from mor.db.connect import Connection, connect
from mor.duties.lookups import (
    NoVendorAccount,
    create_vendor_account,
    request_duty_rate,
)
from mor.duties.port import DutyProvider, RateQuestion
from mor.ids import ActorId, CountryCode, DutyLookupId, DutyVendorName, HsCode
from mor.markets.source import parse
from mor.markets.store import load_market
from mor.messaging.delivery import Candidate
from mor.messaging.facts import AggregateType
from mor.messaging.routing import ConsumerName, Effect, consumer_kind
from mor.messaging.worker import find_candidates, run_one
from mor.provider_accounts import ProviderAccountKind
from tests.budget import Profile, examples
from tests.flow.run_rng import run_rngs
from tests.helpers import (
    ENV,
    KEYS,
    TEST_URL,
    VENDOR_TIMEOUT,
    crash_around_a_call,
    empty_tables,
    wire,
)
from tests.markets.fixtures import SG_GST, TH_BORDER, market_texts
from tests.run_clock import RUN_START, check_moments


@dataclass(frozen=True)
class _FaultCount:
    fault: str
    count: int


@dataclass(frozen=True)
class _HandledRow:
    message_id: uuid.UUID
    aggregate_id: uuid.UUID


@dataclass(frozen=True)
class _LookupNeeds:
    id: DutyLookupId
    needed: int


@dataclass(frozen=True)
class _LookupAnswers:
    state: str
    answers: int


@dataclass(frozen=True)
class _LookupCalls:
    calls: int
    made: int


T0 = RUN_START
ACTOR = Actor(ActorKind.SYSTEM, ActorId("fuzz"))
QUESTIONS = (
    RateQuestion(CountryCode("TH"), CountryCode("VN"), HsCode("610910")),
    RateQuestion(CountryCode("TH"), CountryCode("CN"), HsCode("610910")),
    RateQuestion(CountryCode("SG"), CountryCode("VN"), HsCode("620342")),
)
# Faults after which the answer is lost, so the lookup is asked again.
LOSING = ("fail_500", "timeout_after_work")
ENDING = ("unknown_code", "undecodable")
ANSWERING = ("specific_duty", "preference_note")
TH_HS = "TH,6109,duty,,,,30,,secondary,WTO,https://example.test,,,\n"


class DutyLookupFlow(RuleBasedStateMachine):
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
        self.lookups: dict[RateQuestion, DutyLookupId] = {}
        # What was scripted; what was used is that minus what still waits
        # (fault_kinds_waiting, network.refuse_next), so the bounds below
        # stay tight however many are scripted.
        self.scripted: dict[str, int] = {}
        self.refusals_scripted = 0
        # Crashes after `prepare` counted a call.
        self.counted_crashes = 0

    def run[T](self, step: Coroutine[object, object, T]) -> T:
        return self.loop.run_until_complete(step)

    def teardown(self) -> None:
        try:
            if self.lookups:
                self.run(self._drain_and_check())
        finally:
            self.run(self.http.aclose())
            self.run(self.control.aclose())
            self.run(self.worker.close())
            self.loop.close()

    # --- actions ---------------------------------------------------------

    @initialize(rng=run_rngs(), question=strategies.sampled_from(QUESTIONS))
    def a_first_combination_is_asked(
        self, rng: random.Random, question: RateQuestion
    ) -> None:
        """So a delivery is there to crash or fault from the first step: a
        crash right after the first ask was missed at the dev budget
        without it (18-Nov-2026)."""
        self.rng = rng
        self.run(self._set_up())
        self.ask_about_a_combination(question)

    @rule(question=strategies.sampled_from(QUESTIONS))
    def ask_about_a_combination(self, question: RateQuestion) -> None:
        async def step() -> DutyLookupId:
            async with await connect(TEST_URL) as conn, transaction(conn):
                asked = await request_duty_rate(
                    conn, DutyVendorName("acme"), question, ACTOR, self.now, self.rng
                )
            assert not isinstance(asked, NoVendorAccount)
            return asked

        lookup_id = self.run(step())
        known = self.lookups.get(question)
        assert known is None or known == lookup_id
        self.lookups[question] = lookup_id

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
        self.run(self._catch_up())

    @rule(data=strategies.data(), with_call=strategies.booleans())
    def crash_between_commits(
        self, data: strategies.DataObject, with_call: bool
    ) -> None:
        """`prepare` commits (the call counted), maybe the call is made,
        and the worker dies before `complete`."""
        candidate = self._draw_candidate(data)
        if candidate is None:
            return
        if not isinstance(consumer_kind(candidate.consumer), Effect):
            return  # a local step has no call to crash around

        crashed = crash_around_a_call(
            candidate, with_call, self.http, self.network, self.now, self.rng
        )
        if self.run(crashed):
            self.counted_crashes += 1

    @precondition(lambda self: self.run(self._faults_waiting()) < 2)
    @rule(fault=strategies.sampled_from(LOSING + ENDING + ANSWERING))
    def script_a_fault(self, fault: str) -> None:
        self.scripted[fault] = self.scripted.get(fault, 0) + 1
        response = self.run(
            self.control.post("http://mor/_fake/duty/faults", json={"fault": fault})
        )
        assert response.status_code == 204

    @precondition(lambda self: self.network.refuse_next < 2)
    @rule()
    def refuse_the_next_connection(self) -> None:
        self.network.refuse_next += 1
        self.refusals_scripted += 1

    @precondition(lambda self: len(self.lookups) > 0)
    @rule(data=strategies.data())
    def redeliver_a_handled_message(self, data: strategies.DataObject) -> None:
        handled = self.run(self._handled())
        if not handled:
            return
        candidate = data.draw(strategies.sampled_from(handled))
        result = self.run(
            run_one(self.worker, self.http, ENV, KEYS, candidate, self.now, self.rng)
        )
        assert result == Skipped("already_handled"), result

    @rule(seconds=strategies.integers(min_value=0, max_value=600))
    def clock_moves(self, seconds: int) -> None:
        self.now += timedelta(seconds=seconds)

    # --- checks after every action ---------------------------------------

    @invariant()
    def every_stored_moment_lies_within_the_run(self) -> None:
        self.run(check_moments(self.worker, T0, self.now))

    @invariant()
    def the_trace_holds_the_state(self) -> None:
        if replay.tracing():
            replay.write_table_digests(self.run(table_digests_async(self.worker)))

    @invariant()
    def each_lookup_was_needed_once(self) -> None:
        lookups = self.run(
            fetch_all(
                self.worker,
                "SELECT l.id, count(o.id) AS needed FROM duty_lookup l"
                " LEFT JOIN outbox o ON o.aggregate_id = l.id"
                " AND o.message_type = 'duty_rate_needed' GROUP BY l.id ORDER BY l.id",
                {},
                _LookupNeeds,
            )
        )
        assert len(lookups) == len(self.lookups)
        for lookup in lookups:
            assert lookup.needed == 1, lookup

    @invariant()
    def answers_exist_exactly_for_answered_lookups(self) -> None:
        lookups = self.run(
            fetch_all(
                self.worker,
                "SELECT l.state::text AS state, count(a.charge) AS answers"
                " FROM duty_lookup l"
                " LEFT JOIN duty_answer a ON a.lookup_id = l.id GROUP BY l.id"
                " ORDER BY l.id",
                {},
                _LookupAnswers,
            )
        )
        for lookup in lookups:
            expected = 2 if lookup.state == "answered" else 0
            assert lookup.answers == expected, lookup

    @invariant()
    def the_vendor_is_never_called_more_than_we_counted(self) -> None:
        lookups = self.run(
            fetch_all(
                self.worker,
                "SELECT l.calls, (SELECT count(*) FROM fake_vendor.duty_call c"
                "   WHERE c.destination = l.destination AND c.origin = l.origin"
                "   AND c.hs_code = l.hs_code) AS made"
                " FROM duty_lookup l ORDER BY l.id",
                {},
                _LookupCalls,
            )
        )
        extra = 0
        for lookup in lookups:
            assert lookup.made <= lookup.calls, lookup
            extra += max(lookup.calls - 1, 0)
        causes = self.run(self._used(LOSING)) + self.counted_crashes
        causes += self.refusals_scripted - self.network.refuse_next
        assert extra <= causes, (extra, causes)

    @invariant()
    def a_lookup_ends_unanswered_only_after_such_a_fault(self) -> None:
        ended = self.run(
            one_value(
                self.worker,
                "SELECT count(*) FROM duty_lookup"
                " WHERE state IN ('unknown_code', 'needs_person')",
                {},
                int,
            )
        )
        ending = self.run(self._used(ENDING))
        assert ended <= ending, (ended, ending)

    @invariant()
    def no_advisory_lock_is_left_held(self) -> None:
        held = self.run(
            one_value(
                self.worker,
                "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory'"
                " AND database = (SELECT oid FROM pg_database"
                " WHERE datname = current_database())",
                {},
                int,
            )
        )
        assert held == 0

    # --- helpers ---------------------------------------------------------

    async def _set_up(self) -> None:
        market = parse(market_texts(SG_GST + TH_BORDER, hs_rows=TH_HS))
        assert not isinstance(market, list)
        async with await connect(TEST_URL) as conn, transaction(conn):
            await load_market(conn, market, "fuzz", ACTOR, self.now, self.rng)
            await create_vendor_account(
                conn,
                DutyVendorName("acme"),
                DutyProvider.FAKE,
                ProviderAccountKind.FAKE,
                "http://mor/_fake/duty/acct",
                VENDOR_TIMEOUT,
                self.now,
                self.rng,
            )

    async def _faults_waiting(self) -> int:
        return await one_value(
            self.worker, "SELECT count(*) FROM fake_vendor.duty_fault", {}, int
        )

    async def _used(self, kinds: tuple[str, ...]) -> int:
        """Faults of these kinds the vendor has taken: scripted minus
        still waiting."""
        cur = await self.worker.cursor(row_factory=class_row(_FaultCount)).execute(
            "SELECT fault::text AS fault, count(*) AS count"
            " FROM fake_vendor.duty_fault f GROUP BY f.fault ORDER BY f.fault"
        )
        waiting: dict[str, int] = {}
        for fault_count in await cur.fetchall():
            waiting[fault_count.fault] = fault_count.count
        used = 0
        for kind in kinds:
            used += self.scripted.get(kind, 0) - waiting.get(kind, 0)
        return used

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

    def _draw_candidate(self, data: strategies.DataObject) -> Candidate | None:
        candidates = self.run(find_candidates(self.worker, self.now, 50))
        if not candidates:
            return None
        return data.draw(strategies.sampled_from(candidates))

    async def _handled(self) -> list[Candidate]:
        cur = await self.worker.cursor(row_factory=class_row(_HandledRow)).execute(
            "SELECT message_id, aggregate_id FROM outbox_delivery"
            " WHERE handled_at IS NOT NULL AND consumer = 'duty_rate_ask'"
            " ORDER BY seq, message_id"
        )
        handled: list[Candidate] = []
        for handled_row in await cur.fetchall():
            handled.append(
                Candidate(
                    message_id=handled_row.message_id,
                    consumer=ConsumerName.DUTY_RATE_ASK,
                    aggregate_type=AggregateType.DUTY_LOOKUP,
                    aggregate_id=handled_row.aggregate_id,
                )
            )
        return handled

    async def _drain_and_check(self) -> None:
        # Faults off, clock far ahead: every lookup must finish.
        async with transaction(self.worker):
            await self.worker.execute(
                """
                WITH faults AS (
                  SELECT seq FROM fake_vendor.duty_fault ORDER BY seq FOR UPDATE
                )
                DELETE FROM fake_vendor.duty_fault f
                USING faults WHERE f.seq = faults.seq
                """
            )
        self.network.refuse_next = 0
        for _ in range(20):
            self.now += timedelta(hours=2)
            await self._catch_up()
        waiting = await one_value(
            self.worker,
            "SELECT count(*) FROM duty_lookup WHERE state = 'requested'",
            {},
            int,
        )
        assert waiting == 0, "a lookup is still waiting after the drain"
        open_deliveries = await one_value(
            self.worker,
            "SELECT count(*) FROM outbox_delivery WHERE handled_at IS NULL",
            {},
            int,
        )
        assert open_deliveries == 0, "a delivery is still open after the drain"
        await check_moments(self.worker, T0, self.now)
        if replay.tracing():
            replay.write_table_digests(await table_digests_async(self.worker))


def test_duty_lookups_survive_faults_crashes_and_lost_answers(
    migrated_test_database: str,
    hypothesis_profile: Profile,
) -> None:
    replay.run_machine(
        DutyLookupFlow,
        settings(max_examples=examples(hypothesis_profile, 30), deadline=None),
    )
