"""Merchants' own addresses as a Hypothesis state machine against mor_test
(docs/design-in-shop.md §3): two merchants ask for the same few names, change their DNS
records or leave them behind, take addresses away, and look at once or let us look, with
a resolver and an authority that fail and a worker that dies halfway. After every action
no name is answered for a merchant whose record never named it; after draining, each
address is in use exactly if its record names it."""

import asyncio
import random
from collections import Counter
from collections.abc import Coroutine
from dataclasses import dataclass
from datetime import timedelta

import httpx2
from fuzz_check import replay
from hypothesis import settings, strategies
from hypothesis.stateful import (
    RuleBasedStateMachine,
    initialize,
    invariant,
    rule,
)
from postgresql_kit.rows import fetch_all

from mor.db.connect import Connection, connect
from mor.hosts.flow import Asked, Ended, ask_for_host, end_host, look_now
from mor.hosts.looking import Look, LookAtHost
from mor.hosts.records import HostState, HostUse, MerchantHost
from mor.hosts.store import hosts_of, served_host
from mor.ids import DnsLabel, HostName, MerchantHostId, MerchantId
from mor.messaging.worker import find_candidates, run_one
from tests.budget import Profile, examples
from tests.flow import reach
from tests.flow.run_rng import run_rngs
from tests.helpers import (
    ENV,
    KEYS,
    TEST_URL,
    Wired,
    WorkerCrash,
    crash,
    empty_tables,
    trace_state,
    wire,
)
from tests.hosts.support import (
    ABROAD,
    OWNER,
    PAY,
    Names,
    entering,
    look_until_quiet,
    looking_at,
    target_of,
)
from tests.people.support import new_seller
from tests.run_clock import RUN_START, check_moments


HOSTS = (ABROAD, PAY)
SELLERS = ("Shop One", "Shop Two")
ANSWERED = (HostState.POINTING, HostState.SERVING)
MILESTONES = (
    "an address in use",
    "a record that left",
    "a name from one merchant to the other",
    "a name two merchants have asked for",
    "an address taken away while we looked",
    "a worker that died after its look",
)
TALLY: Counter[str] = Counter()


@dataclass(frozen=True)
class LooksDue:
    id: MerchantHostId
    looks: int


