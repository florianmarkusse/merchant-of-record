"""What follows an approved payment under real concurrency
(docs/design-architecture.md §10, layer 3): what neither the serial order fuzzer
nor the payment run shows, many orders and invoices due at once over one invoice
series, and one order's steps beside each other.

A run starts as the serial fuzzer does, deeper: six to ten sessions of one
shop, each paid by card and approved at the PSP. One of the steps from the PSP's
news to the invoice is held back for all of them, so the workers meet it for
every order at once. In half the runs one order is invoiced already, so that the
series has its row. The account's wiring is drawn too.

Then up to eight workers, a monitor and the driver. The driver's actions, drawn
from the seed: a local step crashes before its commit (an invoice number taken,
say); a fact not handled yet is met by its consumer beside the worker that runs
it, as two deliveries of one message would, and a handled one is met again; the
PSP sends its events again; the next connection is refused; the next worker to
call out dies; a buyer opens the checkout page, the order's page and its invoice;
the clock moves, and in half the runs once past the sessions' life.

The monitor checks, one snapshot at a time, the payment rules
(payment_checks.py), the invoice numbers among them. After the driver, faults
off and drained: the serial fuzzer's drained checks (each session completed with
one order and one invoice, numbered 1…n, or its attempt with a person), no
delivery raised or left due and no advisory lock held.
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
from postgresql_kit.rows import fetch_all, one_value

from mor.checkout.records import SESSION_LIFETIME
from mor.db.connect import Connection, connect
from mor.ids import CheckoutSessionId
from mor.messaging.guard import DuplicateGuard
from mor.messaging.routing import ConsumerName
from mor.psp.port import CaptureMode, StatusMode
from mor.public_ids import session_public_id
from tests.budget import Profile, examples
from tests.concurrent.actions import (
    a_due_fact_is_met_twice,
    a_fact_is_met_again,
    a_local_step_crashes,
    press_pay,
    release_payment,
    run_all_but,
    waiting_payments,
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
)
from tests.flow import reach
from tests.flow.payment_checks import (
    check_drained,
    check_each_approval_ended,
    check_every_action,
    check_every_moment,
)
from tests.helpers import TEST_URL, RefusingTransport, empty_tables, wire
from tests.payments.support import SGD_PRICE, Wiring, make_shop, quoted_session
from tests.run_clock import RUN_START, check_moments


LEAST_SESSIONS = 6
MOST_SESSIONS = 10
# How many actions one run takes, at least and at most.
LEAST_ACTIONS = 15
MOST_ACTIONS = 30
# The seeds the replay test runs twice.
REPLAYED = (0, 1)
# So many invoices due at one moment are several.
SEVERAL = 3
PUSHES = ("once", "once", "twice")
# The steps that crash or meet a handled fact again.
STEPS = (
    ConsumerName.PSP_INBOX_DECODE,
    ConsumerName.PAYMENT_EVENT_APPLY,
    ConsumerName.ORDER_CREATE,
    ConsumerName.INVOICE_ISSUE,
    ConsumerName.SHIPMENT_CREATE,
    ConsumerName.CHECKOUT_SESSION_EXPIRE,
)
# Those met beside their worker: the order's own.
ORDER_STEPS = (
    ConsumerName.ORDER_CREATE,
    ConsumerName.INVOICE_ISSUE,
    ConsumerName.SHIPMENT_CREATE,
)
# What waits for the tasks, for every order at once.
WITHHELD = (
    (ConsumerName.PSP_INBOX_DECODE,),
    (ConsumerName.PAYMENT_EVENT_APPLY,),
    (ConsumerName.PSP_PAYMENT_CAPTURE, ConsumerName.ORDER_CREATE),
    (ConsumerName.ORDER_CREATE,),
    (ConsumerName.INVOICE_ISSUE, ConsumerName.SHIPMENT_CREATE),
    (ConsumerName.INVOICE_ISSUE, ConsumerName.SHIPMENT_CREATE),
    (ConsumerName.INVOICE_ISSUE, ConsumerName.SHIPMENT_CREATE),
)
# How often the driver waits for news before an action.
WAITS = (0, 0, 0, 1, 2)
# What the driver does, the likelier the more often it is listed.
ACTIONS = (
    "a step crashes",
    "a step crashes",
    "a step crashes",
    "a due fact met twice",
    "a due fact met twice",
    "a due fact met twice",
    "a due fact met twice",
    "a fact met again",
    "a fact met again",
    "the psp sends everything again",
    "a connection refused",
    "a worker dies at its call",
    "a worker dies at its call",
    "a buyer opens the checkout page",
    "a buyer opens the order",
    "a buyer opens the order",
    "a buyer opens the order",
    "the clock moves",
    "the clock moves",
)
JUMP = "the clock passes the sessions' life"
MILESTONES = (
    "payment_captured",
    "payment_needs_person",
    "order_paid",
    "invoice_issued",
    # Seen by the monitor while they last.
    "several invoices due at once",
    "a session's life passed before its order",
    # What the driver met.
    "crash in order_create",
    "crash in invoice_issue",
    "met twice: order_create",
    "met twice: invoice_issue",
    "met again: order_create",
    "met again: invoice_issue",
    "a buyer saw the order before its invoice",
    "a buyer read the invoice",
    # What the tasks waited for.
    "a step waited for the invoice series",
    "a step waited for the order",
    "a worker died at its call",
    "a task paused at a lock",
)


@dataclass(frozen=True)
class OrderRun:
    steps: list[str]
    reached: set[str]


@dataclass(kw_only=True)
class _Orders:
    """One run: what its tasks share, its account's guard and its sessions."""

    run: Run
    network: RefusingTransport
    control: httpx2.AsyncClient
    rng: random.Random
    guard: DuplicateGuard
    sessions: list[CheckoutSessionId]
    met: set[str]


