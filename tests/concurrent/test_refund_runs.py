"""Refunds under real concurrency (docs/design-refunds.md §11, docs/design-
architecture.md §10, layer 3): what the serial refund-flow cannot show, such as two
refunds of one order's last unit, a try's answer beside its own event, a settled
line beside the news it waits for, or a credit note beside the invoice.

A run starts with two paid orders of two units a line, their invoices still to be
issued, and beside one of them, maybe, a capture the PSP made after an attempt had
ended. A unit of each is asked back, and those refunds, the invoices and the second
capture's refund wait for the tasks. Then up to eight workers, a monitor, the driver
and two people start on that at once.

The people ask units back through the merchant's API, mostly of the same order, at
times with the key and body the other one just sent; and try stuck refunds again on
the staff page, after a look at the PSP, some turns after they read it. The driver
is the PSP and its network: a pending refund ends or money comes back, a call fails
or is held and arrives later, the events are sent again, a settlement is cut and
read; the next worker to call out dies; a local step crashes, or a due or handled
fact is met beside the workers; the clock moves.

The monitor checks the rules of payment_checks.py and refund_checks.py, one snapshot
at a time. Then the serial fuzzer's drain, by one worker, and its drained checks. No
delivery and no request raises: a double that only a key refuses shows as a failed
one.
"""

import asyncio
import random
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta

import httpx2
import psycopg
from fuzz_check import parallel_run, postgresql_scheduler, rounds, scheduler
from hypothesis import Phase, given, settings, strategies
from postgresql_kit.connection import transaction
from postgresql_kit.rows import fetch_all, has_row

from mor.db.connect import Connection, connect
from mor.dev_vendors.psp import RECONCILIATION_DELAY
from mor.ids import OrderId, RefundId
from mor.merchants.records import KeyEnv
from mor.merchants.store import create_api_key
from mor.messaging.guard import DuplicateGuard
from mor.messaging.routing import ConsumerName
from mor.orders.store import lock_order
from mor.psp.port import CaptureMode, SettlementMode, StatusMode
from mor.public_ids import order_public_id, refund_public_id
from mor.refunds.records import RefundReason
from mor.refunds.requests import RefundMade, RefundUnits, request_refund
from mor.settlement.fetch import start_settlement_reading
from tests.budget import Profile, examples
from tests.concurrent.actions import (
    a_due_fact_is_met_twice,
    a_fact_is_met_again,
    a_local_step_crashes,
)
from tests.concurrent.run import (
    Run,
    answered,
    drain,
    idle,
    move_clock,
    new_run,
    open_ours,
    run_concurrently,
    stream,
    until_people_left,
)
from tests.flow import reach
from tests.flow.payment_checks import (
    check_drained,
    check_every_action,
    check_every_moment,
    check_settlement_drained,
)
from tests.flow.refund_actions import (
    PRICES,
    PUSHES,
    REFUND_FAULTS,
    REFUND_LOCAL_STEPS,
    Kind,
    Refunding,
    StuckRefund,
    a_held_call_arrives,
    books_but,
    cut,
    drain_refunds,
    end_refund,
    refunds_there,
    script_fault,
    send_events_again,
    stuck_refunds,
    take_payment,
)
from tests.flow.refund_checks import (
    check_refunds,
    check_refunds_drained,
    refunds_reached,
)
from tests.flow.settlement_checks import lines_waiting
from tests.helpers import TEST_URL, empty_tables, wire
from tests.payments.support import ACTOR, Wiring, make_shop
from tests.run_clock import RUN_START, check_moments


