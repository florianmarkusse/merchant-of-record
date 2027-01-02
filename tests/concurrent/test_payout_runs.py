"""Concurrent payout runs (docs/design-payouts.md §11; docs/design-architecture.md §10,
layer 3): the serial machine's actions and checks (tests/flow/payout_actions.py,
payout_checks.py) with up to eight workers, a driver and two people at the staff pages,
on one statement at a time.

A run starts at a scene, where steps that read or take the same money are due at once:
two payouts gather theirs at one rail account; a month's run reads what an order is owed
as the refund of its return is booked; two people approve one payout, or one refuses it;
a person gives up a transfer as our bank shows it, or says what an entry is as the rule
matches it; the rail names a transfer as our bank does. Then the driver has the rail,
the bank, the buyers and the clock go on, and the people do what the pages offer.

The monitor runs the checks of any snapshot. After it, one worker drains the run as the
serial machine does, with the same checks.
"""

import random
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Literal

from fuzz_check import parallel_run, postgresql_scheduler
from postgresql_kit.rows import (
    all_values,
    has_row,
)

from mor.db.connect import Connection, connect
from mor.ids import OrderId
from mor.messaging.delivery import Candidate
from mor.messaging.guard import DuplicateGuard
from mor.messaging.routing import ConsumerName
from mor.messaging.worker import find_candidates
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.payouts.records import PayoutState
from mor.psp.port import CaptureMode, SettlementMode, StatusMode
from mor.public_ids import order_public_id
from mor.rails.port import RailStatusMode
from tests.budget import Profile, examples
from tests.concurrent.actions import (
    a_due_fact_is_met_twice,
    a_fact_is_met_again,
    a_local_step_crashes,
)
from tests.concurrent.run import (
    Run,
    assert_replays,
    drain,
    idle,
    move_clock,
    open_ours,
    run_concurrently,
    run_reached,
    started,
    stream,
    until_people_left,
)
from tests.flow import dispute_actions, reach
from tests.flow.dispute_checks import check_disputes, check_disputes_drained
from tests.flow.payment_checks import (
    check_bank_drained,
    check_bank_matches,
    check_drained,
    check_every_action,
    check_every_moment,
    check_settlement_drained,
)
from tests.flow.payout_actions import (
    BANK_LOOKS,
    DECODING,
    NEARLY,
    PAYOUT_LOCAL_STEPS,
    RAIL_BANK_FAULTS,
    RAIL_FAULTS,
    RAIL_POLLS,
    RAIL_PUSHES,
    RUN_ONLY,
    Link,
    OurConversion,
    OurTransfer,
    Paying,
    Plan,
    a_conversion_arrives_late,
    a_transfer_arrives_late,
    approve_open_claim,
    book_banks,
    claims_open,
    drain_payouts,
    end_transfer,
    links_offered,
    make_paying,
    month_turns,
    next_numbers,
    next_outcomes,
    our_conversions,
    our_transfers,
    payouts_waiting,
    press_approve,
    press_conversion,
    press_destination,
    press_link,
    press_look_for_money,
    press_refuse,
    press_transfer,
    script_bank_fault,
    script_rail_fault,
    send_rail_events_again,
    settle_conversions,
    start_paying,
    transfers_sent,
    transfers_there,
)
from tests.flow.payout_checks import (
    check_one_run_is_scheduled,
    check_payouts,
    check_payouts_drained,
    payouts_reached,
)
from tests.flow.refund_actions import Refunding, books_but, cut, run_only
from tests.flow.refund_checks import check_refunds, check_refunds_drained
from tests.helpers import (
    TEST_URL,
    RefusingTransport,
    crash_around_a_call,
    wire,
)
from tests.payments.support import (
    SGD_PRICE,
    Setup,
    Wiring,
    make_shop,
    merchant_auth,
    quoted_session,
)
from tests.payouts.support import top_up
from tests.quote.fixtures import quote_market
from tests.run_clock import RUN_START, check_moments


