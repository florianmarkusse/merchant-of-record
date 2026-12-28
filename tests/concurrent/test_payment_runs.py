"""Payments up to the order under real concurrency (docs/design-architecture.md
§10, layer 3): what the serial payment fuzzer cannot show, such as the PSP's
news landing while a worker still reads the answer to its call, a buyer choosing
another way while the payment is approved, or an attempt's end meeting the
buyer's next one.

A run starts with four quoted sessions of one shop, two to four of them already
paying, each as far as the seed draws: its payment still to be made at the PSP,
waiting on the buyer, or answered. What the answers start is held back at one
consumer, so the workers meet several of them at once. The account's wiring and
up to two PSP faults are drawn too.

Then up to eight workers, a monitor and the driver. The driver's actions, drawn
from the seed: a buyer pays (perhaps from two tabs at once, after asking for the
current price if the old one lapsed), answers at the PSP, answers before our
books know the payment, chooses another way, opens the page; the PSP sends its
events again; a PSP call fails; the next connection refused; the next worker to
call out dies; a local step crashes before its commit, or meets its handled fact
again beside the workers, among them an earlier attempt's end while a later one
is open; the clock moves, now and then past a QR's life, and in some runs once
past a quote's hold or the sessions' life. The buyer's steps are requests to our
pages, so each has a connection of its own.

The monitor checks, one snapshot at a time, the payment rules
(payment_checks.py). After the driver, faults off: every buyer pays and every
payment is released; drained. Then the serial fuzzer's drained checks, no
delivery raised or left due and no advisory lock held.
"""

import asyncio
import random
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

import httpx2
import psycopg
from fuzz_check import parallel_run, postgresql_scheduler, rounds, scheduler, turns
from hypothesis import Phase, given, settings, strategies
from postgresql_kit.connection import transaction
from postgresql_kit.rows import fetch_all, has_row, one_value

from mor.checkout.flow import QUOTE_VALID_FOR
from mor.checkout.records import SESSION_LIFETIME
from mor.db.connect import Connection, connect
from mor.dev_vendors.psp import QR_LIFETIME
from mor.ids import CheckoutSessionId, PaymentAttemptId, PspPaymentId
from mor.messaging.guard import DuplicateGuard
from mor.messaging.routing import ConsumerName
from mor.psp.port import CaptureMode, StatusMode
from mor.public_ids import session_public_id
from tests.budget import Profile, examples
from tests.concurrent.actions import (
    a_fact_is_met_again,
    a_local_step_crashes,
    all_paid,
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
    PlannedFault,
    StoredDelivery,
    check_drained,
    check_every_action,
    check_every_moment,
    handled_locally,
    meet_again,
    psp_faults_off,
)
from tests.helpers import TEST_URL, RefusingTransport, empty_tables, wire
from tests.payments.support import (
    SGD_PRICE,
    QuotedSession,
    Wiring,
    make_shop,
    quoted_session,
)
from tests.run_clock import RUN_START, check_moments