LEAST_ACTIONS = 12
MOST_ACTIONS = 26
LEAST_VISITS = 4
MOST_VISITS = 9
# The seeds the replay test runs twice; at least one pauses a task at a lock.
REPLAYED = (0, 1)
# How often a person or the driver looks for something to do before leaving it.
LOOKS = 6
# How many turns pass between the page and the form.
READING_TURNS = (0, 1, 1, 8)
SAME_SITE = {"origin": "http://mor"}
# What the start leaves for the tasks to meet all at once.
WITHHELD = (
    ConsumerName.INVOICE_ISSUE,
    ConsumerName.REFUND_SECOND_CAPTURE,
    ConsumerName.PSP_REFUND_CREATE,
    ConsumerName.CREDIT_NOTE_ISSUE,
)
# The driver's, the likelier the more often it is listed.
ACTIONS = (
    "a pending refund ends",
    "a pending refund ends",
    "a pending refund ends",
    "money comes back",
    "money comes back",
    "money comes back",
    "a refund's call goes wrong",
    "a refund's call goes wrong",
    "a refund's call is held",
    "a refund's call is held",
    "a held call arrives",
    "a held call arrives",
    "the psp sends everything again",
    "the psp cuts a settlement",
    "the psp cuts a settlement",
    "the clock passes the interval",
    "the clock passes the interval",
    "the clock moves",
    "the clock moves",
    "a worker dies at its call",
    "a local step crashes",
    "a fact met again",
    "a due fact met twice",
    "a due fact met twice",
)
# A person's.
VISITS = (
    "asks units back",
    "asks units back",
    "sends the other's request again",
    "tries again",
    "tries again",
    "tries again",
)
MILESTONES = (
    "an order refunded in parts",
    "a second capture refunded",
    "a try's money came back",
    "a later try paid",
    "a try paid after its answer was lost",
    "a refund's fee booked",
    "a returned refund's line booked",
    "asked at the same time as the other",
    "refused: more_than_left",
    "a request sent twice made one refund",
    "a person tried again",
    "tried again meanwhile by the other",
    "a late call arrived",
    "a refund's line waited",
    "a due fact met twice",
    "a second capture met twice",
    "a worker died at its call",
    "a task paused at a lock",
)


@dataclass(frozen=True)
class RefundRun:
    steps: list[str]
    reached: set[str]


@dataclass(frozen=True, kw_only=True)
class _Request:
    """What a merchant sent, and under which key."""

    key: str
    order_id: OrderId
    line: int
    quantity: int
    reason: str


@dataclass(kw_only=True)
class _Refunds:
    """One run: what its tasks share."""

    run: Run
    world: Refunding
    rng: random.Random  # the driver's picks
    auth: dict[str, str]
    orders: list[OrderId]
    lines: int  # of each order
    sent: list[_Request]
    asking: int  # people whose request is on its way
    answers: dict[str, str]  # the refund each key made
    looked_at: RefundId | None  # by whoever tried last
    met: set[str]


# --- the driver -----------------------------------------------------------------


async def _one_there(state: _Refunds, status: str) -> None:
    """A refund that stands so at the PSP is ended there, looked for again whenever
    there is news."""
    for _ in range(LOOKS):
        async with await open_ours(state.run) as conn:
            found = await refunds_there(conn, status)
        if found:
            outcome = "failed"
            if status == "pending":
                outcome = state.rng.choice(("succeeded", "succeeded", "failed"))
            await end_refund(
                state.world,
                state.rng.choice(found),
                outcome,
                state.rng.choice(PUSHES),
            )
            return
        await idle(state.run)


async def _act(state: _Refunds, action: str) -> None:
    rng = state.rng
    world = state.world
    match action:
        case "a pending refund ends":
            await _one_there(state, "pending")
        case "money comes back":
            await _one_there(state, "succeeded")
        case "a refund's call goes wrong":
            await script_fault(world, "refund", rng.choice(REFUND_FAULTS))
        case "a refund's call is held":
            world.network.hold_next_refund = True
        case "a held call arrives":
            if world.network.held:
                async with await open_ours(state.run) as conn:
                    await a_held_call_arrives(conn, world)
                state.met.add("a late call arrived")
        case "the psp sends everything again":
            await send_events_again(world, everything=True)
        case "the psp cuts a settlement":
            await cut(world)
        case "the clock passes the interval":
            move_clock(state.run, world.shop.account.settlement_interval)
        case "the clock moves":
            move_clock(state.run, timedelta(seconds=rng.randint(60, 600)))
        case "a worker dies at its call":
            world.network.crash_next = rng.choice(("before_send", "after_answer"))
        case "a local step crashes":
            await a_local_step_crashes(state.run, rng, REFUND_LOCAL_STEPS)
        case "a fact met again":
            await a_fact_is_met_again(state.run, rng, REFUND_LOCAL_STEPS)
        case "a due fact met twice":
            if await a_due_fact_is_met_twice(
                state.run, rng, rng.choice(REFUND_LOCAL_STEPS)
            ):
                state.met.add("a due fact met twice")
        case _:
            raise AssertionError(f"unknown action {action!r}")