LEAST_ACTIONS = 8
MOST_ACTIONS = 20
LEAST_VISITS = 2
MOST_VISITS = 6
# How often a person looks for something to do before leaving it.
LOOKS = 6
# Until the 1st the driver waits for this statement of the refund's, at most so long.
REFUND_BEGUN = "INSERT INTO refund ("
MOST_HEAD_START = 2_000
# Commits of others that a task waits through for what they do.
MOST_COMMITS = 200
SOME_MONEY = Money(5_000, Currency.SGD)
KEYED = DuplicateGuard.VENDOR_CONSTRAINT
type Scene = Literal[
    "two payouts gather at one account",
    "its run reads as its return is refunded",
    "it is approved by two at once",
    "it is refused as it is approved",
    "it is given up as our bank shows it",
    "its entry is linked as the rule matches it",
    "the rail names it as our bank shows it",
]
SCENES: tuple[Scene, ...] = (
    "two payouts gather at one account",
    "two payouts gather at one account",
    "two payouts gather at one account",
    "its run reads as its return is refunded",
    "its run reads as its return is refunded",
    "its run reads as its return is refunded",
    "its run reads as its return is refunded",
    "its run reads as its return is refunded",
    "it is approved by two at once",
    "it is refused as it is approved",
    "it is given up as our bank shows it",
    "it is given up as our bank shows it",
    "it is given up as our bank shows it",
    "its entry is linked as the rule matches it",
    "its entry is linked as the rule matches it",
    "its entry is linked as the rule matches it",
    "its entry is linked as the rule matches it",
    "the rail names it as our bank shows it",
)
# The driver's, the likelier the more often it is listed.
ACTIONS = (
    "a transfer goes on",
    "a transfer goes on",
    "a transfer goes on",
    "the rail settles its conversions",
    "the rail sends everything again",
    "the rail's next call goes wrong",
    "the bank gets a movement wrong",
    "the bank books",
    "the bank books",
    "what was given up is made",
    "money is put there",
    "the month turns",
    "a claim is approved",
    "a bank opens a dispute",
    "a bank goes on",
    "the psp cuts a settlement",
    "the clock passes the rail's interval",
    "the clock passes the bank's interval",
    "a worker dies at its call",
    "a local step crashes",
    "a fact met again",
    "a due fact met twice",
    "a due fact met twice",
)
# A person's, after those of the scene.
type Visit = Literal[
    "approves",
    "refuses",
    "gives up",
    "looks again",
    "links an entry",
    "looks for money",
    "changes the account",
    "asks units back",
]
VISITS: tuple[Visit, ...] = (
    "approves",
    "approves",
    "approves",
    "refuses",
    "gives up",
    "looks again",
    "links an entry",
    "looks for money",
    "changes the account",
    "asks units back",
)
MILESTONES = (
    "a payout paid",
    "a payout failed",
    "a payout returned",
    "a payout withdrawn: refused",
    "a payout withdrawn: balance_changed",
    "a conversion settled",
    "a transfer given up",
    "a transfer matched as it left",
    "a transfer matched as it came back",
    "two merchants' payouts sent",
    "a transit account cleared",
    "together: two people at one payout",
    "the second decision came too late",
    "released once its return was refunded",
    "held as its return was not refunded",
    "given up before our bank showed it",
    "given up after our bank showed it",
    "linked before the rule matched it",
    "linked after the rule matched it",
    "a due fact met twice",
    "a worker died at its call",
    "a task paused at a lock",
)


@dataclass(kw_only=True)
class _Payouts:
    """One run: what its tasks share."""

    run: Run
    network: RefusingTransport
    paying: Paying
    rng: random.Random  # the driver's picks
    auth: dict[str, str]
    scene: Scene
    orders: list[OrderId]  # of the first merchant, with this API key
    keys: int  # sent to the merchant's API
    deciding: int  # people at a payout whose request is not answered yet
    stuck: list[OurTransfer | OurConversion]  # on theirs, opened as the tasks start
    offered: list[Link]  # on the bank's page, opened as the tasks start
    since: datetime  # when the tasks started
    met: set[str]


