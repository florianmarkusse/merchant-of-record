"""Connecting shops (docs/design-storefront.md §9, §10) as a Hypothesis state machine
against mor_test, the fake platform and the worker.

The run draws in which of its three ways the platform gives tokens, and starts deep:
two shops, some with our app and some opened already. Actions: a shop installs or
removes our app and asks for its data to be deleted, its webhook sent once, twice, badly
signed or held back; the merchant
opens the app, with a session that is fresh, sent twice, too old, or from before the
app was removed; staff link a shop; a call fails, loses its answer or is refused;
webhooks come late, the newest first; run a delivery, crash a renewal or a local step,
let one meet its fact again, or let an opening die; the clock moves, now and then to
the next renewal. While a call waits for its answer, the worker runs, or the shop
removes our app, asks for its deletion too, or installs the app anew.

A model beside it holds which shops have our app and whose each is. After every
action: a connection is lost, or holds a token the shop would refuse, only after the
shop removed our app or a last-use token's answer was lost; an opening answers what
happened; each token has its renewal waiting; each shop has its one merchant for good.
Once the worker is done, a shop that told us it removed our app is uninstalled. After
draining with faults off: every other shop is connected once its merchant opens the
app, stays so, and takes the token we hold. Of a shop we deleted nothing is left; one
that asked and did not install our app since is deleted, and no other.
"""

import asyncio
import dataclasses
import random
from collections import Counter
from collections.abc import Coroutine
from dataclasses import dataclass
from datetime import timedelta
from typing import Literal

import httpx2
from fuzz_check import replay, rounds
from hypothesis import settings, strategies
from hypothesis.stateful import (
    RuleBasedStateMachine,
    initialize,
    invariant,
    precondition,
    rule,
)
from messaging_kit.outcome import Failed, Ran, Skipped
from postgresql_kit.connection import transaction
from postgresql_kit.rows import maybe_value, one_value
from postgresql_test_kit.digest import table_digests_async

from mor.db.connect import Connection, connect
from mor.dev_vendors.shop import FLAVOURS, Flavour
from mor.ids import MerchantId, ShopDomain
from mor.messaging.delivery import Candidate
from mor.messaging.routing import ConsumerName
from mor.messaging.worker import drain_once, find_candidates, run_one
from mor.public_ids import merchant_public_id
from mor.shops.records import LockedConnection, RedactionEnd
from mor.shops.store import Linked, ShopHasMerchant
from tests.budget import Profile, examples
from tests.flow import reach
from tests.flow.connecting_checks import (
    CONNECTED,
    NEEDS_RECONNECT,
    UNINSTALLED,
    check_connections,
    connections,
    history,
    last_uninstall_was_told,
    merchant_ids,
    refresh_is_good,
    token_is_of_this_install,
    unhandled_but_renewals,
    webhooks_waiting,
)
from tests.flow.forgetting_checks import (
    check_forgotten,
    check_redactions,
    ends_of_this_install,
    is_forgotten,
    note_redaction,
    redactions_read,
)
from tests.flow.payment_checks import (
    StoredDelivery,
    catch_up,
    crash_in_a_local_step,
    handled_locally,
    meet_again,
)
from tests.flow.run_rng import run_rngs
from tests.helpers import (
    ENV,
    KEYS,
    TEST_URL,
    WorkerCrash,
    crash_around_a_call,
    empty_tables,
    wire,
)
from tests.run_clock import RUN_START, check_moments
from tests.shops.support import (
    Shops,
    ask_redaction,
    fault,
    install,
    link,
    new_merchant,
    open_with,
    register_app,
    release_webhooks,
    session_token,
    token_works,
    uninstall,
)


SHOPS = (ShopDomain("linen.example"), ShopDomain("silk.example"))