async def _drive(state: _Refunds, actions: Sequence[str]) -> None:
    """First a second capture beside the worker that hears of it, which is due only
    now."""
    if await a_due_fact_is_met_twice(
        state.run, state.rng, ConsumerName.REFUND_SECOND_CAPTURE
    ):
        state.met.add("a second capture met twice")
    for action in actions:
        await postgresql_scheduler.gate(state.run.schedule, f"turn: {action}")
        await _act(state, action)
    await until_people_left(state.run)
    state.world.network.crash_next = None
    await drain(state.run, 3)


# --- the people -----------------------------------------------------------------


async def _reads(state: _Refunds, rng: random.Random) -> None:
    for _ in range(rng.choice(READING_TURNS)):
        await postgresql_scheduler.gate(state.run.schedule, "turn: reads the page")


async def _send(state: _Refunds, request: _Request) -> None:
    """A key makes one refund, whoever sends it and however often. A refused request
    leaves its key free."""
    if state.asking > 0:
        state.met.add("asked at the same time as the other")
    state.asking += 1
    response = await state.world.control.post(
        "http://mor/v1/refunds",
        json={
            "order_id": order_public_id(request.order_id),
            "reason": request.reason,
            "lines": [{"line": request.line, "quantity": request.quantity}],
        },
        headers={**state.auth, "idempotency-key": request.key},
    )
    state.asking -= 1
    body = response.json()
    if response.status_code == 201:
        made = str(body["id"])
        if request.key in state.answers:
            state.met.add("a request sent twice made one refund")
        assert state.answers.setdefault(request.key, made) == made, request
        return
    assert response.status_code in (409, 422), response.text
    assert request.key not in state.answers, (request, response.text)
    code = str(body["error"]["code"])
    assert code in ("more_than_left", "whole_only"), response.text
    state.met.add(f"refused: {code}")


async def _asks(state: _Refunds, rng: random.Random) -> None:
    """Mostly of the order the last request was about: its last units are asked for
    by two at once."""
    order_id = rng.choice(state.orders)
    if state.sent and rng.randrange(3) != 0:
        order_id = state.sent[-1].order_id
    request = _Request(
        key=f"k-{len(state.sent)}",
        order_id=order_id,
        line=rng.randrange(state.lines),
        quantity=rng.choice((1, 1, 2)),
        reason=rng.choice(("withdrawal", "defective", "not_as_described")),
    )
    state.sent.append(request)
    await _send(state, request)


async def _found_stuck(state: _Refunds, rng: random.Random) -> StuckRefund | None:
    """One the PSP shows nothing of, mostly that the other person just looked at."""
    for _ in range(LOOKS):
        async with await open_ours(state.run) as conn:
            found = await stuck_refunds(conn)
        free = [stuck for stuck in found if stuck.standing == 0]
        if free:
            same = [stuck for stuck in free if stuck.id == state.looked_at]
            return rng.choice(same or free)
        await idle(state.run)
    return None


async def _tries_again(state: _Refunds, rng: random.Random) -> None:
    stuck = await _found_stuck(state, rng)
    if stuck is None:
        return
    state.looked_at = stuck.id
    await _reads(state, rng)
    sent = await state.world.control.post(
        f"http://mor/staff/refunds/{refund_public_id(stuck.id)}/again",
        data={"seen": str(stuck.tries)},
        headers=SAME_SITE,
    )
    assert sent.status_code == 303, sent.text
    if "not+tried+again" in sent.headers["location"]:
        state.met.add("tried again meanwhile by the other")
        return
    state.met.add("a person tried again")
    async with await open_ours(state.run) as conn:
        assert await has_row(
            conn,
            "SELECT 1 FROM refund_request"
            " WHERE refund_id = %(refund)s AND number = %(number)s",
            {"refund": stuck.id, "number": stuck.tries + 1},
        ), stuck


async def _visit(state: _Refunds, rng: random.Random) -> None:
    for visit in rng.choices(VISITS, k=rng.randint(LEAST_VISITS, MOST_VISITS)):
        await postgresql_scheduler.gate(state.run.schedule, f"turn: {visit}")
        match visit:
            case "asks units back":
                await _asks(state, rng)
            case "sends the other's request again":
                if state.sent:
                    await _send(state, state.sent[-1])
            case "tries again":
                await _tries_again(state, rng)
            case _:
                raise AssertionError(f"unknown visit {visit!r}")