SESSIONS = 4
# How many of them are paying before the tasks start, at least.
LEAST_PAYING = 2
# How many actions one run takes, at least and at most.
LEAST_ACTIONS = 20
MOST_ACTIONS = 40
# The seeds the replay test runs twice.
REPLAYED = (0, 1)
# How often a buyer looks for a payment our books do not know yet.
PAYMENT_LOOKS = 30
SAME_SITE = {"origin": "http://mor"}
TAB = "tab"
METHODS = ("card", "qr")
OPERATIONS = ("create", "capture", "cancel", "get")
FAULTS = ("fail_500", "fail_500_after_work", "timeout_after_work", "decline")
MOST_FAULTS = 2
OUTCOMES = ("paid", "paid", "declined", "expired")
PUSHES = ("once", "once", "twice", "bad_signature")
STEPS = (
    ConsumerName.PSP_INBOX_DECODE,
    ConsumerName.PAYMENT_EVENT_APPLY,
    ConsumerName.ORDER_CREATE,
    ConsumerName.SESSION_PAYMENT_ENDED,
    ConsumerName.CHECKOUT_SESSION_EXPIRE,
    ConsumerName.INVOICE_ISSUE,
)
# How often the driver waits for news before an action: one that never waited
# was through them before the PSP answered.
WAITS = (0, 0, 1, 2, 4)
# How far a payment is when the tasks start.
STAGES = ("asked", "waiting", "answered", "answered")
# Some runs start right before a rare race.
type _Focus = Literal["over", "early"] | None
FOCUSES: tuple[_Focus, ...] = (
    "over",
    "over",
    "early",
    "early",
    None,
    None,
    None,
    None,
    None,
    None,
)
# What waits for the tasks of those answered: one of the steps between the
# PSP's news and the session's.
WITHHELD = (
    (ConsumerName.PSP_INBOX_DECODE,),
    (ConsumerName.PAYMENT_EVENT_APPLY,),
    (ConsumerName.PSP_PAYMENT_CAPTURE, ConsumerName.SESSION_PAYMENT_ENDED),
    (ConsumerName.ORDER_CREATE, ConsumerName.SESSION_PAYMENT_ENDED),
)
# What the driver does, the likelier the more often it is listed.
ACTIONS = (
    "a buyer pays",
    "a buyer pays",
    "a buyer pays",
    "a buyer pays",
    "a buyer answers at the psp",
    "a buyer answers at the psp",
    "a buyer answers at the psp",
    "a buyer answers before our books know",
    "a buyer answers before our books know",
    "a buyer chooses another way",
    "a buyer chooses another way",
    "a buyer chooses another way",
    "a buyer opens the page",
    "a buyer opens the page",
    "the psp sends everything again",
    "a psp call fails",
    "a psp call fails",
    "a connection refused",
    "a worker dies at its call",
    "a worker dies at its call",
    "a step crashes",
    "a step crashes",
    "a fact met again",
    "an earlier end met again",
    "an earlier end met again",
    "the clock moves",
    "the clock moves",
    "the clock passes a qr's life",
)
# At most one of these in a run, in its second half: a session over or a price
# lapsed leaves the runs after it little to pay.
JUMPS = (
    None,
    None,
    None,
    "the clock passes a quote's hold",
    "the clock passes the sessions' life",
)
CANCELLED_TOO_LATE = "captured after another way was chosen"
MILESTONES = (
    "payment_captured",
    "payment_declined",
    "payment_expired",
    "payment_cancelled",
    "payment_needs_person",
    "checkout_session_expired",
    "a session paid on a later attempt",
    CANCELLED_TOO_LATE,
    # Seen by the monitor while they last.
    "the psp's news beat the create's answer",
    "the psp's news beat the capture's answer",
    # What the driver met.
    "a buyer answered a payment that was over",
    "an earlier end met again while a later attempt was open",
    "one tab waited for the other",
    "a worker died at its call",
    "a task paused at a lock",
)


@dataclass(frozen=True)
class PaymentRun:
    steps: list[str]
    reached: set[str]


@dataclass(kw_only=True)
class _Payments:
    """One run: what its tasks share, its account's guard and its sessions."""

    run: Run
    network: RefusingTransport
    control: httpx2.AsyncClient
    rng: random.Random
    guard: DuplicateGuard
    sessions: list[QuotedSession]
    met: set[str]


# --- the buyer's actions --------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class _SessionNow:
    id: CheckoutSessionId
    state: str
    waits: bool  # its open attempt waits on the buyer
    valid_until: datetime | None


async def _sessions_now(state: _Payments) -> list[_SessionNow]:
    async with await open_ours(state.run) as conn:
        return await fetch_all(
            conn,
            """
            SELECT s.id, s.state::text AS state,
              EXISTS (SELECT 1 FROM payment_attempt a WHERE a.session_id = s.id
                      AND a.state = 'action_required') AS waits,
              (SELECT q.valid_until FROM quote q WHERE q.id = s.quote_id)
                AS valid_until
            FROM checkout_session s ORDER BY s.id
            """,
            {},
            _SessionNow,
        )


def _page(session_id: CheckoutSessionId) -> str:
    return f"http://mor/c/{session_public_id(session_id)}"


async def _press(
    state: _Payments, session_id: CheckoutSessionId, button: str, form: dict[str, str]
) -> None:
    """A form of the checkout page, sent. Whatever the workers did meanwhile,
    the buyer goes back to the page, which shows it."""
    response = await state.control.post(
        f"{_page(session_id)}/{button}", data=form, headers=SAME_SITE
    )
    assert response.status_code == 303, response.text


async def _press_in_two_tabs(
    state: _Payments, session_id: CheckoutSessionId, button: str, form: dict[str, str]
) -> None:
    """The same form sent twice at once, each request a task of its own beside
    the workers."""
    tasks = scheduler.tasks(state.run.schedule["core"])
    tabs = [
        tasks["spawn"](f"{TAB} 1", _press(state, session_id, button, form)),
        tasks["spawn"](f"{TAB} 2", _press(state, session_id, button, form)),
    ]
    for tab in tabs:
        await tasks["wait_any"]("a tab's answer", [tab])
        tasks["result"](tab)


