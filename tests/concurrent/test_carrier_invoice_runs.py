"""A carrier's bills under real concurrency (docs/design-carrier-invoices.md §9,
docs/design-architecture.md §10, layer 3): what the serial carrier-invoice-flow
cannot show, such as a match without the shipment's lock, or two people whose
decisions rest on each other.

A run starts with three paid orders of one shop. Every label is made at the carrier,
but the answers to one or two bookings are lost. The first bills are read, so the
lines of those labels wait in suspense, and what is ours is matched and its first
differences put on the merchant. Then a second bill for a parcel, a credit note, and
two files that hold the same two invoices in another order all wait to be read, and
the lost bookings to be sent again. Up to eight workers, a monitor, the driver and
two people at the staff pages start on that at once.

The driver cuts more bills and uploads them, alone, twice, or two in one file and
again the other way round; crashes a local step; hands a due or a handled fact to its
consumer beside the workers; and moves the clock. The people decide differences,
mostly of the shipment the other one just looked at: a charge changed while a credit
that rests on it is decided; both decide one case; they take an invoice's small ones;
and link or take a line whose label may be recorded at that moment. In one run in two
they also cancel an order, whose bill may be matched at that moment. Each reads the
page some turns before sending the form.

The monitor checks the rules of carrier_invoice_checks.py and cancel_checks.py, one
snapshot at a time.
Drained, every invoice uploaded is stored once as billed and every line of a label of
ours is explained. No delivery and no request raises: a double match that a key
refuses shows as a failed one.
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

from mor.carrier_invoices.records import VarianceBearer
from mor.db.connect import Connection, connect
from mor.dev_vendors.carrier_invoices import InvoiceFault
from mor.ids import CarrierAccountId, ShipmentId
from mor.messaging.guard import DuplicateGuard
from mor.messaging.routing import ConsumerName
from mor.messaging.worker import drain_once
from mor.psp.port import CaptureMode, StatusMode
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
    until_people_left,
)
from tests.flow import reach
from tests.flow.cancel_actions import ASKERS, ask, not_asked
from tests.flow.cancel_checks import check_cancellations, check_cancelled_drained
from tests.flow.carrier_invoice_actions import (
    CUTS,
    PRICES,
    Case,
    account_base,
    cases,
    cut_bills,
    decide_on,
    link_to,
    lose_a_booking_answer,
    make_billing_account,
    open_lines,
    parcels,
    take_as_ours,
    take_small_ones,
    upload_bills,
)
from tests.flow.carrier_invoice_checks import (
    INVOICE_REACHED,
    Uploaded,
    check_carrier_invoices,
    check_invoices_drained,
    invoices_reached,
)
from tests.flow.payment_checks import check_drained, check_every_action
from tests.helpers import ENV, KEYS, TEST_URL, empty_tables, wire
from tests.payments.support import Wiring, make_shop, quoted_session
from tests.run_clock import RUN_START, check_moments


ORDERS = 3
LEAST_ACTIONS = 6
MOST_ACTIONS = 14
LEAST_VISITS = 6
MOST_VISITS = 14
# The seeds the replay test runs twice; at least one pauses a task at a lock.
REPLAYED = (0, 1)
# How often a person looks for something to do before leaving it.
LOOKS = 6
# How many turns pass between the page and the form.
READING_TURNS = (0, 1, 1, 8)
STEPS = (
    ConsumerName.CARRIER_INVOICE_DECODE,
    ConsumerName.CARRIER_INVOICE_LINE_MATCH,
    ConsumerName.SHIPMENT_CANCEL_REFUND,
)
GUARDS = (DuplicateGuard.VENDOR_CONSTRAINT, DuplicateGuard.COMPENSABLE)
# The driver's.
ACTIONS = (
    "bills cut and uploaded",
    "bills cut and uploaded",
    "bills cut and uploaded",
    "a file uploaded again",
    "two in one file, both ways",
    "two in one file, both ways",
    "a local step crashes",
    "a fact met again",
    "a due line met twice",
    "a due line met twice",
    "the clock moves",
    "the clock moves",
)
# A person's.
VISITS = (
    "decides",
    "decides",
    "decides",
    "decides",
    "takes the small ones",
    "explains a line",
    "explains a line",
)
# In a run that cancels, one more of each of them.
CANCELS = "cancels an order"
MILESTONES = (
    *INVOICE_REACHED,
    "two files in another order",
    "a due line met twice",
    "small ones taken",
    "two people on one shipment",
    "decided meanwhile by the other",
    "a charge kept under a credit",
    "a line explained meanwhile",
    "a task paused at a lock",
)


@dataclass(frozen=True)
class InvoiceRun:
    steps: list[str]
    reached: set[str]


@dataclass(kw_only=True)
class _Bills:
    """One run: what its tasks share."""

    run: Run
    control: httpx2.AsyncClient
    rng: random.Random  # the driver's picks
    account_id: CarrierAccountId
    base: str
    cancels: bool  # orders are cancelled
    bills: list[Uploaded]  # what the carrier cut
    uploaded: list[Uploaded]
    looked_at: ShipmentId | None  # by whoever decided last
    met: set[str]


# --- the driver -----------------------------------------------------------------


async def _cut(state: _Bills, faults: Sequence[InvoiceFault]) -> list[Uploaded]:
    made = await cut_bills(state.control, state.base, faults)
    state.bills.extend(made)
    return made


async def _upload(state: _Bills, bills: Sequence[Uploaded]) -> None:
    await upload_bills(state.control, state.account_id, bills)
    state.uploaded.extend(bills)


async def _upload_both_ways(state: _Bills, rng: random.Random) -> None:
    """The same two invoices, in two files that disagree on their order: new ones,
    if two were cut and not sent, as only an insert waits for the other's."""
    known = {bill.body for bill in state.uploaded}
    fresh = [bill for bill in state.bills if bill.body not in known]
    among = fresh if len({bill.number for bill in fresh}) > 1 else state.bills
    first = rng.choice(among)
    others = [bill for bill in among if bill.number != first.number]
    if not others:
        return
    second = rng.choice(others)
    await _upload(state, [first, second])
    await _upload(state, [second, first])
    state.met.add("two files in another order")