# --- the driver's actions -------------------------------------------------------


async def _send_again(state: _Orders, *, everything: bool) -> None:
    response = await state.control.post(
        "http://mor/_fake/psp/acct/events/redeliver", json={"all": everything}
    )
    assert response.status_code == 200, response.text


async def _a_buyer_opens_the_checkout_page(state: _Orders) -> None:
    """The page while the payment is under way, or on to the order's."""
    session_id = state.rng.choice(state.sessions)
    response = await state.control.get(f"http://mor/c/{session_public_id(session_id)}")
    assert response.status_code in (200, 303), response.text


@dataclass(frozen=True)
class _OrderLink:
    buyer_token: str


async def _a_buyer_opens_the_order(state: _Orders) -> None:
    """The order's page and its invoice, read one after the other while the
    workers go on: an invoice once shown is there."""
    async with await open_ours(state.run) as conn:
        links = await fetch_all(
            conn, "SELECT buyer_token FROM order_ ORDER BY id", {}, _OrderLink
        )
    if not links:
        return
    page = f"http://mor/o/{state.rng.choice(links).buyer_token}"
    shown = await state.control.get(page)
    assert shown.status_code == 200, shown.text
    invoice_page = await state.control.get(f"{page}/invoice")
    if "Your invoice is being prepared" in shown.text:
        state.met.add("a buyer saw the order before its invoice")
        assert invoice_page.status_code in (200, 404), invoice_page.text
    else:
        assert invoice_page.status_code == 200, invoice_page.text
        state.met.add("a buyer read the invoice")


async def _act(state: _Orders, action: str) -> None:
    run = state.run
    rng = state.rng
    match action:
        case "a step crashes":
            crashed = await a_local_step_crashes(run, rng, STEPS)
            state.met.add(f"crash in {crashed}")
        case "a due fact met twice":
            step = rng.choice(ORDER_STEPS)
            if await a_due_fact_is_met_twice(run, rng, step):
                state.met.add(f"met twice: {step}")
        case "a fact met again":
            again = await a_fact_is_met_again(run, rng, STEPS)
            state.met.add(f"met again: {again}")
        case "the psp sends everything again":
            await _send_again(state, everything=True)
        case "a connection refused":
            state.network.refuse_next = min(state.network.refuse_next + 1, 2)
        case "a worker dies at its call":
            state.network.crash_next = rng.choice(("before_send", "after_answer"))
        case "a buyer opens the checkout page":
            await _a_buyer_opens_the_checkout_page(state)
        case "a buyer opens the order":
            await _a_buyer_opens_the_order(state)
        case "the clock moves":
            move_clock(run, timedelta(seconds=rng.randint(0, 600)))
        case "the clock passes the sessions' life":
            move_clock(run, SESSION_LIFETIME)
        case _:
            raise AssertionError(f"unknown action {action!r}")