# --- what the people do -------------------------------------------------------------


# What the two people do first.
_FIRST: dict[Scene, tuple[Visit, ...]] = {
    "two payouts gather at one account": (),
    "its run reads as its return is refunded": (),
    "it is approved by two at once": ("approves", "approves"),
    "it is refused as it is approved": ("approves", "refuses"),
    "it is given up as our bank shows it": ("gives up",),
    "its entry is linked as the rule matches it": ("links an entry",),
    "the rail names it as our bank shows it": (),
}


async def _decides(
    state: _Payouts, visit: Literal["approves", "refuses"], rng: random.Random
) -> None:
    async with await open_ours(state.run) as conn:
        waiting = await payouts_waiting(conn)
    if not waiting:
        return
    payout = rng.choice(waiting)
    if state.deciding > 0:
        state.met.add("together: two people at one payout")
    state.deciding += 1
    if visit == "approves":
        note = await press_approve(state.paying, payout)
    else:
        note = await press_refuse(state.paying, payout.id)
    state.deciding -= 1
    if "decided before" in note:
        state.met.add("the second decision came too late")


async def _stuck(state: _Payouts) -> list[OurTransfer | OurConversion]:
    async with await open_ours(state.run) as conn:
        return [
            *await our_transfers(conn, "needs_person"),
            *await our_conversions(conn, "needs_person"),
        ]


async def _until_committed(run: Run, statement: str) -> None:
    """The task looks again only once others committed, so none of its turns go by
    while the one that runs `statement` stands aside in its transaction."""
    steps = run.schedule["core"]["steps"]
    for _ in range(MOST_COMMITS):
        if any(statement in step for step in steps):
            return
        await idle(run)


async def _until_shown(
    state: _Payouts, found: list[OurTransfer | OurConversion]
) -> list[OurTransfer | OurConversion]:
    """Those of `found` that need nobody any more, once there is one; else all."""
    for _ in range(MOST_COMMITS):
        still = {each.id for each in await _stuck(state)}
        shown = [each for each in found if each.id not in still]
        if shown:
            return shown
        await idle(state.run)
    return found


async def _sees_to_it(
    state: _Payouts,
    visit: Literal["gives up", "looks again"],
    rng: random.Random,
    first: bool,
) -> None:
    """`first`: on a page opened before our bank could show any. One time in two it
    shows one before they press the button of that one."""
    found = list(state.stuck) if first else await _stuck(state)
    if visit == "looks again":
        async with await open_ours(state.run) as conn:
            found.extend(await transfers_sent(conn))
    if not found:
        return
    if first and rng.random() < 0.5:
        found = await _until_shown(state, found)
    stuck = rng.choice(found)
    step = "give-up" if visit == "gives up" else "look-again"
    match stuck:
        case OurTransfer():
            note = await press_transfer(state.paying, stuck, step)
        case OurConversion():
            note = await press_conversion(state.paying, stuck, step)
    if visit == "gives up" and state.scene == "it is given up as our bank shows it":
        if "nothing done" in note:
            state.met.add("given up after our bank showed it")
        else:
            state.met.add("given up before our bank showed it")


async def _links(state: _Payouts, rng: random.Random, first: bool) -> None:
    """`first`: what the entry is, on a page opened before the rule could match it;
    another time whatever the page offers."""
    if first:
        offered = state.offered
    else:
        async with await open_ours(state.run) as conn:
            offered = await links_offered(conn, state.paying)
    if not offered:
        return
    note = await press_link(state.paying, rng.choice(offered))
    if not first:
        return
    if note == "linked":
        state.met.add("linked before the rule matched it")
    else:
        state.met.add("linked after the rule matched it")


async def _looks_for_money(state: _Payouts, rng: random.Random) -> None:
    async with await open_ours(state.run) as conn:
        funding = await payouts_waiting(conn, PayoutState.FUNDING)
    if funding:
        await press_look_for_money(state.paying, rng.choice(funding).id)


