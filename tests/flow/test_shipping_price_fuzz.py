"""The live carrier price flow as a Hypothesis state machine against
mor_test and the fake carrier in-process (docs/design-quote.md §4, 4c-2).

Actions: ask for a price (also one already open or held); run a delivery;
the worker catches up; crash after `prepare` committed, with or without
the call made; script a carrier fault; refuse the next connection;
redeliver a handled message; move the clock, now and then past a price's
period; switch the account's expiry rule.

After every action: at most one open request per combination; an ask
returns the open request or a lookup usable at that moment; one
`shipping_price_needed` per lookup; an answered lookup's parts sum to its
total, and only answered lookups have parts; the carrier was never called
more often than we counted; every counted call beyond the first per lookup
has a cause (a fault that loses the answer, a refused connection, or a
crash); and a lookup ends without a price only after a fault that ends it.
After draining with faults off: no request is still open.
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
from mor.carriers.accounts import create_carrier_account
from mor.carriers.prices import (
    NoCarrierAccount,
    read_price,
    request_shipping_price,
    set_price_rule,
)
from mor.carriers.records import (
    CarrierProvider,
    Parcel,
    PriceExpiry,
    PriceQuestion,
    PriceState,
)
from mor.db.connect import Connection, connect
from mor.ids import (
    ActorId,
    CarrierCode,
    CountryCode,
    ServiceCode,
    ShippingPriceLookupId,
)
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
    carrier_faults_off,
    crash_around_a_call,
    empty_tables,
    wire,
)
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
class _OpenRequests:
    requests: int


@dataclass(frozen=True)
class _LookupNeeds:
    id: ShippingPriceLookupId
    needed: int


@dataclass(frozen=True, kw_only=True)
class _LookupParts:
    state: str
    total_minor: int | None
    parts: int
    parts_minor: int


@dataclass(frozen=True)
class _CallCount:
    counted: int
    made: int


T0 = RUN_START
ACTOR = Actor(ActorKind.SYSTEM, ActorId("fuzz"))
VALID_FOR = timedelta(hours=6)
QUESTIONS = (
    PriceQuestion(
        carrier=CarrierCode("carrier"),
        service=ServiceCode("exp"),
        origin=CountryCode("VN"),
        destination=CountryCode("SG"),
        parcel=Parcel(weight_g=1000, length_mm=200, width_mm=150, height_mm=100),
    ),
    PriceQuestion(
        carrier=CarrierCode("carrier"),
        service=ServiceCode("exp"),
        origin=CountryCode("VN"),
        destination=CountryCode("SG"),
        parcel=Parcel(weight_g=2500, length_mm=400, width_mm=300, height_mm=200),
    ),
    PriceQuestion(
        carrier=CarrierCode("carrier"),
        service=ServiceCode("exp"),
        origin=CountryCode("VN"),
        destination=CountryCode("AU"),
        parcel=Parcel(weight_g=1000, length_mm=200, width_mm=150, height_mm=100),
    ),
)
# Faults after which the answer is lost, so the lookup is asked again.
LOSING = ("fail_500", "timeout_after_work")
ENDING = ("not_served", "undecodable", "parts_mismatch")
ANSWERING = ("other_currency", "already_expired")


class ShippingPriceFlow(RuleBasedStateMachine):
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
        # The model: the request each question has open, as an ask saw it.
        self.open: dict[PriceQuestion, ShippingPriceLookupId] = {}
        self.scripted: dict[str, int] = {}
        self.refusals_scripted = 0
        self.counted_crashes = 0

    def run[T](self, step: Coroutine[object, object, T]) -> T:
        return self.loop.run_until_complete(step)

    def teardown(self) -> None:
        try:
            if self.open:
                self.run(self._drain_and_check())
        finally:
            self.run(self.http.aclose())
            self.run(self.control.aclose())
            self.run(self.worker.close())
            self.loop.close()

    # --- actions ---------------------------------------------------------

    @initialize(rng=run_rngs(), question=strategies.sampled_from(QUESTIONS))
    def a_first_price_is_asked(
        self, rng: random.Random, question: PriceQuestion
    ) -> None:
        """So a delivery is there to crash or fault from the first step."""
        self.rng = rng
        self.run(self._set_up())
        self.ask_for_a_price(question)

    @rule(question=strategies.sampled_from(QUESTIONS))
    def ask_for_a_price(self, question: PriceQuestion) -> None:
        async def step() -> None:
            async with await connect(TEST_URL) as conn:
                async with transaction(conn):
                    asked = await request_shipping_price(
                        conn, question, ACTOR, self.now, self.rng
                    )
                assert not isinstance(asked, NoCarrierAccount)
                held = await read_price(conn, question)
            if held.open_id == asked:
                known = self.open.get(question)
                # Still open since the last ask: the same request.
                assert known is None or known == asked or not await self._is_open(known)
                self.open[question] = asked
                return
            # Not open: it must be a finished lookup usable right now.
            assert held.latest is not None and held.latest.id == asked
            assert held.latest.usable_until > self.now, (held.latest, self.now)

        self.run(step())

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
            self.control.post("http://mor/_fake/carrier/faults", json={"fault": fault})
        )
        assert response.status_code == 204

    @precondition(lambda self: self.network.refuse_next < 2)
    @rule()
    def refuse_the_next_connection(self) -> None:
        self.network.refuse_next += 1
        self.refusals_scripted += 1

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

    @rule()
    def clock_passes_a_period(self) -> None:
        self.now += VALID_FOR

    @rule(expiry=strategies.sampled_from(PriceExpiry))
    def the_expiry_rule_is_switched(self, expiry: PriceExpiry) -> None:
        async def step() -> None:
            async with await connect(TEST_URL) as conn, transaction(conn):
                await set_price_rule(conn, CarrierCode("carrier"), VALID_FOR, expiry)

        self.run(step())

    # --- checks after every action ---------------------------------------

    @invariant()
    def every_stored_moment_lies_within_the_run(self) -> None:
        self.run(check_moments(self.worker, T0, self.now))

    @invariant()
    def the_trace_holds_the_state(self) -> None:
        if replay.tracing():
            replay.write_table_digests(self.run(table_digests_async(self.worker)))

    @invariant()
    def at_most_one_request_is_open_per_combination(self) -> None:
        repeated = self.run(
            fetch_all(
                self.worker,
                "SELECT count(*) AS requests FROM shipping_price_lookup"
                " WHERE state = 'requested'"
                " GROUP BY carrier, service, origin, destination, weight_g,"
                " length_mm, width_mm, height_mm HAVING count(*) > 1"
                " ORDER BY carrier, service, origin, destination, weight_g,"
                " length_mm, width_mm, height_mm",
                {},
                _OpenRequests,
            )
        )
        assert repeated == []

    @invariant()
    def each_lookup_was_needed_once(self) -> None:
        lookups = self.run(
            fetch_all(
                self.worker,
                "SELECT l.id, count(o.id) AS needed FROM shipping_price_lookup l"
                " LEFT JOIN outbox o ON o.aggregate_id = l.id"
                " AND o.message_type = 'shipping_price_needed'"
                " GROUP BY l.id ORDER BY l.id",
                {},
                _LookupNeeds,
            )
        )
        for lookup in lookups:
            assert lookup.needed == 1, lookup

    @invariant()
    def parts_exist_only_for_prices_and_sum_to_them(self) -> None:
        lookups = self.run(
            fetch_all(
                self.worker,
                "SELECT l.state::text AS state, l.total_minor,"
                " count(p.line_no) AS parts,"
                " coalesce(sum(p.amount_minor), 0) AS parts_minor"
                " FROM shipping_price_lookup l"
                " LEFT JOIN shipping_price_part p ON p.lookup_id = l.id GROUP BY l.id"
                " ORDER BY l.id",
                {},
                _LookupParts,
            )
        )
        for lookup in lookups:
            if PriceState(lookup.state) == PriceState.ANSWERED:
                assert lookup.parts > 0, lookup
                assert lookup.parts_minor == lookup.total_minor, lookup
            else:
                assert lookup.parts == 0, lookup

    @invariant()
    def the_carrier_is_never_called_more_than_we_counted(self) -> None:
        calls = self.run(
            fetch_all(
                self.worker,
                "SELECT (SELECT coalesce(sum(l.calls), 0) FROM shipping_price_lookup l"
                "   WHERE l.service = c.service AND l.destination = c.destination"
                "   AND l.weight_g = c.weight_g AND l.length_mm = c.length_mm"
                "   AND l.width_mm = c.width_mm AND l.height_mm = c.height_mm)"
                " AS counted, count(*) AS made"
                " FROM fake_vendor.carrier_call c"
                " GROUP BY c.service, c.destination, c.weight_g, c.length_mm,"
                " c.width_mm, c.height_mm"
                " ORDER BY c.service, c.destination, c.weight_g, c.length_mm,"
                " c.width_mm, c.height_mm",
                {},
                _CallCount,
            )
        )
        for call in calls:
            assert call.made <= call.counted, call
        extra = self.run(
            one_value(
                self.worker,
                "SELECT coalesce(sum(greatest(calls - 1, 0)), 0)"
                " FROM shipping_price_lookup",
                {},
                int,
            )
        )
        causes = self.run(self._used(LOSING)) + self.counted_crashes
        causes += self.refusals_scripted - self.network.refuse_next
        assert extra <= causes, (extra, causes)

    @invariant()
    def a_lookup_ends_without_a_price_only_after_such_a_fault(self) -> None:
        ended = self.run(
            one_value(
                self.worker,
                "SELECT count(*) FROM shipping_price_lookup"
                " WHERE state IN ('not_served', 'needs_person')",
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
        async with await connect(TEST_URL) as conn, transaction(conn):
            await create_carrier_account(
                conn,
                CarrierCode("carrier"),
                CarrierProvider.FAKE,
                ProviderAccountKind.FAKE,
                "http://mor/_fake/carrier/keyed/acct",
                VENDOR_TIMEOUT,
                VALID_FOR,
                PriceExpiry.CARRIER_FIRST,
                self.now,
                self.rng,
            )

    async def _is_open(self, lookup_id: ShippingPriceLookupId) -> bool:
        state = await one_value(
            self.worker,
            "SELECT state FROM shipping_price_lookup WHERE id = %(lookup)s",
            {"lookup": lookup_id},
            PriceState,
        )
        return state == PriceState.REQUESTED

    async def _faults_waiting(self) -> int:
        return await one_value(
            self.worker, "SELECT count(*) FROM fake_vendor.carrier_fault", {}, int
        )

    async def _used(self, kinds: tuple[str, ...]) -> int:
        """Faults of these kinds the carrier has taken: scripted minus
        still waiting."""
        cur = await self.worker.cursor(row_factory=class_row(_FaultCount)).execute(
            "SELECT fault::text AS fault, count(*) AS count"
            " FROM fake_vendor.carrier_fault f GROUP BY f.fault ORDER BY f.fault"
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
            " WHERE handled_at IS NOT NULL AND consumer = 'shipping_price_ask'"
            " ORDER BY seq, message_id"
        )
        handled: list[Candidate] = []
        for handled_row in await cur.fetchall():
            handled.append(
                Candidate(
                    message_id=handled_row.message_id,
                    consumer=ConsumerName.SHIPPING_PRICE_ASK,
                    aggregate_type=AggregateType.SHIPPING_PRICE_LOOKUP,
                    aggregate_id=handled_row.aggregate_id,
                )
            )
        return handled

    async def _drain_and_check(self) -> None:
        # Faults off, clock ahead: every request must finish.
        async with transaction(self.worker):
            await carrier_faults_off(self.worker)
        self.network.refuse_next = 0
        for _ in range(20):
            self.now += timedelta(hours=2)
            await self._catch_up()
        waiting = await one_value(
            self.worker,
            "SELECT count(*) FROM shipping_price_lookup WHERE state = 'requested'",
            {},
            int,
        )
        assert waiting == 0, "a request is still open after the drain"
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


def test_shipping_prices_survive_faults_crashes_expiry_and_lost_answers(
    migrated_test_database: str,
    hypothesis_profile: Profile,
) -> None:
    replay.run_machine(
        ShippingPriceFlow,
        settings(max_examples=examples(hypothesis_profile, 30), deadline=None),
    )