# --- the deep start -------------------------------------------------------------


async def _start_with_approvals(
    state: _Orders, http: httpx2.AsyncClient, *, focus_needs_person: bool
) -> None:
    """Before the tasks start: every buyer has paid and approved, with one step
    held back for all of them. In half the runs one order has its invoice
    already: the first of a series makes its row, on whose key the others wait
    as they would on the lock."""
    run = state.run
    rng = state.rng
    withheld = (
        (ConsumerName.PSP_PAYMENT_CAPTURE, ConsumerName.ORDER_CREATE)
        if focus_needs_person
        else rng.choice(WITHHELD)
    )
    async with await open_ours(run) as conn:
        await run_all_but(run, conn, http, ())
        waiting = await waiting_payments(conn)
        if rng.randrange(2) == 1:
            await release_payment(state.control, waiting.pop(), "once")
            move_clock(run, timedelta(minutes=1))
            await run_all_but(run, conn, http, ())
        for payment_id in waiting:
            await release_payment(state.control, payment_id, rng.choice(PUSHES))
        # A polled account's look is due only later.
        move_clock(run, timedelta(minutes=1))
        await run_all_but(run, conn, http, withheld)
    if focus_needs_person:
        state.network.crash_next = "after_answer"
    elif rng.randrange(3) == 2:
        # The first worker to capture dies: a capture's moment is short.
        state.network.crash_next = rng.choice(("before_send", "after_answer"))


# --- the run --------------------------------------------------------------------


async def _every_moment(conn: Connection, state: _Orders) -> None:
    await check_every_moment(conn)
    # Not rules: moments, seen only while they last.
    due = await one_value(
        conn,
        "SELECT count(*)::int FROM outbox_delivery"
        " WHERE consumer = 'invoice_issue' AND handled_at IS NULL",
        {},
        int,
    )
    if due >= SEVERAL:
        state.met.add("several invoices due at once")
    late = await one_value(
        conn,
        "SELECT count(*)::int FROM checkout_session"
        " WHERE state = 'paying' AND expires_at <= %(now)s",
        {"now": state.run.clock[0]},
        int,
    )
    if late > 0:
        state.met.add("a session's life passed before its order")


async def _drive(state: _Orders, actions: Sequence[str]) -> None:
    run = state.run
    for action in actions:
        for _ in range(state.rng.choice(WAITS)):
            await idle(run)
        await postgresql_scheduler.gate(run.schedule, f"turn: {action}")
        await _act(state, action)
    # Faults off; a crash scripted and never met is dropped too.
    state.network.refuse_next = 0
    state.network.crash_next = None
    # Webhooks the PSP could not deliver are sent again, as it would.
    await _send_again(state, everything=False)
    await drain(run, 20)


async def _check_drained(state: _Orders) -> None:
    now = state.run.clock[0]
    async with await connect(TEST_URL) as conn:
        await check_every_action(conn)
        await check_drained(conn)
        await check_each_approval_ended(conn, len(state.sessions), state.guard)
        due = await one_value(
            conn,
            "SELECT count(*)::int FROM outbox_delivery"
            " WHERE handled_at IS NULL AND not_before <= %(now)s",
            {"now": now},
            int,
        )
        assert due == 0, f"{due} deliveries left due"
        await check_moments(conn, RUN_START, now)


def _waited_for(run: Run, statement: str) -> bool:
    for step in run.schedule["core"]["steps"]:
        if " blocked by " in step and statement in step:
            return True
    return False