async def _changes_the_account(state: _Payouts, rng: random.Random) -> None:
    merchant_id = rng.choice(state.paying.merchants)
    async with await open_ours(state.run) as conn:
        numbers = await next_numbers(conn, merchant_id)
    currency = rng.choice((Currency.SGD, Currency.VND))
    await press_destination(state.paying, merchant_id, numbers.destination, currency)


async def _asks_units_back(state: _Payouts, rng: random.Random) -> None:
    state.keys += 1
    answer = await state.paying.setup.wired.control.post(
        "http://mor/v1/refunds",
        json={
            "order_id": order_public_id(rng.choice(state.orders)),
            "reason": "withdrawal",
            "lines": [{"line": 0, "quantity": 1}],
        },
        headers={**state.auth, "idempotency-key": f"k-{state.keys}"},
    )
    assert answer.status_code in (201, 409, 422), answer.text


async def _visits(
    state: _Payouts, visit: Visit, rng: random.Random, first: bool
) -> None:
    match visit:
        case "approves" | "refuses":
            await _decides(state, visit, rng)
        case "gives up" | "looks again":
            await _sees_to_it(state, visit, rng, first)
        case "links an entry":
            await _links(state, rng, first)
        case "looks for money":
            await _looks_for_money(state, rng)
        case "changes the account":
            await _changes_the_account(state, rng)
        case "asks units back":
            await _asks_units_back(state, rng)


# --- the scenes -------------------------------------------------------------------


def _plan(scene: Scene, rng: random.Random) -> Plan:
    """The rail's wiring is drawn, but for what the scene needs."""
    paid_in = rng.choice((Currency.SGD, Currency.SGD, Currency.VND))
    drawn = Plan(
        paid_in=paid_in,
        guard=rng.choice((KEYED, DuplicateGuard.NONE)),
        mode=rng.choice(tuple(RailStatusMode)),
        settles_later=rng.choice((False, True)),
        holds=rng.choice(("plenty", "for one", "dollars")),
        most_minor=rng.choice((None, None, 3_000)),
        reserve_bps=rng.choice((0, 1_000)),
        minimum_minor=1_000,
        orders=rng.choice(((1,), (1, 1), (2, 1))),
        claimed=False,
        begins="waiting",
        bank_faults=(),
    )
    match scene:
        case "two payouts gather at one account":
            holds = rng.choice(("for one", "for one", "dollars"))
            return replace(drawn, orders=(1, 1), holds=holds, begins="approved")
        case "its run reads as its return is refunded":
            begins = rng.choice(("due", "nearly due", "nearly due"))
            return replace(drawn, claimed=True, begins=begins)
        case "it is approved by two at once" | "it is refused as it is approved":
            return replace(drawn, orders=(1,))
        case "it is given up as our bank shows it":
            return replace(
                drawn, guard=DuplicateGuard.NONE, holds="plenty", begins="lost"
            )
        case "its entry is linked as the rule matches it":
            return replace(drawn, orders=(1,), holds="plenty", begins="sent")
        case "the rail names it as our bank shows it":
            return replace(
                drawn, holds="plenty", begins="approved", bank_faults=("rail_id_only",)
            )


async def _bank_read(conn: Connection, state: _Payouts) -> None:
    """The bank booked what is pending and we read it, and no more."""
    await book_banks(state.paying)
    move_clock(state.run, BANK_LOOKS)
    await run_only(conn, state.paying.world, DECODING)