def _pay_form(state: _Payments, session: QuotedSession) -> dict[str, str]:
    return {"option": session.option, "method": state.rng.choice(METHODS)}


async def _a_buyer_pays(state: _Payments) -> None:
    """Mostly a buyer who can; else whoever, a payment under way or done
    included. One whose price lapsed asks for the current one first."""
    rng = state.rng
    session = rng.choice(state.sessions)
    lapsed = False
    payable: list[_SessionNow] = []
    for seen in await _sessions_now(state):
        if seen.state == "quoted":
            payable.append(seen)
    if payable and rng.randrange(4) != 3:
        chosen = rng.choice(payable)
        for known in state.sessions:
            if known.session_id == chosen.id:
                session = known
        lapsed = (
            chosen.valid_until is not None and chosen.valid_until <= state.run.clock[0]
        )
    form = _pay_form(state, session)
    twice = rng.randrange(2) == 1
    if lapsed:
        await _press(state, session.session_id, "refresh", {})
    if twice:
        await _press_in_two_tabs(state, session.session_id, "pay", form)
    else:
        await _press(state, session.session_id, "pay", form)


async def _a_buyer_chooses_another_way(state: _Payments) -> None:
    """Mostly where a payment waits on the buyer, which the PSP may have
    approved already."""
    rng = state.rng
    session_id = rng.choice(state.sessions).session_id
    waiting: list[CheckoutSessionId] = []
    for seen in await _sessions_now(state):
        if seen.waits:
            waiting.append(seen.id)
    if waiting and rng.randrange(4) != 3:
        session_id = rng.choice(waiting)
    if rng.randrange(3) == 2:
        await _press_in_two_tabs(state, session_id, "pay-another-way", {})
    else:
        await _press(state, session_id, "pay-another-way", {})


async def _a_buyer_opens_the_page(state: _Payments) -> None:
    """The page reads the session, its quote and its attempts one after the
    other: whatever commits in between, it is a page or a way on."""
    response = await state.control.get(
        _page(state.rng.choice(state.sessions).session_id)
    )
    assert response.status_code in (200, 303), response.text


async def _answer(state: _Payments, payment_id: PspPaymentId, push: str) -> None:
    """The buyer's answer at the PSP, refused once the payment is over: a
    worker's cancel can come first."""
    response = await state.control.post(
        f"http://mor/_fake/psp/acct/payments/{payment_id}/release",
        json={"outcome": state.rng.choice(OUTCOMES), "push": push},
    )
    assert response.status_code in (200, 409), response.text
    if response.status_code == 409:
        state.met.add("a buyer answered a payment that was over")


async def _a_buyer_answers(state: _Payments) -> None:
    """A buyer reads the PSP's page while the workers go on, then answers."""
    async with await open_ours(state.run) as conn:
        waiting = await waiting_payments(conn)
    if waiting:
        chosen = state.rng.choice(waiting)
        await answered(state.run)
        await _answer(state, chosen, state.rng.choice(PUSHES))


@dataclass(frozen=True)
class _Asked:
    """An attempt our books still wait on the PSP for, and its payment there
    once the PSP has made it."""

    payment_id: PspPaymentId | None


async def _asked(state: _Payments) -> list[_Asked]:
    async with await open_ours(state.run) as conn:
        return await fetch_all(
            conn,
            """
            SELECT p.id AS payment_id FROM payment_attempt a
            LEFT JOIN fake_vendor.psp_fake_payment p
              ON p.reference = a.id::text AND p.status = 'requires_action'
            WHERE a.state = 'requested' ORDER BY a.id, p.id
            """,
            {},
            _Asked,
        )


async def _a_buyer_answers_early(state: _Payments) -> None:
    """A buyer who can pay does, and answers as soon as the PSP has made the
    payment, whose answer no worker has read yet: it is news to them (`_told`).
    One whose request waits for its retry is given up."""
    for seen in await _sessions_now(state):
        if seen.state == "quoted":
            for session in state.sessions:
                if session.session_id == seen.id:
                    await _press(state, seen.id, "pay", _pay_form(state, session))
            break
    for _ in range(PAYMENT_LOOKS):
        asked = await _asked(state)
        if not asked:
            return
        made: list[PspPaymentId] = []
        for attempt in asked:
            if attempt.payment_id is not None:
                made.append(attempt.payment_id)
        if made:
            await _answer(state, state.rng.choice(made), "once")
            return
        await idle(state.run)