async def _reached(state: _Orders) -> set[str]:
    reached = set(state.met)
    async with await connect(TEST_URL) as conn:
        reached |= await reach.facts_sent(conn)
    if _waited_for(state.run, " invoice_series"):
        reached.add("a step waited for the invoice series")
    # `lock_order`: a step shows the start of its statement only.
    if _waited_for(state.run, ": SELECT id, session_id, attempt_id"):
        reached.add("a step waited for the order")
    if postgresql_scheduler.waited_at_a_lock(state.run.schedule["core"]["steps"]):
        reached.add("a task paused at a lock")
    if state.run.crashes:
        reached.add("a worker died at its call")
    return reached & set(MILESTONES)


def _drawn_actions(rng: random.Random) -> list[str]:
    actions: list[str] = []
    actions.extend(rng.choices(ACTIONS, k=rng.randint(LEAST_ACTIONS, MOST_ACTIONS)))
    if rng.randrange(2) == 1:
        # Early, while some payments have no order yet.
        actions.insert(rng.randint(0, len(actions) // 2), JUMP)
    return actions


async def _one_run(seed: int) -> OrderRun:
    """The seed decides every step: the wiring, the driver's actions and what
    each picks, the turns and the ids."""
    rng = parallel_run.seeded(seed, "picks")
    actions = _drawn_actions(rng)
    await empty_tables(TEST_URL)
    clock = [RUN_START]
    run = new_run(TEST_URL, clock, seed)
    wired = wire(
        TEST_URL,
        lambda: clock[0],
        lambda: stream(run),
        open_connection=run.open_connection,
        open_at_fakes=run.open_at_fakes,
        answered=lambda: answered(run),
    )
    ids = stream(run)
    focus_needs_person = rng.randrange(5) == 0
    guard = (
        DuplicateGuard.NONE
        if focus_needs_person
        else rng.choice((DuplicateGuard.VENDOR_CONSTRAINT, DuplicateGuard.NONE))
    )
    capture_mode = (
        CaptureMode.AUTHORISE_CAPTURE
        if focus_needs_person
        else rng.choice(tuple(CaptureMode))
    )
    try:
        shop = await make_shop(
            TEST_URL,
            wired.control,
            Wiring(
                status_mode=rng.choice(tuple(StatusMode)),
                capture_mode=capture_mode,
                guard=guard,
            ),
            ids,
        )
        state = _Orders(
            run=run,
            network=wired.network,
            control=wired.control,
            rng=rng,
            guard=guard,
            sessions=[],
            met=set(),
        )
        for _ in range(rng.randint(LEAST_SESSIONS, MOST_SESSIONS)):
            quoted = await quoted_session(
                TEST_URL, shop.merchant_id, SGD_PRICE, ids, clock[0]
            )
            await press_pay(run, quoted)
            state.sessions.append(quoted.session_id)
        await _start_with_approvals(
            state, wired.http, focus_needs_person=focus_needs_person
        )

        async def every_moment(conn: Connection) -> None:
            await _every_moment(conn, state)

        async def drive() -> None:
            await _drive(state, actions)

        await run_concurrently(run, wired.http, every_moment, drive)
        await _check_drained(state)
        return OrderRun(run.schedule["core"]["steps"], await _reached(state))
    except (AssertionError, psycopg.Error, scheduler.Finding) as error:
        error.add_note(parallel_run.last_steps(run.schedule["core"]["steps"]))
        raise
    finally:
        await wired.http.aclose()
        await wired.control.aclose()


def test_orders_run_concurrently_with_one_invoice_each_and_no_gap(
    migrated_test_database: str,
    hypothesis_profile: Profile,
) -> None:
    tally: Counter[str] = Counter()

    def one_round(each: rounds.Round) -> None:
        # The seed is the only draw, and nothing shrinks: see test_shipment_runs.py.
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
        "order-runs",
        MILESTONES,
        tally,
        one_round,
        examples=examples(hypothesis_profile, 20),
        reach_dir=reach.REACH_DIR,
    )


def test_an_order_run_replays_the_same_steps_twice(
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