async def _set(conn: Connection, state: _Payouts) -> None:
    """From where `start_paying` left it to where the scene's steps are due at once."""
    paying = state.paying
    world = paying.world
    match state.scene:
        case (
            "two payouts gather at one account"
            | "it is approved by two at once"
            | "it is refused as it is approved"
        ):
            pass
        case "its run reads as its return is refunded":
            for claim in await claims_open(conn):
                assert await approve_open_claim(conn, paying, claim)
            await books_but(conn, world, (*RUN_ONLY, ConsumerName.RETURN_REFUND))
        case "it is given up as our bank shows it":
            for transfer in await our_transfers(conn, "needs_person"):
                await a_transfer_arrives_late(paying, transfer)
            # They are the rail's own first calls, and still waited for.
            await _bank_read(conn, state)
            state.stuck = [
                *await our_transfers(conn, "needs_person"),
                *await our_conversions(conn, "needs_person"),
            ]
        case "its entry is linked as the rule matches it":
            await _bank_read(conn, state)
            offered = await links_offered(conn, paying)
            right = [link for link in offered if link.what.startswith("transfer:")]
            state.offered = right or offered
        case "the rail names it as our bank shows it":
            await run_only(conn, world, (ConsumerName.PAYOUT_FUND,))
            for candidate in await _due(conn, state, ConsumerName.RAIL_TRANSFER_CREATE):
                await crash_around_a_call(
                    candidate,
                    True,
                    paying.setup.wired.http,
                    state.network,
                    state.run.clock[0],
                    world.rng,
                )
            await _bank_read(conn, state)


async def _due(
    conn: Connection, state: _Payouts, consumer: ConsumerName
) -> list[Candidate]:
    found = await find_candidates(conn, state.run.clock[0], 100)
    return [each for each in found if each.consumer == consumer]


async def _orders(conn: Connection, setup: Setup) -> list[OrderId]:
    found = await all_values(
        conn,
        "SELECT o.id FROM order_ o JOIN checkout_session s ON s.id = o.session_id"
        " WHERE s.merchant_id = %(merchant)s ORDER BY o.id, s.id",
        {"merchant": setup.shop.merchant_id},
        uuid.UUID,
    )
    return [OrderId(order) for order in found]


# --- the driver ---------------------------------------------------------------------


async def _a_transfer_goes_on(state: _Payouts) -> None:
    async with await open_ours(state.run) as conn:
        found = await transfers_there(conn)
    if not found:
        return
    theirs = state.rng.choice(found)
    outcome = state.rng.choice(next_outcomes(theirs))
    await end_transfer(state.paying, theirs.id, outcome, state.rng.choice(RAIL_PUSHES))


async def _what_was_given_up_is_made(state: _Payouts) -> None:
    async with await open_ours(state.run) as conn:
        found = [
            *await our_transfers(conn, "given_up"),
            *await our_conversions(conn, "given_up"),
        ]
    unmade = [each for each in found if each.made == 0]
    if not unmade:
        return
    given_up = state.rng.choice(unmade)
    match given_up:
        case OurTransfer():
            await a_transfer_arrives_late(state.paying, given_up)
        case OurConversion():
            await a_conversion_arrives_late(state.paying, given_up)


async def _a_bank_opens(state: _Payouts) -> None:
    async with await open_ours(state.run) as conn:
        found = await dispute_actions.disputable(conn)
    if found:
        disputed = state.rng.choice(found)
        await dispute_actions.open_dispute(
            state.paying.world,
            disputed.id,
            disputed.room,
            dispute_actions.REASONS[0],
            "dispute",
            "with_notice",
            "once",
        )


async def _a_bank_goes_on(state: _Payouts) -> None:
    async with await open_ours(state.run) as conn:
        there = await dispute_actions.disputes_there(conn)
    movable = [each for each in there if dispute_actions.next_outcomes(each)]
    if movable:
        theirs = state.rng.choice(movable)
        outcome = state.rng.choice(dispute_actions.next_outcomes(theirs))
        await dispute_actions.bank_moves(
            state.paying.world, theirs.id, outcome, "with_notice", "once"
        )