# --- the PSP's, the workers' and the clock's ------------------------------------


async def _send_again(state: _Payments, *, everything: bool) -> None:
    response = await state.control.post(
        "http://mor/_fake/psp/acct/events/redeliver", json={"all": everything}
    )
    assert response.status_code == 200, response.text


def _drawn_fault(rng: random.Random) -> PlannedFault:
    return PlannedFault(rng.choice(OPERATIONS), rng.choice(FAULTS))


async def _script_fault(state: _Payments, planned: PlannedFault) -> None:
    response = await state.control.post(
        "http://mor/_fake/psp/faults",
        json={
            "account": "acct",
            "operation": planned.operation,
            "fault": planned.fault,
        },
    )
    assert response.status_code == 204, response.text


async def _a_psp_call_fails(state: _Payments) -> None:
    async with await open_ours(state.run) as conn:
        waiting = await one_value(
            conn, "SELECT count(*)::int FROM fake_vendor.psp_fake_fault_next", {}, int
        )
    if waiting < MOST_FAULTS:
        await _script_fault(state, _drawn_fault(state.rng))


@dataclass(frozen=True)
class _EarlierAttempt:
    id: PaymentAttemptId


async def _earlier_attempts(conn: Connection) -> set[PaymentAttemptId]:
    """The ended attempts of sessions whose later attempt is open."""
    found = await fetch_all(
        conn,
        """
        SELECT a.id FROM payment_attempt a
        WHERE EXISTS (SELECT 1 FROM payment_attempt later
                      WHERE later.session_id = a.session_id
                        AND later.number > a.number
                        AND later.state IN ('requested', 'action_required',
                                            'authorised', 'cancelling'))
        ORDER BY a.id
        """,
        {},
        _EarlierAttempt,
    )
    return {earlier.id for earlier in found}


async def _an_earlier_end_is_met_again(state: _Payments) -> None:
    """An attempt's end handed to the session's step once more while the
    buyer's next attempt is open, which it must leave alone."""
    async with await open_ours(state.run) as conn:
        earlier = await _earlier_attempts(conn)
        handled = await handled_locally(conn)
    ends: list[StoredDelivery] = []
    for delivery in handled:
        if (
            delivery.consumer == ConsumerName.SESSION_PAYMENT_ENDED
            and PaymentAttemptId(delivery.aggregate_id) in earlier
        ):
            ends.append(delivery)
    if not ends:
        return
    chosen = state.rng.choice(ends)
    await meet_again(
        chosen,
        state.run.clock[0],
        stream(state.run),
        open_connection=state.run.open_connection,
    )
    async with await open_ours(state.run) as conn:
        if PaymentAttemptId(chosen.aggregate_id) in await _earlier_attempts(conn):
            state.met.add("an earlier end met again while a later attempt was open")


async def _act(state: _Payments, action: str) -> None:
    rng = state.rng
    match action:
        case "a buyer pays":
            await _a_buyer_pays(state)
        case "a buyer answers at the psp":
            await _a_buyer_answers(state)
        case "a buyer answers before our books know":
            await _a_buyer_answers_early(state)
        case "a buyer chooses another way":
            await _a_buyer_chooses_another_way(state)
        case "a buyer opens the page":
            await _a_buyer_opens_the_page(state)
        case "the psp sends everything again":
            await _send_again(state, everything=True)
        case "a psp call fails":
            await _a_psp_call_fails(state)
        case "a connection refused":
            state.network.refuse_next = min(state.network.refuse_next + 1, 2)
        case "a worker dies at its call":
            state.network.crash_next = rng.choice(("before_send", "after_answer"))
        case "a step crashes":
            await a_local_step_crashes(state.run, rng, STEPS)
        case "a fact met again":
            await a_fact_is_met_again(state.run, rng, STEPS)
        case "an earlier end met again":
            await _an_earlier_end_is_met_again(state)
        case "the clock moves":
            move_clock(state.run, timedelta(seconds=rng.randint(0, 120)))
        case "the clock passes a qr's life":
            move_clock(state.run, QR_LIFETIME)
        case "the clock passes a quote's hold":
            move_clock(state.run, QUOTE_VALID_FOR)
        case "the clock passes the sessions' life":
            move_clock(state.run, SESSION_LIFETIME)
        case _:
            raise AssertionError(f"unknown action {action!r}")