type Push = Literal["once", "twice", "bad_signature", "held"]
PUSHES: tuple[Push, ...] = ("once", "once", "twice", "bad_signature", "held", "held")
type Start = Literal["no app", "installed", "opened"]
STARTS: tuple[Start, ...] = ("no app", "installed", "opened", "opened")
# What a session was through when it reaches us.
type Session = Literal["fresh", "twice", "too old", "removed since", "installed anew"]
SESSIONS: tuple[Session, ...] = (
    "fresh",
    "fresh",
    "fresh",
    "twice",
    "too old",
    "removed since",
    "installed anew",
)
# What happens between the platform's answer to a call and our code.
type Meanwhile = Literal[
    "nothing",
    "the worker runs",
    "removed",
    "removed quietly",
    "removed for good",
    "installed anew",
]
MEANWHILES: tuple[Meanwhile, ...] = (
    "nothing",
    "nothing",
    "the worker runs",
    "removed",
    "removed quietly",
    "removed for good",
    "installed anew",
)
LOCAL_STEPS = (
    ConsumerName.SHOP_INBOX_DECODE,
    ConsumerName.SHOP_NOTICE_MATCH,
    ConsumerName.SHOP_REDACT,
)
MILESTONES = (
    "shop_notice_unmatched",
    "shop_access_doubted",
    "needs_reconnect",
    "uninstalled",
    "connected again",
    "a token renewed",
    "a linked shop opened",
    "linked too late",
    "opened on what we hold",
    "not opened: not_installed",
    "not opened: no_answer",
    "not opened: session_refused",
    "an opening died",
    "removed during a first opening",
    "connected though removed meanwhile",
    "removed during a later opening",
    "removed during a renewal",
    "a renewal waited for an opening",
    "a late notice met a connected shop",
    "a lost answer cost the tokens",
    "crash around shop_access_renew",
    "crash in shop_inbox_decode",
    "crash in shop_notice_match",
    "met again: shop_inbox_decode",
    "met again: shop_notice_match",
    "a shop deleted",
    "a shop deleted that never connected",
    "asked long ago, and still installed",
    "a deleted shop connected again",
    "asked for its deletion during a call",
    "a token of before the deletion refused",
    "crash in shop_redact",
    "met again: shop_redact",
)
TALLY: Counter[str] = Counter()


@dataclass(kw_only=True)
class _Shop:
    """What the outside world did, and what that lets our side do."""

    installed: bool = False
    removals: int = 0
    link: MerchantId | None = None
    owner: MerchantId | None = None
    # Since we last held good ones, the shop removed our app or an answer was lost: so
    # it may refuse us, and our token may be one of an earlier install.
    may_refuse: bool = False
    may_be_stale: bool = False
    ended: int = 0  # how often its connection was lost


type Call = Literal["a first opening", "a later opening", "a renewal"]


@dataclass(frozen=True, kw_only=True)
class _DuringCall:
    call: Call
    shop: ShopDomain
    what: Meanwhile
    after: int = 0  # so many calls are answered first