async def _act(state: _Bills, action: str) -> None:
    rng = state.rng
    match action:
        case "bills cut and uploaded":
            for bill in await _cut(state, rng.choice(CUTS)):
                await _upload(state, [bill])
        case "a file uploaded again":
            await _upload(state, [rng.choice(state.bills)])
        case "two in one file, both ways":
            for _ in range(2):
                await _cut(state, ("second_bill",))
            await _upload_both_ways(state, rng)
        case "a local step crashes":
            await a_local_step_crashes(state.run, rng, STEPS)
        case "a fact met again":
            await a_fact_is_met_again(state.run, rng, STEPS)
        case "a due line met twice":
            if await a_due_fact_is_met_twice(
                state.run, rng, ConsumerName.CARRIER_INVOICE_LINE_MATCH
            ):
                state.met.add("a due line met twice")
        case "the clock moves":
            move_clock(state.run, timedelta(seconds=rng.randint(0, 180)))
        case _:
            raise AssertionError(f"unknown action {action!r}")


async def _drive(state: _Bills, actions: Sequence[str]) -> None:
    for action in actions:
        await postgresql_scheduler.gate(state.run.schedule, f"turn: {action}")
        await _act(state, action)
    await until_people_left(state.run)
    await drain(state.run, 10)


# --- the people -----------------------------------------------------------------


async def _reads(state: _Bills, rng: random.Random) -> None:
    for _ in range(rng.choice(READING_TURNS)):
        await postgresql_scheduler.gate(state.run.schedule, "turn: reads the page")