# --- the deep start -------------------------------------------------------------


async def _start_with_payments(
    state: _Payments, http: httpx2.AsyncClient, focus: _Focus
) -> None:
    """Before the tasks start: some buyers are paying, each at a stage of its
    own, with one step held back for all those who answered."""
    run = state.run
    rng = state.rng
    withheld = rng.choice(WITHHELD)
    asked: list[QuotedSession] = []
    starting = state.sessions[: rng.randint(LEAST_PAYING, SESSIONS)]
    async with await open_ours(run) as conn:
        for index, session in enumerate(starting):
            if index == 0 and focus == "over":
                await _press(
                    state, session.session_id, "pay", _pay_form(state, session)
                )
                await run_all_but(run, conn, http, withheld)
                await _press(state, session.session_id, "pay-another-way", {})
                withheld = (*withheld, ConsumerName.PSP_PAYMENT_CANCEL)
                continue
            if index == 0 and focus == "early":
                asked.append(session)
                continue
            stage = rng.choice(STAGES)
            if focus == "over" and stage == "waiting":
                stage = "answered"
            if stage == "asked":
                asked.append(session)
                continue
            await _press(state, session.session_id, "pay", _pay_form(state, session))
            before = set(await waiting_payments(conn))
            await run_all_but(run, conn, http, withheld)
            if stage == "answered":
                for payment_id in await waiting_payments(conn):
                    if payment_id not in before:
                        await _answer(state, payment_id, "once")
        # A polled account's look is due only later.
        move_clock(run, timedelta(minutes=1))
        await run_all_but(run, conn, http, withheld)
    for session in asked:
        await _press(state, session.session_id, "pay", _pay_form(state, session))
    for _ in range(rng.randint(0, MOST_FAULTS)):
        await _script_fault(state, _drawn_fault(rng))


# --- the run --------------------------------------------------------------------


async def _news_beat_the_answer(conn: Connection, operation: str) -> bool:
    """A request without its answer whose attempt an event has moved on."""
    return await has_row(
        conn,
        """
        SELECT 1 FROM psp_request r
        JOIN payment_attempt a ON a.id = r.attempt_id
        JOIN payment_event e ON e.attempt_id = a.id
        WHERE r.operation::text = %(operation)s AND r.state = 'sent'
          AND a.state NOT IN ('requested', 'needs_person')
          AND (r.operation = 'create' OR a.state = 'captured')
        LIMIT 1
        """,
        {"operation": operation},
    )


async def _told(run: Run) -> None:
    """A vendor's answer, on its way to the worker that asked, is news to a
    buyer waiting for the payment."""
    turns.tell_news(run.shared.turns)
    await answered(run)


async def _every_moment(state: _Payments, conn: Connection) -> None:
    await check_every_moment(conn)
    # Not rules: moments, seen only while they last.
    for operation in ("create", "capture"):
        if await _news_beat_the_answer(conn, operation):
            state.met.add(f"the psp's news beat the {operation}'s answer")


async def _drive(state: _Payments, actions: Sequence[str], focus: _Focus) -> None:
    run = state.run
    for index, action in enumerate(actions):
        if index > 0 or focus is None:
            for _ in range(state.rng.choice(WAITS)):
                await idle(run)
        await postgresql_scheduler.gate(run.schedule, f"turn: {action}")
        await _act(state, action)
    # Faults off; a crash scripted and never met is dropped too.
    async with await open_ours(run) as conn, transaction(conn):
        await psp_faults_off(conn)
    state.network.refuse_next = 0
    state.network.crash_next = None
    # Webhooks the PSP could not deliver are sent again, as it would.
    await _send_again(state, everything=False)
    await all_paid(run, state.control, state.sessions)
    await drain(run, 10)


async def _check_drained(state: _Payments) -> None:
    now = state.run.clock[0]
    async with await connect(TEST_URL) as conn:
        await check_every_action(conn)
        await check_drained(conn)
        if state.guard == DuplicateGuard.VENDOR_CONSTRAINT:
            # Without a guard a lost answer is a person's to settle.
            person = await one_value(
                conn,
                "SELECT count(*)::int FROM payment_attempt"
                " WHERE state = 'needs_person'",
                {},
                int,
            )
            assert person == 0, f"{person} attempts left to a person"
        due = await one_value(
            conn,
            "SELECT count(*)::int FROM outbox_delivery"
            " WHERE handled_at IS NULL AND not_before <= %(now)s",
            {"now": now},
            int,
        )
        assert due == 0, f"{due} deliveries left due"
        await check_moments(conn, RUN_START, now)