# --- the run --------------------------------------------------------------------


@dataclass(frozen=True)
class _OrderId:
    id: OrderId


async def _start(
    state: _Refunds, kinds: Sequence[Kind], *, waits_for_refund: bool
) -> None:
    """Before the tasks start; see the module's docstring."""
    world = state.world
    rng = state.rng
    async with await open_ours(state.run) as conn:
        for kind in kinds:
            price = rng.choice(PRICES)
            await take_payment(conn, world, kind, price, state.lines, "card")
        await books_but(conn, world, WITHHELD)
        async with transaction(conn):
            await start_settlement_reading(
                conn, world.shop.account.id, ACTOR, world.clock[0], world.rng
            )
        found = await fetch_all(conn, "SELECT id FROM order_ ORDER BY id", {}, _OrderId)
        for row in found:
            state.orders.append(row.id)
            async with transaction(conn):
                order = await lock_order(conn, row.id)
                assert order is not None
                made = await request_refund(
                    conn,
                    order,
                    RefundReason.WITHDRAWAL,
                    [RefundUnits(0, 1)],
                    ACTOR,
                    world.clock[0],
                    world.rng,
                )
                assert isinstance(made, RefundMade), made
        if waits_for_refund:
            # Let the first refund reach the PSP, succeed there with a lost
            # webhook, and enter a settlement cut so its line waits for news.
            await books_but(
                conn,
                world,
                (
                    ConsumerName.INVOICE_ISSUE,
                    ConsumerName.REFUND_SECOND_CAPTURE,
                    ConsumerName.CREDIT_NOTE_ISSUE,
                    ConsumerName.PSP_INBOX_DECODE,
                    ConsumerName.REFUND_EVENT_APPLY,
                    ConsumerName.SETTLEMENT_LINE_BOOK,
                ),
            )
            pending = await refunds_there(conn, "pending")
            if pending:
                await end_refund(world, pending[0], "succeeded", "bad_signature")
                await cut(world)
                move_clock(
                    state.run,
                    world.shop.account.settlement_interval + RECONCILIATION_DELAY,
                )


async def _every_moment(state: _Refunds, conn: Connection) -> None:
    await check_every_moment(conn)
    await check_refunds(conn, state.world.late)
    if await lines_waiting(conn):  # a moment, seen only while it lasts
        state.met.add("a refund's line waited")


async def _drain_and_check(state: _Refunds, seed: int) -> None:
    """By one worker, on connections of its own: the schedule is over."""
    clock = state.run.clock
    ids = parallel_run.seeded(seed, "drain")
    wired = wire(TEST_URL, lambda: clock[0], lambda: ids)
    wired.network.held.extend(state.world.network.held)
    world = Refunding(
        http=wired.http,
        control=wired.control,
        network=wired.network,
        clock=clock,
        rng=ids,
        shop=state.world.shop,
        keyed=state.world.keyed,
        late=state.world.late,
    )
    try:
        async with await connect(TEST_URL) as conn:
            await drain_refunds(conn, world)
            await check_every_action(conn)
            await check_refunds(conn, world.late)
            await check_drained(conn)
            await check_refunds_drained(conn, world.late)
            await check_settlement_drained(conn)
            await check_moments(conn, RUN_START, clock[0])
    finally:
        await wired.http.aclose()
        await wired.control.aclose()


async def _reached(state: _Refunds) -> set[str]:
    async with await connect(TEST_URL) as conn:
        reached = await refunds_reached(conn)
    if postgresql_scheduler.waited_at_a_lock(state.run.schedule["core"]["steps"]):
        reached.add("a task paused at a lock")
    if state.run.crashes:
        reached.add("a worker died at its call")
    return (reached | state.met) & set(MILESTONES)