def _bearer(case: Case, rng: random.Random) -> VarianceBearer:
    """Mostly what makes the other's decision rest on this one: a charge the
    merchant bears is taken back, and any other put on it."""
    likely = VarianceBearer.OURS if case.borne_minor > 0 else VarianceBearer.MERCHANT
    return rng.choice((likely, likely, VarianceBearer.OURS, VarianceBearer.MERCHANT))


async def _found_cases(state: _Bills) -> list[Case]:
    for _ in range(LOOKS):
        async with await open_ours(state.run) as conn:
            found = await cases(conn)
        if found:
            return found
        await idle(state.run)
    return []


async def _decides(state: _Bills, rng: random.Random) -> None:
    found = await _found_cases(state)
    if not found:
        return
    same = [case for case in found if case.shipment_id == state.looked_at]
    if same and rng.randrange(4) != 0:
        state.met.add("two people on one shipment")
        # What an earlier decision can rest on, or be rested on.
        resting = [c for c in same if c.borne_minor > 0 or c.difference_minor < 0]
        found = resting or same
    case = rng.choice(found)
    state.looked_at = case.shipment_id
    await _reads(state, rng)
    note = await decide_on(state.control, case, _bearer(case, rng))
    if "decided meanwhile" in note:
        state.met.add("decided meanwhile by the other")
    if "decide that credit again first" in note:
        state.met.add("a charge kept under a credit")


async def _takes_the_small_ones(state: _Bills, rng: random.Random) -> None:
    found = await _found_cases(state)
    if not found:
        return
    case = rng.choice(found)
    await _reads(state, rng)
    if await take_small_ones(state.control, case, rng.choice(("1000", "9000000"))):
        state.met.add("small ones taken")


async def _explains_a_line(state: _Bills, rng: random.Random) -> None:
    async with await open_ours(state.run) as conn:
        lines = await open_lines(conn)
        shipments = await parcels(conn)
    if not lines:
        return
    line = rng.choice(lines)
    await _reads(state, rng)
    if rng.randrange(2) == 0:
        note = await link_to(state.control, line, rng.choice(shipments).id)
    else:
        note = await take_as_ours(state.control, line)
    if "explained already" in note or "matched by itself" in note:
        state.met.add("a line explained meanwhile")


async def _cancels_an_order(state: _Bills, rng: random.Random) -> None:
    async with await open_ours(state.run) as conn:
        found = await not_asked(conn)
        if found:
            await ask(
                conn,
                rng.choice(found).id,
                rng.choice(ASKERS),
                state.run.clock[0],
                stream(state.run),
            )


async def _visit(state: _Bills, rng: random.Random) -> None:
    visits: list[str] = []
    visits.extend(rng.choices(VISITS, k=rng.randint(LEAST_VISITS, MOST_VISITS)))
    if state.cancels:
        visits.insert(rng.randrange(len(visits)), CANCELS)
    for visit in visits:
        await postgresql_scheduler.gate(state.run.schedule, f"turn: {visit}")
        match visit:
            case "decides":
                await _decides(state, rng)
            case "takes the small ones":
                await _takes_the_small_ones(state, rng)
            case "explains a line":
                await _explains_a_line(state, rng)
            case "cancels an order":
                await _cancels_an_order(state, rng)
            case _:
                raise AssertionError(f"unknown visit {visit!r}")


# --- the run --------------------------------------------------------------------