class MerchantHosts(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.loop = asyncio.new_event_loop()
        self.run(empty_tables(TEST_URL))
        self.conn: Connection = self.run(connect(TEST_URL))
        self.now = RUN_START
        self.rng: random.Random  # drawn by the run's first action
        self.wired: Wired = wire(TEST_URL, lambda: self.now, lambda: self.rng)
        self.names = Names()
        self.look: LookAtHost = looking_at(TEST_URL, self.names, self.wired)
        self.sellers: list[MerchantId] = []
        # Whose record named them at some moment: only those may be answered.
        self.proven: set[MerchantHostId] = set()
        self.ended: set[MerchantHostId] = set()
        self.owners: dict[HostName, MerchantId] = {}  # who was last in use there
        self.reached: set[str] = set()

    def run[T](self, step: Coroutine[object, object, T]) -> T:
        return self.loop.run_until_complete(step)

    def teardown(self) -> None:
        async def close() -> None:
            await self.wired.http.aclose()
            await self.wired.control.aclose()
            await self.conn.close()

        try:
            if self.sellers:
                self.run(self._drained())
                self.run(check_moments(self.conn, RUN_START, self.now))
                self.run(trace_state(self.conn))
                reach.record(TALLY, self.reached)
        finally:
            self.run(close())
            self.loop.close()

    @initialize(rng=run_rngs())
    def two_merchants(self, rng: random.Random) -> None:
        self.rng = rng
        for name in SELLERS:
            self.sellers.append(self.run(new_seller(TEST_URL, name, self.now, rng)))

    async def _hosts(self) -> list[MerchantHost]:
        found: list[MerchantHost] = []
        for seller in self.sellers:
            found.extend(await hosts_of(self.conn, seller))
        return found

    # --- the merchants ---------------------------------------------------

    @rule(
        which=strategies.integers(0, 1),
        host=strategies.sampled_from(HOSTS),
        used_for=strategies.sampled_from(HostUse),
        with_record=strategies.sampled_from((True, True, False)),
    )
    def asks(
        self, which: int, host: HostName, used_for: HostUse, with_record: bool
    ) -> None:
        seller = self.sellers[which]
        before = self.run(hosts_of(self.conn, seller))
        free = all(held.used_for != used_for and held.host != host for held in before)
        asked = self.run(
            entering(
                self.conn,
                seller,
                lambda entry: ask_for_host(
                    self.conn, entry, host, used_for, OWNER, self.now, self.rng
                ),
            )
        )
        assert isinstance(asked, Asked) == free
        for held in self.run(self._hosts()):
            if held.host != host:
                continue
            if held.merchant_id != seller:
                self.reached.add("a name two merchants have asked for")
            elif free and with_record:
                self._point(host, held)

    def _point(self, host: HostName, named: MerchantHost) -> None:
        self.names.records[host] = target_of(TEST_URL, named)
        self.proven.add(named.id)

    @rule(data=strategies.data(), host=strategies.sampled_from(HOSTS))
    def the_record_changes(self, data: strategies.DataObject, host: HostName) -> None:
        """To any address asked for under that name, or away from us."""
        wanting = [held for held in self.run(self._hosts()) if held.host == host]
        choice = data.draw(strategies.sampled_from(("gone", "elsewhere", *wanting)))
        if isinstance(choice, MerchantHost):
            self._point(host, choice)
        elif choice == "gone":
            self.names.records.pop(host, None)
        else:
            self.names.records[host] = "shops.elsewhere.example"

    def _an_address(self, data: strategies.DataObject) -> MerchantHost | None:
        held = self.run(self._hosts())
        return data.draw(strategies.sampled_from(held)) if held else None

    @rule(data=strategies.data())
    def takes_away(self, data: strategies.DataObject) -> None:
        held = self._an_address(data)
        if held is not None:
            self.run(self._end(held))

    async def _end(self, held: MerchantHost) -> None:
        ended = await entering(
            self.conn,
            held.merchant_id,
            lambda entry: end_host(
                self.conn, entry, held.host, held.used_for, OWNER, self.now
            ),
        )
        assert ended == Ended()
        self.ended.add(held.id)

    @rule(data=strategies.data())
    def wants_a_look(self, data: strategies.DataObject) -> None:
        held = self._an_address(data)
        if held is None:
            return
        step = entering(
            self.conn,
            held.merchant_id,
            lambda entry: look_now(
                self.conn,
                entry,
                held.host,
                held.used_for,
                OWNER,
                self.now,
                self.rng,
            ),
        )
        assert self.run(step) == Asked()

    # --- the world and the worker ----------------------------------------

    @rule(
        resolver_is_down=strategies.sampled_from((False, False, True)),
        gives_certificates=strategies.sampled_from((True, True, False)),
    )
    def outside_changes(self, resolver_is_down: bool, gives_certificates: bool) -> None:
        self.names.resolver_is_down = resolver_is_down
        self.names.gives_certificates = gives_certificates

    @rule(minutes=strategies.sampled_from((1, 2, 11, 60, 60 * 25)))
    def time_passes_and_we_look(self, minutes: int) -> None:
        self.now += timedelta(minutes=minutes)
        self.run(self._work(self.look))

    async def _work(self, look: LookAtHost) -> None:
        await look_until_quiet(TEST_URL, self.wired, look, self.now, self.rng)

    @rule(takes_away=strategies.booleans())
    def something_happens_while_we_look(self, takes_away: bool) -> None:
        """The merchant takes the address away between our question and its answer, or
        the worker dies with the answer."""
        met: list[str] = []

        async def look(
            http: httpx2.AsyncClient, host: HostName, dns_label: DnsLabel
        ) -> Look:
            seen = await self.look(http, host, dns_label)
            if met:
                return seen
            if not takes_away:
                met.append("a worker that died after its look")
                raise WorkerCrash
            for held in await self._hosts():
                if held.dns_label == dns_label:
                    met.append("an address taken away while we looked")
                    await self._end(held)
            return seen

        async def step() -> None:
            due = await find_candidates(self.conn, self.now, 1)
            if not due:
                return
            worker = await connect(TEST_URL)
            try:
                await run_one(
                    worker,
                    self.wired.http,
                    ENV,
                    KEYS,
                    due[0],
                    self.now,
                    self.rng,
                    look,
                )
            except WorkerCrash:
                pass
            finally:
                await crash(worker)

        self.now += timedelta(minutes=1)
        self.run(step())
        self.reached.update(met)

    # --- what holds ------------------------------------------------------

    async def _answers(self, host: HostName) -> bool:
        page = await self.wired.control.get(
            f"http://{host}/.well-known/merchant-address"
        )
        assert page.status_code in (200, 404)
        return page.status_code == 200

    async def _each_name_is_its_merchants(self) -> None:
        answered: dict[HostName, MerchantHost] = {}
        for held in await self._hosts():
            assert held.id not in self.ended, "one taken away came back"
            if held.state in ANSWERED:
                assert held.host not in answered, "one merchant has a name"
                assert held.id in self.proven, "its record never named it"
                answered[held.host] = held
            in_use = await served_host(self.conn, held.merchant_id, held.used_for)
            assert (in_use == held.host) == (held.state == HostState.SERVING)
            if held.state == HostState.SERVING:
                self.reached.add("an address in use")
                before = self.owners.get(held.host, held.merchant_id)
                if before != held.merchant_id:
                    self.reached.add("a name from one merchant to the other")
                self.owners[held.host] = held.merchant_id
            elif held.host in self.owners and held.state == HostState.ASKED:
                if self.owners[held.host] == held.merchant_id:
                    self.reached.add("a record that left")
        for host in HOSTS:
            assert await self._answers(host) == (host in answered)

    async def _drained(self) -> None:
        """The outside works, and we looked at each address after its last change."""
        self.names.resolver_is_down = False
        self.names.gives_certificates = True
        for _ in range(3):  # the name is let go, taken, and opens
            self.now += timedelta(days=1, minutes=1)
            await self._work(self.look)
        await self._each_name_is_its_merchants()
        for held in await self._hosts():
            leads_here = self.names.records.get(held.host) == target_of(TEST_URL, held)
            assert (held.state == HostState.SERVING) == leads_here, held
        await self._one_look_is_due_for_each()

    async def _one_look_is_due_for_each(self) -> None:
        due = await fetch_all(
            self.conn,
            """
            SELECT o.aggregate_id AS id, count(*)::int AS looks
            FROM outbox_delivery d JOIN outbox o ON o.id = d.message_id
            JOIN merchant_host h ON h.id = o.aggregate_id
            WHERE d.handled_at IS NULL AND h.state <> 'ended'
            GROUP BY o.aggregate_id ORDER BY o.aggregate_id
            """,
            {},
            LooksDue,
        )
        assert {each.id for each in due} == {held.id for held in await self._hosts()}
        assert all(each.looks == 1 for each in due), due

    @invariant()
    def names_and_buyers_agree(self) -> None:
        async def step() -> None:
            await self._each_name_is_its_merchants()
            await trace_state(self.conn)

        self.run(step())


def test_a_name_is_answered_for_the_merchant_its_record_names(
    migrated_test_database: str,
    hypothesis_profile: Profile,
) -> None:
    TALLY.clear()
    replay.run_rounds(
        "merchant-host-flow",
        MerchantHosts,
        MILESTONES,
        TALLY,
        settings(deadline=None),
        examples=examples(hypothesis_profile, 40),
        reach_dir=reach.REACH_DIR,
    )