def _a_tab_waited(run: Run) -> bool:
    for step in run.schedule["core"]["steps"]:
        if step.startswith(TAB) and f" blocked by {TAB}" in step:
            return True
    return False


async def _reached(state: _Payments) -> set[str]:
    reached = set(state.met)
    async with await connect(TEST_URL) as conn:
        reached |= await reach.facts_sent(conn)
        if await has_row(
            conn,
            "SELECT 1 FROM payment_attempt WHERE state = 'captured' AND number > 1"
            " LIMIT 1",
            {},
        ):
            reached.add("a session paid on a later attempt")
        if await has_row(
            conn,
            """
            SELECT 1 FROM payment_attempt a
            JOIN outbox o ON o.aggregate_id = a.id
            WHERE a.state = 'captured' AND o.message_type = 'payment_cancel_wanted'
            LIMIT 1
            """,
            {},
        ):
            reached.add(CANCELLED_TOO_LATE)
    if _a_tab_waited(state.run):
        reached.add("one tab waited for the other")
    if postgresql_scheduler.waited_at_a_lock(state.run.schedule["core"]["steps"]):
        reached.add("a task paused at a lock")
    if state.run.crashes:
        reached.add("a worker died at its call")
    return reached & set(MILESTONES)


def _drawn_actions(rng: random.Random, focus: _Focus) -> list[str]:
    actions: list[str] = []
    actions.extend(rng.choices(ACTIONS, k=rng.randint(LEAST_ACTIONS, MOST_ACTIONS)))
    jump = rng.choice(JUMPS)
    if jump is not None:
        actions.insert(rng.randint(len(actions) // 2, len(actions)), jump)
    match focus:
        case "over":
            actions.insert(0, "a buyer answers at the psp")
        case "early":
            actions.insert(0, "a buyer answers before our books know")
        case None:
            pass
    return actions


async def _one_run(seed: int) -> PaymentRun:
    """The seed decides every step: the wiring, the driver's actions and what
    each picks, the turns and the ids."""
    rng = parallel_run.seeded(seed, "picks")
    focus = rng.choice(FOCUSES)
    actions = _drawn_actions(rng, focus)
    await empty_tables(TEST_URL)
    clock = [RUN_START]
    run = new_run(TEST_URL, clock, seed)
    wired = wire(
        TEST_URL,
        lambda: clock[0],
        lambda: stream(run),
        open_connection=run.open_connection,
        open_at_fakes=run.open_at_fakes,
        answered=lambda: _told(run),
    )
    ids = stream(run)
    guard = rng.choice((DuplicateGuard.VENDOR_CONSTRAINT, DuplicateGuard.NONE))
    try:
        shop = await make_shop(
            TEST_URL,
            wired.control,
            Wiring(
                status_mode=rng.choice(tuple(StatusMode)),
                capture_mode=rng.choice(tuple(CaptureMode)),
                guard=guard,
            ),
            ids,
        )
        sessions: list[QuotedSession] = []
        for _ in range(SESSIONS):
            sessions.append(
                await quoted_session(
                    TEST_URL, shop.merchant_id, SGD_PRICE, ids, clock[0]
                )
            )
        state = _Payments(
            run=run,
            network=wired.network,
            control=wired.control,
            rng=rng,
            guard=guard,
            sessions=sessions,
            met=set(),
        )
        await _start_with_payments(state, wired.http, focus)

        async def every_moment(conn: Connection) -> None:
            await _every_moment(state, conn)

        async def drive() -> None:
            await _drive(state, actions, focus)

        await run_concurrently(run, wired.http, every_moment, drive)
        await _check_drained(state)
        return PaymentRun(run.schedule["core"]["steps"], await _reached(state))
    except (AssertionError, psycopg.Error, scheduler.Finding) as error:
        error.add_note(parallel_run.last_steps(run.schedule["core"]["steps"]))
        raise
    finally:
        await wired.http.aclose()
        await wired.control.aclose()


def test_payments_run_concurrently_with_each_session_charged_once(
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
        "payment-runs",
        MILESTONES,
        tally,
        one_round,
        examples=examples(hypothesis_profile, 20),
        reach_dir=reach.REACH_DIR,
    )


def test_a_payment_run_replays_the_same_steps_twice(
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
