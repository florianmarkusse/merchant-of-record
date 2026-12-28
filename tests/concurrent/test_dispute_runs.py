"""Disputes under real concurrency (docs/design-disputes.md §5, docs/design-
architecture.md §10, layer 3): what the serial dispute-flow cannot show, such as units
refunded as their dispute opens, a loss won back as a person decides who bears it, or
two people answering at once.

A run starts from two paid orders with their labels, beside a bigger payment that keeps
the PSP paying out, and with one of the scenes where people and steps that must not both
win meet over the first one's dispute. What is due then is left for the tasks, and the
two people begin with what the scene has them do. Then up to eight workers, a monitor,
the driver and the two people go on together.

The people answer disputes and decide who bears them on the staff pages, by the number
the page showed some turns before; send us statements and ask units back through the
merchant's API; try refunds again and cancel orders. The driver is the bank, the PSP and
the clock: it opens disputes and goes on with them, once or twice, or with a notice our
webhook refuses; cuts settlements; a call fails, or a worker dies at it; a local step
crashes, or a due or handled fact is met beside the workers.

The monitor checks the rules of payment_checks.py, refund_checks.py and
dispute_checks.py, one snapshot at a time, and that no refund started between two of
them beside a dispute open in both. Then the serial fuzzer's drain, by one worker, and
its drained checks. No delivery and no request raises: a double that only a key refuses
shows as a failed one.
"""

import asyncio
import random
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Literal

import httpx2
import psycopg
from fuzz_check import parallel_run, postgresql_scheduler, rounds, scheduler
from hypothesis import Phase, given, settings, strategies
from postgresql_kit.connection import transaction
from postgresql_kit.rows import fetch_all

from mor.carriers.records import CarrierTrackingMode
from mor.db.connect import Connection, connect
from mor.disputes.polling import start_dispute_listing
from mor.disputes.records import DisputeBearer, DisputeCause
from mor.ids import OrderId, RefundId
from mor.messaging.guard import DuplicateGuard
from mor.messaging.routing import ConsumerName
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.psp.port import CaptureMode, SettlementMode, StatusMode
from mor.public_ids import dispute_public_id, order_public_id, refund_public_id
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
from tests.flow import cancel_actions, reach
from tests.flow.dispute_actions import (
    ANSWER_FAULTS,
    DEBITS,
    DISPUTE_LOCAL_STEPS,
    REASONS,
    STAGES,
    DisputeRow,
    Outcome,
    bank_moves,
    disputable,
    disputes_there,
    drain_disputes,
    explanation_of,
    next_outcomes,
    open_dispute,
    our_disputes,
    to_answer,
    to_decide,
)
from tests.flow.dispute_checks import (
    BEGINNING,
    Moment,
    check_disputes,
    check_disputes_drained,
    check_no_refund_started_beside_a_dispute,
    disputes_reached,
    moment_now,
)
from tests.flow.payment_checks import (
    check_drained,
    check_every_action,
    check_every_moment,
    check_settlement_drained,
)
from tests.flow.refund_actions import (
    PUSHES,
    Refunding,
    books_but,
    cut,
    end_refund,
    refunds_there,
    script_fault,
    send_events_again,
    stuck_refunds,
    take_payment,
)
from tests.flow.refund_checks import check_refunds, check_refunds_drained
from tests.flow.settlement_checks import lines_waiting
from tests.helpers import TEST_URL, empty_tables, wire
from tests.payments.support import (
    ACTOR,
    SGD_PRICE,
    Setup,
    Wiring,
    make_shop,
    merchant_auth,
    quoted_session,
)
from tests.run_clock import RUN_START, check_moments
from tests.shipments.support import make_carrier