async def _act(state: _Payouts, action: str) -> None:
    rng = state.rng
    paying = state.paying
    match action:
        case "a transfer goes on":
            await _a_transfer_goes_on(state)
        case "the rail settles its conversions":
            await settle_conversions(paying)
        case "the rail sends everything again":
            await send_rail_events_again(paying)
        case "the rail's next call goes wrong":
            await script_rail_fault(paying, rng.choice(RAIL_FAULTS))
        case "the bank gets a movement wrong":
            await script_bank_fault(paying, rng.choice(RAIL_BANK_FAULTS))
        case "the bank books":
            await book_banks(paying)
            move_clock(state.run, BANK_LOOKS)
        case "what was given up is made":
            await _what_was_given_up_is_made(state)
        case "money is put there":
            await top_up(paying.setup, paying.rail, SOME_MONEY)
        case "the month turns":
            async with await open_ours(state.run) as conn:
                await month_turns(conn, paying)
            move_clock(state.run, timedelta())
        case "a claim is approved":
            async with await open_ours(state.run) as conn:
                claims = await claims_open(conn)
                if claims:
                    await approve_open_claim(conn, paying, claims[0])
        case "a bank opens a dispute":
            await _a_bank_opens(state)
        case "a bank goes on":
            await _a_bank_goes_on(state)
        case "the psp cuts a settlement":
            await cut(paying.world)
        case "the clock passes the rail's interval":
            move_clock(state.run, RAIL_POLLS)
        case "the clock passes the bank's interval":
            move_clock(state.run, BANK_LOOKS)
        case "a worker dies at its call":
            state.network.crash_next = rng.choice(("before_send", "after_answer"))
        case "a local step crashes":
            await a_local_step_crashes(state.run, rng, PAYOUT_LOCAL_STEPS)
        case "a fact met again":
            await a_fact_is_met_again(state.run, rng, PAYOUT_LOCAL_STEPS)
        case "a due fact met twice":
            if await a_due_fact_is_met_twice(
                state.run, rng, rng.choice(PAYOUT_LOCAL_STEPS)
            ):
                state.met.add("a due fact met twice")
        case _:
            raise AssertionError(f"unknown action {action!r}")


async def _drive(state: _Payouts, actions: Sequence[str]) -> None:
    if state.scene == "its run reads as its return is refunded":
        # Where it began just before the 1st, the run comes due in the middle of the
        # refund's transaction, or right after it.
        if state.rng.random() < 0.5:
            await _until_committed(state.run, REFUND_BEGUN)
        else:
            steps = state.run.schedule["core"]["steps"]
            for _ in range(MOST_HEAD_START):
                if any(REFUND_BEGUN in step for step in steps[-50:]):
                    break
                await postgresql_scheduler.gate(state.run.schedule, "turn: the 1st")
        move_clock(state.run, NEARLY)
    for action in actions:
        await postgresql_scheduler.gate(state.run.schedule, f"turn: {action}")
        await _act(state, action)
    await until_people_left(state.run)
    state.network.crash_next = None
    await drain(state.run, 3)


# --- the run --------------------------------------------------------------------


async def _every_moment(state: _Payouts, conn: Connection) -> None:
    await check_every_moment(conn)  # its first read fixes the snapshot
    await check_refunds(conn, ())
    await check_disputes(conn, state.network.arrived, True)
    await check_payouts(conn, state.paying.late, state.since)
    await check_bank_matches(conn, {})


async def _drain_and_check(state: _Payouts, seed: int) -> None:
    """By one worker, on connections of its own: the schedule is over."""
    clock = state.run.clock
    ids = parallel_run.seeded(seed, "drain")
    wired = wire(TEST_URL, lambda: clock[0], lambda: ids)
    wired.network.arrived.update(state.network.arrived)
    world = replace(
        state.paying.world,
        http=wired.http,
        control=wired.control,
        network=wired.network,
        rng=ids,
    )
    setup = replace(state.paying.setup, wired=wired, rng=ids)
    paying = replace(state.paying, setup=setup, world=world)
    async with wired.http, wired.control:
        async with await connect(TEST_URL) as conn:
            await drain_payouts(conn, paying)
            await check_every_action(conn)
            await check_refunds(conn, ())
            await check_disputes(conn, wired.network.arrived, True)
            await check_payouts(conn, paying.late, state.since)
            await check_bank_matches(conn, {})
            await check_drained(conn)
            await check_refunds_drained(conn, ())
            await check_settlement_drained(conn)
            await check_disputes_drained(conn)
            await check_bank_drained(conn, {})
            await check_payouts_drained(conn)
            await check_one_run_is_scheduled(conn)
            await check_moments(conn, RUN_START, clock[0])