async def _one_run(seed: int) -> RefundRun:
    """The seed decides every step: the wiring, the start, what each task picks, the
    turns and the ids."""
    rng = parallel_run.seeded(seed, "picks")
    actions = rng.choices(ACTIONS, k=rng.randint(LEAST_ACTIONS, MOST_ACTIONS))
    await empty_tables(TEST_URL)
    clock = [RUN_START]
    run = new_run(TEST_URL, clock, seed, people=True)
    wired = wire(
        TEST_URL,
        lambda: clock[0],
        lambda: stream(run),
        open_connection=run.open_connection,
        open_at_fakes=run.open_at_fakes,
        answered=lambda: answered(run),
    )
    ids = stream(run)
    waits_for_refund = rng.randrange(4) == 0
    guard = rng.choice((DuplicateGuard.VENDOR_CONSTRAINT, DuplicateGuard.NONE))
    status_mode = (
        rng.choice((StatusMode.PUSH_FAT, StatusMode.PUSH_THIN))
        if waits_for_refund
        else rng.choice(tuple(StatusMode))
    )
    kinds: tuple[Kind, ...] = ("ordered", "ordered")
    # A polled account never hears of a capture after its attempt's end.
    if status_mode != StatusMode.POLL and rng.randrange(2) == 0:
        # Last, as taking a payment runs all that is due from the one before.
        kinds = ("ordered", "taken twice")
    try:
        shop = await make_shop(
            TEST_URL,
            wired.control,
            Wiring(
                status_mode=status_mode,
                capture_mode=CaptureMode.SALE,
                guard=guard,
                settlement_mode=rng.choice(tuple(SettlementMode)),
                refunds="pending"
                if waits_for_refund
                else rng.choice(("at_once", "pending")),
            ),
            ids,
        )
        async with await connect(TEST_URL) as conn, transaction(conn):
            key = await create_api_key(
                conn, shop.merchant_id, KeyEnv.TEST, clock[0], ids
            )
        state = _Refunds(
            run=run,
            world=Refunding(
                http=wired.http,
                control=wired.control,
                network=wired.network,
                clock=clock,
                rng=ids,
                shop=shop,
                keyed=guard == DuplicateGuard.VENDOR_CONSTRAINT,
                late=set(),
            ),
            rng=rng,
            auth={"authorization": f"Bearer {key.text}"},
            orders=[],
            lines=rng.choice((1, 1, 2)),
            sent=[],
            asking=0,
            answers={},
            looked_at=None,
            met=set(),
        )
        await _start(state, kinds, waits_for_refund=waits_for_refund)

        async def every_moment(conn: Connection) -> None:
            await _every_moment(state, conn)

        async def drive() -> None:
            await _drive(state, actions)

        async def visit(picks: random.Random) -> None:
            await _visit(state, picks)

        await run_concurrently(run, wired.http, every_moment, drive, visit)
        await _drain_and_check(state, seed)
        return RefundRun(run.schedule["core"]["steps"], await _reached(state))
    except (
        AssertionError,
        psycopg.Error,
        httpx2.HTTPError,
        scheduler.Finding,
    ) as error:
        error.add_note(parallel_run.last_steps(run.schedule["core"]["steps"]))
        raise
    finally:
        await wired.http.aclose()
        await wired.control.aclose()


def test_refunds_run_concurrently_and_each_buyer_is_paid_once(
    migrated_test_database: str,
    hypothesis_profile: Profile,
) -> None:
    tally: Counter[str] = Counter()

    def one_round(each: rounds.Round) -> None:
        # The seed is the only draw, and nothing shrinks: see
        # `test_shipment_runs.py`. A failing seed goes into `@example`.
        @rounds.seeded(each)
        @settings(
            max_examples=each.examples,
            phases=[Phase.explicit, Phase.reuse, Phase.generate],
        )
        @given(seed=strategies.integers(0, 2**32 - 1))
        def fuzz(seed: int) -> None:
            ended = asyncio.run(_one_run(seed))
            reach.record(tally, ended.reached)

        fuzz()

    rounds.run(
        "refund-runs",
        MILESTONES,
        tally,
        one_round,
        examples=examples(hypothesis_profile, 20),
        reach_dir=reach.REACH_DIR,
    )


def test_a_refund_run_replays_the_same_steps_twice(
    migrated_test_database: str,
) -> None:
    """The same seed again, each run emptied before it."""
    paused = 0
    for seed in REPLAYED:
        first = asyncio.run(_one_run(seed))
        assert asyncio.run(_one_run(seed)) == first
        if "a task paused at a lock" in first.reached:
            paused += 1
    assert paused > 0, "no run paused a task"