async def _start(state: _Bills, http: httpx2.AsyncClient) -> None:
    """Before the tasks start; see the module's docstring."""
    rng = state.rng
    async with await open_ours(state.run) as conn:
        for _ in range(rng.choice((1, 1, 2))):
            await lose_a_booking_answer(state.control)
        await run_all_but(state.run, conn, http, (ConsumerName.CARRIER_BOOK,))
        # The bookings themselves, which an answer lost puts off.
        await drain_once(conn, http, ENV, KEYS, state.run.clock[0], stream(state.run))
        for bill in await _cut(state, ()):
            await _upload(state, [bill])
        await run_all_but(state.run, conn, http, ())
        for case in await cases(conn):
            if case.difference_minor > 0 and rng.randrange(3) != 0:
                await decide_on(state.control, case, VarianceBearer.MERCHANT)
        faults: InvoiceFault
        for faults in ("credit_note", "second_bill"):
            for bill in await _cut(state, (faults,)):
                await _upload(state, [bill])
        if rng.randrange(2) == 0:
            # Read, so that people find the credit beside the charge.
            await run_all_but(state.run, conn, http, ())
        for _ in range(2):
            await _cut(state, ("second_bill",))
        await _upload_both_ways(state, rng)
    # Past the wait of the bookings nobody answered: they are due with the rest.
    move_clock(state.run, timedelta(minutes=5))


async def _check_drained(state: _Bills) -> None:
    async with await connect(TEST_URL) as conn:
        await check_every_action(conn)
        await check_drained(conn)
        await check_carrier_invoices(conn)
        await check_invoices_drained(conn, state.uploaded)
        await check_cancellations(conn)
        await check_cancelled_drained(conn)
        await check_moments(conn, RUN_START, state.run.clock[0])


async def _reached(state: _Bills) -> set[str]:
    async with await connect(TEST_URL) as conn:
        reached = await invoices_reached(conn)
    if postgresql_scheduler.waited_at_a_lock(state.run.schedule["core"]["steps"]):
        reached.add("a task paused at a lock")
    return (reached | state.met) & set(MILESTONES)


async def _one_run(seed: int) -> InvoiceRun:
    """The seed decides every step: the start, what each task picks, the turns and
    the ids."""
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
    try:
        shop = await make_shop(
            TEST_URL,
            wired.control,
            Wiring(
                status_mode=StatusMode.PUSH_FAT,
                capture_mode=CaptureMode.SALE,
                guard=DuplicateGuard.VENDOR_CONSTRAINT,
            ),
            ids,
        )
        guard = rng.choice(GUARDS)
        state = _Bills(
            run=run,
            control=wired.control,
            rng=rng,
            account_id=await make_billing_account(TEST_URL, guard, clock[0], ids),
            base=account_base(guard),
            cancels=rng.randrange(2) == 0,
            bills=[],
            uploaded=[],
            looked_at=None,
            met=set(),
        )
        for _ in range(ORDERS):
            quoted = await quoted_session(
                TEST_URL, shop.merchant_id, rng.choice(PRICES), ids, clock[0]
            )
            await press_pay(run, quoted)
        async with await open_ours(run) as conn:
            await drain_once(conn, wired.http, ENV, KEYS, clock[0], ids)
            waiting = await waiting_payments(conn)
        assert len(waiting) == ORDERS
        for payment_id in waiting:
            await release_payment(wired.control, payment_id, "once")
        await _start(state, wired.http)

        async def every_moment(conn: Connection) -> None:
            await check_carrier_invoices(conn)
            await check_cancellations(conn)

        async def drive() -> None:
            await _drive(state, actions)

        async def visit(picks: random.Random) -> None:
            await _visit(state, picks)

        await run_concurrently(run, wired.http, every_moment, drive, visit)
        await _check_drained(state)
        return InvoiceRun(run.schedule["core"]["steps"], await _reached(state))
    except (AssertionError, psycopg.Error, scheduler.Finding) as error:
        error.add_note(parallel_run.last_steps(run.schedule["core"]["steps"]))
        raise
    finally:
        await wired.http.aclose()
        await wired.control.aclose()


def test_bills_are_matched_and_decided_concurrently_and_each_once(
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
        "carrier-invoice-runs",
        MILESTONES,
        tally,
        one_round,
        examples=examples(hypothesis_profile, 20),
        reach_dir=reach.REACH_DIR,
    )


def test_a_carrier_invoice_run_replays_the_same_steps_twice(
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