class ConnectingFlow(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.loop = asyncio.new_event_loop()
        self.run(empty_tables(TEST_URL))
        self.clock = [RUN_START]
        self.rng: random.Random  # drawn by the run's first action
        self.wired = wire(
            TEST_URL, lambda: self.clock[0], lambda: self.rng, answered=self._answered
        )
        self.worker: Connection = self.run(connect(TEST_URL))
        self.world: Shops  # made by the run's first action
        self.flavour: Flavour
        self.started = False
        self.shops: dict[ShopDomain, _Shop] = {}
        for shop in SHOPS:
            self.shops[shop] = _Shop()
        self.merchants: set[MerchantId] = set()
        self.during: _DuringCall | None = None
        # Calls whose answer was lost: by a fault (scripted less waiting) or a crash.
        self.timeouts_scripted = 0
        self.crashes_after_answer = 0
        self.losses_seen = 0
        self.install_asked: dict[str, int] = {}  # `check_redactions`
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
        rng=run_rngs(),
        flavour=strategies.sampled_from(FLAVOURS),
        first=strategies.sampled_from(STARTS),
        second=strategies.sampled_from(STARTS),
        linked=strategies.booleans(),
    )
    def shops_have_our_app(
        self,
        rng: random.Random,
        flavour: Flavour,
        first: Start,
        second: Start,
        linked: bool,
    ) -> None:
        self.rng = rng
        self.flavour = flavour

        async def step() -> None:
            self.world = await register_app(
                TEST_URL, flavour, self.wired, self.clock, rng
            )
            if linked:
                await self._link(SHOPS[0])
            for shop, start in zip(SHOPS, (first, second), strict=True):
                if start != "no app":
                    await self._install(shop)
                if start == "opened":
                    await self._open(shop, await session_token(self.world, shop))

        self.run(step())
        self.started = True

    # --- the merchant and its shop ---------------------------------------

    @rule(shop=strategies.sampled_from(SHOPS))
    def a_shop_installs_our_app(self, shop: ShopDomain) -> None:
        self.run(self._install(shop))

    @rule(shop=strategies.sampled_from(SHOPS), push=strategies.sampled_from(PUSHES))
    def a_shop_removes_our_app(self, shop: ShopDomain, push: Push) -> None:
        if self.shops[shop].installed:
            self.run(self._uninstall(shop, push))

    @rule(shop=strategies.sampled_from(SHOPS), push=strategies.sampled_from(PUSHES))
    def a_shop_asks_for_its_deletion(self, shop: ShopDomain, push: Push) -> None:
        """Which only one without our app does."""
        if self.shops[shop].removals > 0 and not self.shops[shop].installed:
            self.run(self._redact(shop, push))

    @precondition(lambda self: self._installed() != [])
    @rule(data=strategies.data(), push=strategies.sampled_from(PUSHES))
    def a_shop_leaves_for_good(self, data: strategies.DataObject, push: Push) -> None:
        shop = data.draw(strategies.sampled_from(self._installed()))

        async def step() -> None:
            await self._uninstall(shop, push)
            await self._redact(shop, "once")

        self.run(step())

    @rule(shop=strategies.sampled_from(SHOPS))
    def a_shop_comes_back_before_its_ask_arrives(self, shop: ShopDomain) -> None:
        """Walked whole: a token says that the shop has our app, and it is kept."""

        async def step() -> None:
            await self._install(shop)
            await self._uninstall(shop, "once")
            await self._redact(shop, "held")
            await self._install(shop)
            await self._open(shop, await session_token(self.world, shop))
            await self._release()
            await self._catch_up()

        self.run(step())

    @precondition(lambda self: self._installed() != [])
    @rule(
        data=strategies.data(),
        session=strategies.sampled_from(SESSIONS),
        during=strategies.sampled_from(MEANWHILES),
        at_its_last_call=strategies.booleans(),
        push=strategies.sampled_from(PUSHES),
    )
    def a_merchant_opens_the_app(
        self,
        data: strategies.DataObject,
        session: Session,
        during: Meanwhile,
        at_its_last_call: bool,
        push: Push,
    ) -> None:
        shop = data.draw(strategies.sampled_from(self._installed()))
        self.run(self._open_after(shop, session, during, at_its_last_call, push))

    @precondition(lambda self: self._installed() != [])
    @rule(data=strategies.data(), with_call=strategies.booleans())
    def an_opening_dies(self, data: strategies.DataObject, with_call: bool) -> None:
        shop = data.draw(strategies.sampled_from(self._installed()))

        async def step() -> None:
            token = await session_token(self.world, shop)
            self.wired.network.crash_next = (
                "after_answer" if with_call else "before_send"
            )
            before = await self._connection(shop)
            try:
                await open_with(self.world, token)
            except WorkerCrash:
                self.met.add("an opening died")
                self.crashes_after_answer += with_call
            finally:
                self.wired.network.crash_next = None
            assert await self._connection(shop) == before

        self.run(step())

    @rule(shop=strategies.sampled_from(SHOPS))
    def staff_link_a_shop(self, shop: ShopDomain) -> None:
        self.run(self._link(shop))

    # --- the platform ----------------------------------------------------

    @precondition(lambda self: self.run(self._webhooks_wait()))
    @rule()
    def the_platform_sends_what_it_held(self) -> None:
        self.run(self._release())

    @precondition(lambda self: self.run(self._faults_waiting()) < 2)
    @rule(
        operation=strategies.sampled_from(("token", "token", "token", "shop")),
        kind=strategies.sampled_from(("fail_500", "timeout_after_work")),
    )
    def the_next_call_goes_wrong(self, operation: str, kind: str) -> None:
        self.timeouts_scripted += kind == "timeout_after_work"
        self.run(fault(self.world, operation, kind))

    @rule()
    def the_next_connection_is_refused(self) -> None:
        self.wired.network.refuse_next = 1

    # --- the worker and the clock ----------------------------------------

    @rule(data=strategies.data())
    def run_a_delivery(self, data: strategies.DataObject) -> None:
        due = self._due(tuple(ConsumerName))
        if due:
            self.run(self._deliver(data.draw(strategies.sampled_from(due))))

    @rule()
    def the_worker_catches_up(self) -> None:
        self.run(self._catch_up())

    @precondition(lambda self: self._due((ConsumerName.SHOP_ACCESS_RENEW,)) != [])
    @rule(
        data=strategies.data(),
        during=strategies.sampled_from(MEANWHILES),
    )
    def a_token_is_renewed(
        self, data: strategies.DataObject, during: Meanwhile
    ) -> None:
        due = self._due((ConsumerName.SHOP_ACCESS_RENEW,))
        candidate = data.draw(strategies.sampled_from(due))

        async def step() -> None:
            shop = await self._shop_of(candidate)
            self.during = _DuringCall(call="a renewal", shop=shop, what=during)
            await self._deliver(candidate)
            self.during = None  # it may have made no call

        self.run(step())

    @precondition(lambda self: self.flavour == "strict" and self._installed() != [])
    @rule()
    def a_renewals_answer_is_lost(self) -> None:
        """Walked whole, as where a refresh token works once this costs the connection:
        the next renewal is made, not answered, and tried again."""

        async def step() -> None:
            self.timeouts_scripted += 1
            await fault(self.world, "token", "timeout_after_work")
            self.clock[0] += timedelta(minutes=50)
            await self._catch_up()
            self.clock[0] += timedelta(minutes=1)
            await self._catch_up()

        self.run(step())

    @precondition(lambda self: self._due((ConsumerName.SHOP_ACCESS_RENEW,)) != [])
    @rule(data=strategies.data(), with_call=strategies.booleans())
    def crash_around_a_renewal(
        self, data: strategies.DataObject, with_call: bool
    ) -> None:
        due = self._due((ConsumerName.SHOP_ACCESS_RENEW,))
        candidate = data.draw(strategies.sampled_from(due))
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
            self.crashes_after_answer += with_call
            self.met.add(f"crash around {candidate.consumer.value}")

    @precondition(lambda self: self._due(LOCAL_STEPS) != [])
    @rule(data=strategies.data())
    def crash_inside_a_step(self, data: strategies.DataObject) -> None:
        candidate = data.draw(strategies.sampled_from(self._due(LOCAL_STEPS)))
        self.met.add(f"crash in {candidate.consumer.value}")
        self.run(crash_in_a_local_step(candidate, self.clock[0], self.rng))

    @precondition(lambda self: self.run(handled_locally(self.worker)) != [])
    @rule(data=strategies.data())
    def a_step_meets_its_fact_again(self, data: strategies.DataObject) -> None:
        handled: list[StoredDelivery] = self.run(handled_locally(self.worker))
        chosen = data.draw(strategies.sampled_from(handled))
        self.met.add(f"met again: {chosen.consumer}")
        self.run(meet_again(chosen, self.clock[0], self.rng))

    @rule(seconds=strategies.integers(min_value=0, max_value=600))
    def clock_moves(self, seconds: int) -> None:
        self.clock[0] += timedelta(seconds=seconds)

    @rule()
    def clock_comes_to_the_next_renewal(self) -> None:
        self.clock[0] += timedelta(minutes=50)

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
        await check_connections(self.worker)
        await check_forgotten(self.worker)
        await check_redactions(self.worker, self.install_asked, all_ended=False)
        assert await merchant_ids(self.worker) == self.merchants
        losses = await self._losses()
        lost = self.flavour == "strict" and losses > self.losses_seen
        self.losses_seen = losses
        connected: set[ShopDomain] = set()
        for connection in await connections(self.worker):
            connected.add(connection.shop_domain)
            await self._check_shop(connection, lost)
        for shop, model in self.shops.items():
            assert (shop in connected) == (model.owner is not None), (shop, model)

    async def _check_shop(self, connection: LockedConnection, lost: bool) -> None:
        """The model says whether the shop had a reason to refuse us."""
        model = self.shops[connection.shop_domain]
        assert connection.merchant_id == model.owner, (connection, model)
        model.may_refuse = model.may_refuse or lost
        states = await history(self.worker, connection.id)
        ended = len(states) - states.count(CONNECTED)
        assert ended == model.ended or model.may_refuse, (states, model)
        if ended > model.ended and not model.may_be_stale:
            self.met.add("a lost answer cost the tokens")
        model.ended = ended
        if connection.state == CONNECTED:
            fresh = await token_is_of_this_install(self.worker, connection)
            assert fresh or model.may_be_stale, (connection, model)
            model.may_be_stale = not fresh
        good = await self._would_be_granted(connection)
        if connection.state == CONNECTED:
            assert good or model.may_refuse, (connection, model)
        model.may_refuse = not good

    async def _would_be_granted(self, connection: LockedConnection) -> bool:
        match self.flavour:
            case "signed":
                return self.shops[connection.shop_domain].installed
            case "rotating" | "strict":
                if connection.access is None:
                    return False
                return await refresh_is_good(self.worker, connection)

    async def _check_told(self) -> None:
        """With nothing left to handle, who told us that it removed our app is
        uninstalled, not only waiting for its merchant."""
        if await unhandled_but_renewals(self.worker) > 0:
            return  # a call is tried again later
        await check_redactions(self.worker, self.install_asked, all_ended=True)
        for shop in SHOPS:
            await self._check_deleted(shop)
        for connection in await connections(self.worker):
            shop = connection.shop_domain
            if self.shops[shop].installed:
                continue
            if await last_uninstall_was_told(self.worker, shop):
                assert connection.state == UNINSTALLED, connection

    async def _check_deleted(self, shop: ShopDomain) -> None:
        """One that told us to and has not installed our app since."""
        if self.shops[shop].installed:
            return
        ends = await ends_of_this_install(self.worker, self.install_asked, shop)
        if ends == []:
            return
        assert set(ends) == {RedactionEnd.DELETED}, (shop, ends)
        connection = await self._connection(shop)
        if connection is None:
            self.met.add("a shop deleted that never connected")
        else:
            assert await is_forgotten(self.worker, connection.id), connection
            self.met.add("a shop deleted")

    # --- helpers ---------------------------------------------------------

    def _installed(self) -> list[ShopDomain]:
        found: list[ShopDomain] = []
        for shop in SHOPS:
            if self.shops[shop].installed:
                found.append(shop)
        return found

    async def _install(self, shop: ShopDomain) -> None:
        await install(self.world, shop)
        self.shops[shop].installed = True

    async def _uninstall(self, shop: ShopDomain, push: Push) -> None:
        model = self.shops[shop]
        model.installed = False
        model.removals += 1
        model.may_refuse = True
        model.may_be_stale = True
        await uninstall(self.world, push, shop)

    async def _redact(self, shop: ShopDomain, push: Push) -> None:
        await ask_redaction(self.world, push, shop)
        await note_redaction(self.worker, self.install_asked, shop)

    async def _link(self, shop: ShopDomain) -> None:
        model = self.shops[shop]
        merchant_id = await new_merchant(self.world)
        self.merchants.add(merchant_id)
        match await link(self.world, merchant_id, shop):
            case Linked():
                assert model.owner is None, model
                model.link = merchant_id
            case ShopHasMerchant(merchant_id=owner):
                assert owner == model.owner, model
                self.met.add("linked too late")

    async def _release(self) -> None:
        waiting = 0
        for shop in SHOPS:
            count = await webhooks_waiting(self.worker, shop)
            waiting += count
            connection = await self._connection(shop)
            if count == 0 or connection is None or connection.state != CONNECTED:
                continue
            if await token_is_of_this_install(self.worker, connection):
                self.met.add("a late notice met a connected shop")
        assert await release_webhooks(self.world) == waiting

    async def _connection(self, shop: ShopDomain) -> LockedConnection | None:
        for connection in await connections(self.worker):
            if connection.shop_domain == shop:
                return connection
        return None

    async def _open_after(
        self,
        shop: ShopDomain,
        session: Session,
        during: Meanwhile,
        at_its_last_call: bool,
        push: Push,
    ) -> None:
        token = await session_token(self.world, shop)
        match session:
            case "fresh":
                pass
            case "twice":
                await self._open(shop, token)
            case "too old":
                self.clock[0] += timedelta(minutes=2)
                answer = await open_with(self.world, token)
                assert (answer.status_code, answer.json()) == (
                    401,
                    {"error": "session_refused"},
                )
                self.met.add("not opened: session_refused")
                return
            case "removed since":
                await self._uninstall(shop, push)
            case "installed anew":
                await self._uninstall(shop, push)
                await self._install(shop)
        model = self.shops[shop]
        first = model.owner is None
        # Only a new merchant's opening makes a second call, for the shop's name.
        calls = 2 if first and model.link is None else 1
        self.during = _DuringCall(
            call="a first opening" if first else "a later opening",
            shop=shop,
            what=during,
            after=calls - 1 if at_its_last_call else 0,
        )
        await self._open(shop, token)
        self.during = None  # it may have made no call

    async def _open(self, shop: ShopDomain, token: str) -> None:
        """The answer says what happened: the platform's, and what we made of it."""
        model = self.shops[shop]
        had_app, removals = model.installed, model.removals
        failures = await self._failures()
        read = await redactions_read(self.worker, shop)
        before = await self._connection(shop)
        deleted = before is not None and await is_forgotten(self.worker, before.id)
        answer = await open_with(self.world, token)
        after = await self._connection(shop)
        failed = await self._failures() > failures
        # Asked while we wait for a token, or long ago and read only then.
        redacted = await redactions_read(self.worker, shop) > read
        match answer.status_code:
            case 200:
                assert after is not None
                assert after.state == CONNECTED, after
                if model.owner is None and not model.installed:
                    self.met.add("connected though removed meanwhile")
                self._check_owner(model, answer, after)
                if deleted:
                    self.met.add("a deleted shop connected again")
                if before is not None and after.access_number == before.access_number:
                    assert failed, "no token was asked for"
                    self.met.add("opened on what we hold")
            case 409:
                assert answer.json() == {"error": "not_installed"}
                assert not had_app or model.removals > removals, "it has our app"
                assert after is None or before is not None
                self.met.add("not opened: not_installed")
            case 503:
                assert answer.json() == {"error": "no_answer"}
                assert failed or redacted, "the platform did answer"
                assert after is None or after.state != CONNECTED, after
                if redacted and not failed:
                    self.met.add("a token of before the deletion refused")
                self.met.add("not opened: no_answer")
            case _:
                raise AssertionError((answer.status_code, answer.text))

    def _check_owner(
        self, model: _Shop, answer: httpx2.Response, after: LockedConnection
    ) -> None:
        """At the first opening the merchant staff named last, or a new one; that one
        for good."""
        if model.owner is None:
            if model.link is None:
                assert after.merchant_id not in self.merchants, "another's merchant"
                self.merchants.add(after.merchant_id)
            else:
                assert after.merchant_id == model.link, (after, model)
                self.met.add("a linked shop opened")
            model.owner = after.merchant_id
        assert answer.json() == {"merchant": merchant_public_id(model.owner)}

    async def _answered(self) -> None:
        """The platform answered a call of ours, and our code has not heard it."""
        during = self.during
        if during is None:
            return
        if during.after > 0:
            self.during = dataclasses.replace(during, after=during.after - 1)
            return
        self.during = None
        installed = self.shops[during.shop].installed
        match during.what:
            case "nothing":
                return
            case "the worker runs":
                pass
            case "removed":
                if installed:
                    await self._uninstall(during.shop, "once")
                    self.met.add(f"removed during {during.call}")
            case "removed quietly":
                if installed:
                    await self._uninstall(during.shop, "held")
                    self.met.add(f"removed during {during.call}")
            case "removed for good":
                if installed:
                    await self._uninstall(during.shop, "once")
                    await self._redact(during.shop, "once")
                    self.met.add("asked for its deletion during a call")
            case "installed anew":
                if installed:
                    await self._uninstall(during.shop, "once")
                    await self._install(during.shop)
        await self._another_worker_runs()

    async def _another_worker_runs(self) -> None:
        """Until all it can take is done: what the caller holds is busy."""
        async with await connect(TEST_URL) as other:
            for _ in range(100):
                results = await drain_once(
                    other, self.wired.http, ENV, KEYS, self.clock[0], self.rng
                )
                ran = False
                for result in results:
                    assert not isinstance(result, Failed), result
                    ran = ran or isinstance(result, Ran)
                    if result == Skipped("busy"):
                        self.met.add("a renewal waited for an opening")
                if not ran:
                    return
        raise AssertionError("the other worker never came to an end")

    async def _deliver(self, candidate: Candidate) -> None:
        result = await run_one(
            self.worker, self.wired.http, ENV, KEYS, candidate, self.clock[0], self.rng
        )
        assert not isinstance(result, Failed), result

    async def _catch_up(self) -> None:
        await catch_up(self.worker, self.wired.http, self.clock[0], self.rng)
        await self._check_told()

    def _due(self, among: tuple[ConsumerName, ...]) -> list[Candidate]:
        due: list[Candidate] = []
        for candidate in self.run(find_candidates(self.worker, self.clock[0], 50)):
            if candidate.consumer in among:
                due.append(candidate)
        return due

    async def _shop_of(self, candidate: Candidate) -> ShopDomain:
        shop = await maybe_value(
            self.worker,
            "SELECT shop_domain FROM shop_connection WHERE id = %(id)s",
            {"id": candidate.aggregate_id},
            str,
        )
        assert shop is not None, candidate
        return ShopDomain(shop)

    async def _webhooks_wait(self) -> bool:
        for shop in SHOPS:
            if await webhooks_waiting(self.worker, shop) > 0:
                return True
        return False

    async def _faults_waiting(self) -> int:
        return await one_value(
            self.worker, "SELECT count(*) FROM fake_vendor.shop_fake_fault", {}, int
        )

    async def _failures(self) -> int:
        """Grows with every fault met and every connection refused. Nothing scripts
        one while a call runs."""
        return -(await self._faults_waiting()) - self.wired.network.refuse_next

    async def _losses(self) -> int:
        waiting = await one_value(
            self.worker,
            "SELECT count(*) FROM fake_vendor.shop_fake_fault"
            " WHERE fault = 'timeout_after_work'",
            {},
            int,
        )
        return self.timeouts_scripted - waiting + self.crashes_after_answer

    async def _reached(self) -> set[str]:
        reached = self.met | await reach.facts_sent(self.worker)
        for connection in await connections(self.worker):
            states = await history(self.worker, connection.id)
            if NEEDS_RECONNECT in states:
                reached.add("needs_reconnect")
            if UNINSTALLED in states:
                reached.add("uninstalled")
            if states.count(CONNECTED) > 1:
                reached.add("connected again")
        ends = await check_redactions(self.worker, self.install_asked, all_ended=True)
        if RedactionEnd.STILL_INSTALLED in ends:
            reached.add("asked long ago, and still installed")
        return reached & set(MILESTONES)

    # --- the drain -------------------------------------------------------

    async def _faults_off(self) -> None:
        async with transaction(self.worker):
            await self.worker.execute(
                """
                WITH faults AS (
                  SELECT seq FROM fake_vendor.shop_fake_fault ORDER BY seq FOR UPDATE
                )
                DELETE FROM fake_vendor.shop_fake_fault f
                USING faults WHERE f.seq = faults.seq
                """
            )
        # Those that went were never met.
        self.timeouts_scripted = self.losses_seen - self.crashes_after_answer
        self.wired.network.refuse_next = 0

    async def _time_passes(self) -> None:
        """Three hours and more, so that every token in force was given in them."""
        for _ in range(20):
            self.clock[0] += timedelta(minutes=10)
            await self._catch_up()
        assert await unhandled_but_renewals(self.worker) == 0

    async def _drain_and_check(self) -> None:
        await self._faults_off()
        await self._release()
        renewed = await self._numbers()
        await self._time_passes()
        await self._check_now()
        for shop, number in (await self._numbers()).items():
            if number > renewed.get(shop, number):
                self.met.add("a token renewed")
        for shop in self._installed():
            await self._open(shop, await session_token(self.world, shop))
        await self._time_passes()
        await self._check_now()
        for shop, model in self.shops.items():
            connection = await self._connection(shop)
            if not model.installed:
                assert connection is None or connection.state == UNINSTALLED
                continue
            assert connection is not None
            assert connection.state == CONNECTED, connection
            assert connection.access is not None
            assert connection.access.ends_at > self.clock[0], connection
            assert await token_works(self.world, connection)
        await check_moments(self.worker, RUN_START, self.clock[0])
        if replay.tracing():
            replay.write_table_digests(await table_digests_async(self.worker))

    async def _numbers(self) -> dict[ShopDomain, int]:
        numbers: dict[ShopDomain, int] = {}
        for connection in await connections(self.worker):
            numbers[connection.shop_domain] = connection.access_number
        return numbers


def test_a_shop_is_connected_while_it_has_our_app_through_crashes_and_lost_answers(
    migrated_test_database: str,
    hypothesis_profile: Profile,
) -> None:
    TALLY.clear()
    machine_settings = settings(deadline=None)

    def one_round(each: rounds.Round) -> None:
        replay.run_machine(ConnectingFlow, machine_settings, each=each)

    rounds.run(
        "connecting-flow",
        MILESTONES,
        TALLY,
        one_round,
        examples=examples(hypothesis_profile, 30),
        reach_dir=reach.REACH_DIR,
    )