LEAST_ACTIONS = 10
MOST_ACTIONS = 22
LEAST_VISITS = 3
MOST_VISITS = 7
CUSHION = Money(30_000, Currency.SGD)
# The seeds the replay test runs twice; at least one pauses a task at a lock.
REPLAYED = (0, 1)
# How often a person looks for something to do before leaving it.
LOOKS = 6
# How many turns pass between the page and the form.
READING_TURNS = (0, 1, 1, 8)
SAME_SITE = {"origin": "http://mor"}
# How the first order's dispute stands as the tasks start, and who meets over it.
type Scene = Literal[
    "units are refunded as it opens",
    "it is answered by two at once",
    "it is decided on by two at once",
    "it is won as who bears it is decided",
    "its order is cancelled as it ends",
    "its line is read as its news comes",
    "it opens twice at once",
]
SCENES: tuple[Scene, ...] = (
    "units are refunded as it opens",
    "units are refunded as it opens",
    "units are refunded as it opens",
    "it is answered by two at once",
    "it is decided on by two at once",
    "it is won as who bears it is decided",
    "it is won as who bears it is decided",
    "it is won as who bears it is decided",
    "its order is cancelled as it ends",
    "its line is read as its news comes",
    "it opens twice at once",
)
# The driver's, the likelier the more often it is listed.
ACTIONS = (
    "a bank opens a dispute",
    "a bank goes on",
    "a bank goes on",
    "a bank goes on",
    "a refund ends",
    "a refund ends",
    "an answer goes wrong",
    "an answer goes wrong",
    "the psp sends everything again",
    "the psp cuts a settlement",
    "the clock passes the interval",
    "the clock passes the interval",
    "the clock moves",
    "a worker dies at its call",
    "a local step crashes",
    "a fact met again",
    "a due fact met twice",
    "a due fact met twice",
)
# A person's, after those of the scene.
type Visit = Literal[
    "answers",
    "decides",
    "asks units back",
    "tries a refund again",
    "cancels an order",
    "sends a statement",
]
VISITS: tuple[Visit, ...] = (
    "answers",
    "answers",
    "decides",
    "decides",
    "asks units back",
    "asks units back",
    "tries a refund again",
    "cancels an order",
    "sends a statement",
)
MILESTONES = (
    "a dispute won",
    "a dispute lost",
    "a dispute accepted",
    "borne by the merchant",
    "a decision taken back by a win",
    "a dispute's line booked",
    "an answer whose reply was lost",
    "a cancelled order refunded after a dispute",
    "together: units are refunded as it opens",
    "units refunded before it opened",
    "units not refunded as it had opened",
    "together: it is answered by two at once",
    "the second answer came too late",
    "together: it is decided on by two at once",
    "the second decision came too late",
    "decided before it was won",
    "decided after it was won",
    "a dispute's line waited",
    "a due fact met twice",
    "a worker died at its call",
    "a task paused at a lock",
)


@dataclass(frozen=True)
class DisputeRun:
    steps: list[str]
    reached: set[str]


@dataclass(kw_only=True)
class _Seen:
    """What the monitor saw last, and which refunds were being tried again then."""

    moment: Moment
    trying: frozenset[RefundId]


@dataclass(kw_only=True)
class _Disputes:
    """One run: what its tasks share."""

    run: Run
    setup: Setup
    world: Refunding
    rng: random.Random  # the driver's picks
    auth: dict[str, str]
    orders: list[OrderId]
    scene: Scene
    keys: int  # sent to the merchant's API
    under_way: list[Visit]  # requests not answered yet
    trying: list[RefundId]  # by a person whose request is not answered yet
    seen: _Seen
    met: set[str]


# --- what the people ask ------------------------------------------------------------


# What the two people do first, and what they must meet over.
_FIRST: dict[Scene, tuple[Visit, ...]] = {
    "units are refunded as it opens": ("asks units back",),
    "it is answered by two at once": ("answers", "answers"),
    "it is decided on by two at once": ("decides", "decides"),
    "it is won as who bears it is decided": ("decides",),
    "its order is cancelled as it ends": (),
    "its line is read as its news comes": (),
    "it opens twice at once": (),
}


async def _reads(state: _Disputes, rng: random.Random) -> None:
    for _ in range(rng.choice(READING_TURNS)):
        await postgresql_scheduler.gate(state.run.schedule, "turn: reads the page")


async def _post(
    state: _Disputes,
    visit: Visit,
    url: str,
    *,
    form: dict[str, str] | None = None,
    body: object = None,
) -> httpx2.Response:
    """The answer, never an error of ours. Beside another alike, the two meet."""
    headers = SAME_SITE
    if form is None:
        state.keys += 1
        headers = {**state.auth, "idempotency-key": f"k-{state.keys}"}
    meeting = _FIRST[state.scene]
    if len(meeting) == 2 and visit in meeting and visit in state.under_way:
        state.met.add(f"together: {state.scene}")
    state.under_way.append(visit)
    answer = await state.world.control.post(
        f"http://mor{url}", data=form, json=body, headers=headers
    )
    state.under_way.remove(visit)
    assert answer.status_code < 500 and answer.status_code not in (400, 401, 403), (
        url,
        answer.text,
    )
    return answer