async def _reached(state: _Payouts) -> set[str]:
    async with await connect(TEST_URL) as conn:
        reached = await payouts_reached(conn)
        if state.scene == "its run reads as its return is refunded":
            released = await has_row(
                conn,
                """
                SELECT 1 FROM merchant_payout_order o
                JOIN merchant_payout p ON p.id = o.payout_id
                JOIN return_request q ON q.order_id = o.order_id
                JOIN merchant_payout_run r ON r.id = p.run_id
                WHERE r.month = %(month)s AND r.number = 1
                """,
                {"month": (state.since + NEARLY).date()},
            )
            if released:
                reached.add("released once its return was refunded")
            else:
                reached.add("held as its return was not refunded")
    reached |= run_reached(state.run)
    return (reached | state.met) & set(MILESTONES)


async def _make_state(
    run: Run, setup: Setup, scene: Scene, rng: random.Random
) -> _Payouts:
    """Before the tasks start; see the module's docstring."""
    plan = _plan(scene, rng)
    world = Refunding(
        http=setup.wired.http,
        control=setup.wired.control,
        network=setup.wired.network,
        clock=run.clock,
        rng=setup.rng,
        shop=setup.shop,
        keyed=True,
        late=set(),
    )
    async with await open_ours(run) as conn:
        paying = await make_paying(conn, setup, world, quote_market(), plan)
        await start_paying(conn, paying, plan)
        state = _Payouts(
            run=run,
            network=setup.wired.network,
            paying=paying,
            rng=rng,
            auth=await merchant_auth(setup),
            scene=scene,
            orders=await _orders(conn, setup),
            keys=0,
            deciding=0,
            stuck=[],
            offered=[],
            since=run.clock[0],
            met=set(),
        )
        await _set(conn, state)
        state.since = run.clock[0]
    return state


async def _one_run(seed: int) -> parallel_run.Ended:
    """The seed decides every step: the wiring, the scene, what each task picks, the
    turns and the ids."""
    rng = parallel_run.seeded(seed, "picks")
    actions = rng.choices(ACTIONS, k=rng.randint(LEAST_ACTIONS, MOST_ACTIONS))
    scene = rng.choice(SCENES)
    async with started(seed, people=True) as live:
        run = live.run
        wired = live.wired
        ids = stream(run)
        shop = await make_shop(
            TEST_URL,
            wired.control,
            Wiring(
                status_mode=StatusMode.PUSH_FAT,
                capture_mode=CaptureMode.SALE,
                guard=KEYED,
                settlement_mode=SettlementMode.API,
            ),
            ids,
        )
        quoted = await quoted_session(
            TEST_URL, shop.merchant_id, SGD_PRICE, ids, run.clock[0]
        )
        setup = Setup(
            url=TEST_URL,
            wired=wired,
            clock=run.clock,
            shop=shop,
            session_id=quoted.session_id,
            option=quoted.option,
            rng=ids,
        )
        state = await _make_state(run, setup, scene, rng)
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
        return parallel_run.Ended(run.schedule["core"]["steps"], await _reached(state))


def test_payouts_run_concurrently_and_each_is_paid_once(
    migrated_test_database: str,
    hypothesis_profile: Profile,
) -> None:
    parallel_run.run_seeds(
        "payout-runs",
        MILESTONES,
        _one_run,
        examples=examples(hypothesis_profile, 10),
        reach_dir=reach.REACH_DIR,
    )


def test_a_payout_run_replays_the_same_steps_twice(
    migrated_test_database: str,
) -> None:
    assert_replays(_one_run)