async def _staff_form(
    state: _Disputes, visit: Visit, row: DisputeRow, step: str, form: dict[str, str]
) -> str:
    """What the page then says."""
    answer = await _post(
        state, visit, f"/staff/disputes/{dispute_public_id(row.id)}/{step}", form=form
    )
    assert answer.status_code == 303, answer.text
    return httpx2.URL(answer.headers["location"]).params["note"]


async def _rows(state: _Disputes) -> list[DisputeRow]:
    async with await open_ours(state.run) as conn:
        return await our_disputes(conn)


async def _answers(state: _Disputes, rng: random.Random, first: bool) -> None:
    """`first`: with evidence, so that what arrives says whose it was."""
    for _ in range(LOOKS):
        rows = to_answer(await _rows(state))
        if rows:
            break
        await idle(state.run)
    else:
        return
    row = rows[0] if first else rng.choice(rows)
    number = row.answers + 1
    form = {"number": str(number)}
    step = "evidence"
    if not first and rng.randrange(3) == 0:
        step = "accept"
        form["sure"] = "yes"
    else:
        form["explanation"] = explanation_of(row.id, number)
    if not first:
        await _reads(state, rng)
    note = await _staff_form(state, "answers", row, step, form)
    if "meanwhile" in note:
        state.met.add("the second answer came too late")


async def _decides(state: _Disputes, rng: random.Random, first: bool) -> None:
    for _ in range(LOOKS):
        rows = to_decide(await _rows(state))
        if rows:
            break
        await idle(state.run)
    else:
        return
    row = rows[0] if first else rng.choice(rows)
    bearer = rng.choice(
        (DisputeBearer.MERCHANT, DisputeBearer.MERCHANT, DisputeBearer.OURS)
    )
    if first:
        bearer = DisputeBearer.MERCHANT
    if not first:
        await _reads(state, rng)
    note = await _staff_form(
        state,
        "decides",
        row,
        "decide",
        {
            "number": str(row.decisions + 1),
            "bearer": bearer.value,
            "cause": DisputeCause.NOT_AS_DESCRIBED.value,
        },
    )
    if "meanwhile" in note:
        state.met.add("the second decision came too late")
    if first and state.scene == "it is won as who bears it is decided":
        if note.startswith("decided"):
            state.met.add("decided before it was won")
        elif "nothing of it is lost" in note:
            state.met.add("decided after it was won")


async def _asks_units_back(state: _Disputes, rng: random.Random, first: bool) -> None:
    order_id = state.orders[0] if first else rng.choice(state.orders)
    if not first:
        await _reads(state, rng)
    opened = len(await _rows(state)) > 0
    answer = await _post(
        state,
        "asks units back",
        "/v1/refunds",
        body={
            "order_id": order_public_id(order_id),
            "reason": "withdrawal",
            "lines": [{"line": 0, "quantity": rng.choice((1, 1, 2))}],
        },
    )
    assert answer.status_code in (201, 409, 422), answer.text
    if not first or state.scene != "units are refunded as it opens" or opened:
        return
    state.met.add("together: units are refunded as it opens")
    if answer.status_code == 201:
        state.met.add("units refunded before it opened")
    else:
        state.met.add("units not refunded as it had opened")


async def _tries_again(state: _Disputes, rng: random.Random) -> None:
    async with await open_ours(state.run) as conn:
        found = [each for each in await stuck_refunds(conn) if each.standing == 0]
    if not found:
        return
    stuck = rng.choice(found)
    await _reads(state, rng)
    state.trying.append(stuck.id)
    answer = await _post(
        state,
        "tries a refund again",
        f"/staff/refunds/{refund_public_id(stuck.id)}/again",
        form={"seen": str(stuck.tries)},
    )
    state.trying.remove(stuck.id)
    assert answer.status_code == 303, answer.text


async def _cancels(state: _Disputes, rng: random.Random) -> None:
    order_id = rng.choice(state.orders)
    await _reads(state, rng)
    answer = await _post(
        state,
        "cancels an order",
        f"/v1/orders/{order_public_id(order_id)}/cancel",
        body={},
    )
    assert answer.status_code in (200, 202, 409), answer.text


async def _sends_a_statement(state: _Disputes, rng: random.Random) -> None:
    rows = await _rows(state)
    own = [row for row in rows if row.order_id is not None]
    if not own:
        return
    row = rng.choice(own)
    await _reads(state, rng)
    answer = await _post(
        state,
        "sends a statement",
        f"/v1/disputes/{dispute_public_id(row.id)}/statements",
        body={"text": "The buyer wrote to us that it arrived."},
    )
    assert answer.status_code in (201, 409, 422), answer.text


async def _visits(
    state: _Disputes, visit: Visit, rng: random.Random, first: bool
) -> None:
    match visit:
        case "answers":
            await _answers(state, rng, first)
        case "decides":
            await _decides(state, rng, first)
        case "asks units back":
            await _asks_units_back(state, rng, first)
        case "tries a refund again":
            await _tries_again(state, rng)
        case "cancels an order":
            await _cancels(state, rng)
        case "sends a statement":
            await _sends_a_statement(state, rng)


# --- the scenes -------------------------------------------------------------------


async def _open_first(conn: Connection, state: _Disputes) -> None:
    """Of the first order's whole payment."""
    disputed = (await disputable(conn))[0]
    assert await open_dispute(
        state.world,
        disputed.id,
        disputed.amount_minor,
        REASONS[0],
        "dispute",
        "with_notice",
        "once",
    )


async def _goes(conn: Connection, state: _Disputes, *outcomes: Outcome) -> None:
    theirs = (await disputes_there(conn))[0]
    for outcome in outcomes:
        assert await bank_moves(
            state.world, theirs.id, outcome, "with_notice", "once"
        ), (theirs, outcome)


async def _settled(conn: Connection, state: _Disputes) -> None:
    """All that moved, in a batch we read."""
    await take_payment(conn, state.world, "invoiced", CUSHION, 1, "card")
    await cut(state.world)
    for _ in range(2):  # an `api` account lists the lines a while later
        move_clock(state.run, state.world.shop.account.settlement_interval)
        await books_but(conn, state.world, ())


async def _set(conn: Connection, state: _Disputes) -> None:
    """The scene, up to where its people and steps meet. In half the runs its news is
    not decoded yet, so that the people come first at times."""
    world = state.world
    news: tuple[ConsumerName, ...] = (ConsumerName.DISPUTE_EVENT_APPLY,)
    if state.rng.randrange(2) == 0:
        news = (*news, ConsumerName.PSP_INBOX_DECODE)
    match state.scene:
        case "units are refunded as it opens" | "it opens twice at once":
            await _open_first(conn, state)
            if state.scene == "it opens twice at once":
                await send_events_again(world, everything=True)
            await books_but(conn, world, news)
        case "it is answered by two at once":
            await _open_first(conn, state)
            await books_but(conn, world, ())
        case "it is decided on by two at once" | "it is won as who bears it is decided":
            await _open_first(conn, state)
            await _goes(conn, state, "lost")
            await books_but(conn, world, ())
            await _settled(conn, state)
            if state.scene == "it is won as who bears it is decided":
                await _goes(conn, state, "won")
                await books_but(conn, world, news)
        case "its order is cancelled as it ends":
            await _open_first(conn, state)
            await books_but(conn, world, ())
            shipment = (await cancel_actions.not_asked(conn))[0]
            await cancel_actions.ask(
                conn, shipment.id, ACTOR, world.clock[0], world.rng
            )
            await _goes(conn, state, "won")
            await books_but(conn, world, (*news, ConsumerName.SHIPMENT_CANCEL_REFUND))
        case "its line is read as its news comes":
            await _open_first(conn, state)
            await take_payment(conn, world, "invoiced", CUSHION, 1, "card")
            await _goes(conn, state, "lost", "won")
            await cut(world)
            withheld = (*news, ConsumerName.SETTLEMENT_LINE_BOOK)
            for _ in range(2):
                move_clock(state.run, world.shop.account.settlement_interval)
                await books_but(conn, world, withheld)


# --- the driver ---------------------------------------------------------------------


async def _a_bank_opens(state: _Disputes) -> None:
    rng = state.rng
    async with await open_ours(state.run) as conn:
        found = await disputable(conn)
    if not found:
        return
    disputed = rng.choice(found)
    await open_dispute(
        state.world,
        disputed.id,
        rng.choice((disputed.room, max(1, disputed.room // 2))),
        rng.choice(REASONS),
        rng.choice(STAGES),
        rng.choice(DEBITS),
        rng.choice(PUSHES),
    )


async def _a_bank_goes_on(state: _Disputes) -> None:
    rng = state.rng
    async with await open_ours(state.run) as conn:
        movable = [each for each in await disputes_there(conn) if next_outcomes(each)]
    if not movable:
        return
    theirs = rng.choice(movable)
    await bank_moves(
        state.world,
        theirs.id,
        rng.choice(next_outcomes(theirs)),
        rng.choice(DEBITS),
        rng.choice(PUSHES),
    )


async def _a_refund_ends(state: _Disputes) -> None:
    async with await open_ours(state.run) as conn:
        pending = await refunds_there(conn, "pending")
    if pending:
        outcome = state.rng.choice(("succeeded", "failed"))
        await end_refund(state.world, state.rng.choice(pending), outcome, "once")


async def _act(state: _Disputes, action: str) -> None:
    rng = state.rng
    world = state.world
    match action:
        case "a bank opens a dispute":
            await _a_bank_opens(state)
        case "a bank goes on":
            await _a_bank_goes_on(state)
        case "a refund ends":
            await _a_refund_ends(state)
        case "an answer goes wrong":
            await script_fault(
                world, rng.choice(("evidence", "accept")), rng.choice(ANSWER_FAULTS)
            )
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
            await a_local_step_crashes(state.run, rng, DISPUTE_LOCAL_STEPS)
        case "a fact met again":
            await a_fact_is_met_again(state.run, rng, DISPUTE_LOCAL_STEPS)
        case "a due fact met twice":
            if await a_due_fact_is_met_twice(
                state.run, rng, rng.choice(DISPUTE_LOCAL_STEPS)
            ):
                state.met.add("a due fact met twice")
        case _:
            raise AssertionError(f"unknown action {action!r}")


async def _drive(state: _Disputes, actions: Sequence[str]) -> None:
    for action in actions:
        await postgresql_scheduler.gate(state.run.schedule, f"turn: {action}")
        await _act(state, action)
    await until_people_left(state.run)
    state.world.network.crash_next = None
    await drain(state.run, 3)


# --- the run --------------------------------------------------------------------


@dataclass(frozen=True)
class _OrderId:
    id: OrderId


async def _start(state: _Disputes) -> None:
    """Before the tasks start; see the module's docstring."""
    world = state.world
    async with await open_ours(state.run) as conn:
        for _ in range(2):
            await take_payment(conn, world, "invoiced", SGD_PRICE, 1, "card")
        found = await fetch_all(conn, "SELECT id FROM order_ ORDER BY id", {}, _OrderId)
        for row in found:
            state.orders.append(row.id)
        await take_payment(conn, world, "invoiced", CUSHION, 1, "card")
        async with transaction(conn):
            account_id = world.shop.account.id
            now = world.clock[0]
            await start_settlement_reading(conn, account_id, ACTOR, now, world.rng)
            await start_dispute_listing(conn, account_id, ACTOR, now, world.rng)
        await _set(conn, state)


async def _every_moment(state: _Disputes, conn: Connection) -> None:
    trying = frozenset(state.trying)
    await check_every_moment(conn)  # its first read fixes the snapshot
    await check_refunds(conn, ())
    await check_disputes(conn, state.world.network.arrived, state.world.keyed)
    now = await moment_now(conn)
    await check_no_refund_started_beside_a_dispute(
        conn, state.seen.moment, now, state.seen.trying
    )
    state.seen = _Seen(moment=now, trying=trying | frozenset(state.trying))
    if await lines_waiting(conn):  # a moment, seen only while it lasts
        state.met.add("a dispute's line waited")


async def _drain_and_check(state: _Disputes, seed: int) -> None:
    """By one worker, on connections of its own: the schedule is over."""
    clock = state.run.clock
    ids = parallel_run.seeded(seed, "drain")
    wired = wire(TEST_URL, lambda: clock[0], lambda: ids)
    wired.network.arrived.update(state.world.network.arrived)
    world = Refunding(
        http=wired.http,
        control=wired.control,
        network=wired.network,
        clock=clock,
        rng=ids,
        shop=state.world.shop,
        keyed=state.world.keyed,
        late=set(),
    )
    try:
        async with await connect(TEST_URL) as conn:
            await drain_disputes(conn, world)
            await check_every_action(conn)
            await check_refunds(conn, ())
            await check_disputes(conn, wired.network.arrived, world.keyed)
            await check_drained(conn)
            await check_refunds_drained(conn, ())
            await check_settlement_drained(conn)
            await check_disputes_drained(conn)
            await check_moments(conn, RUN_START, clock[0])
    finally:
        await wired.http.aclose()
        await wired.control.aclose()


async def _reached(state: _Disputes) -> set[str]:
    async with await connect(TEST_URL) as conn:
        reached = await disputes_reached(conn)
    if postgresql_scheduler.waited_at_a_lock(state.run.schedule["core"]["steps"]):
        reached.add("a task paused at a lock")
    if state.run.crashes:
        reached.add("a worker died at its call")
    return (reached | state.met) & set(MILESTONES)


async def _one_run(seed: int) -> DisputeRun:
    """The seed decides every step: the wiring, the scene, what each task picks, the
    turns and the ids."""
    rng = parallel_run.seeded(seed, "picks")
    actions = rng.choices(ACTIONS, k=rng.randint(LEAST_ACTIONS, MOST_ACTIONS))
    scene = rng.choice(SCENES)
    guard = rng.choice((DuplicateGuard.VENDOR_CONSTRAINT, DuplicateGuard.NONE))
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
    try:
        shop = await make_shop(
            TEST_URL,
            wired.control,
            Wiring(
                # A polled account hears of what a scene has only an interval later.
                status_mode=rng.choice((StatusMode.PUSH_FAT, StatusMode.PUSH_THIN)),
                capture_mode=CaptureMode.SALE,
                guard=guard,
                settlement_mode=rng.choice(tuple(SettlementMode)),
                refunds=rng.choice(("at_once", "pending")),
            ),
            ids,
        )
        quoted = await quoted_session(
            TEST_URL, shop.merchant_id, SGD_PRICE, ids, clock[0]
        )
        setup = Setup(
            url=TEST_URL,
            wired=wired,
            clock=clock,
            shop=shop,
            session_id=quoted.session_id,
            option=quoted.option,
            rng=ids,
        )
        await make_carrier(setup, CarrierTrackingMode.PUSH_FAT)
        state = _Disputes(
            run=run,
            setup=setup,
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
            auth=await merchant_auth(setup),
            orders=[],
            scene=scene,
            keys=0,
            under_way=[],
            trying=[],
            seen=_Seen(moment=BEGINNING, trying=frozenset()),
            met=set(),
        )
        await _start(state)
        left = list(_FIRST[scene])

        async def every_moment(conn: Connection) -> None:
            await _every_moment(state, conn)

        async def drive() -> None:
            await _drive(state, actions)

        async def visit(picks: random.Random) -> None:
            if left:
                await _visits(state, left.pop(0), picks, first=True)
            for chosen in picks.choices(
                VISITS, k=picks.randint(LEAST_VISITS, MOST_VISITS)
            ):
                await postgresql_scheduler.gate(run.schedule, f"turn: {chosen}")
                await _visits(state, chosen, picks, first=False)

        await run_concurrently(run, wired.http, every_moment, drive, visit)
        await _drain_and_check(state, seed)
        return DisputeRun(run.schedule["core"]["steps"], await _reached(state))
    except (
        AssertionError,
        psycopg.Error,
        httpx2.HTTPError,
        scheduler.Finding,
    ) as error:
        error.add_note(f"seed {seed}: {scene}")
        error.add_note(parallel_run.last_steps(run.schedule["core"]["steps"]))
        raise
    finally:
        await wired.http.aclose()
        await wired.control.aclose()


def test_disputes_run_concurrently_and_each_is_booked_and_borne_once(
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
        "dispute-runs",
        MILESTONES,
        tally,
        one_round,
        examples=examples(hypothesis_profile, 20),
        reach_dir=reach.REACH_DIR,
    )


def test_a_dispute_run_replays_the_same_steps_twice(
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
