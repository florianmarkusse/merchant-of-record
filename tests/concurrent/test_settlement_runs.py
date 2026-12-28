"""Settlement with the bank under real concurrency (docs/design-architecture.md
§10, layer 3): what the serial settlement fuzzer cannot show, such as two steps
taking the attempt and its lines in opposite orders, two matches of one credit,
or a person linking a credit while the rule matches it.

A run starts with four quoted sessions of one shop, two to four of them paid by
card and approved at the PSP, each then cut into a batch of its own (with a
fault, maybe): several payouts and several credits are open at once, which a
double match needs. For each, the seed draws whether our books have caught up
with the payment, its news is still to be handled, or its webhook was lost, so
settlement can get ahead of the order. The account's wiring and its settlement
mode are drawn, and whether the bank has booked its day. In half the runs every
document is read before the tasks start, and the workers meet the bookings and
the matches all at once; in the others they fetch and decode it first.

Then up to eight workers, a monitor and the driver. The driver's actions, drawn
from the seed: a buyer pays; the PSP releases a payment, cuts a settlement (with
faults) or sends its events again; the bank books its day; a person opens the
bank page and links a credit to a payout, right or wrong, once or twice; a
settlement or bank read fails; the next connection refused; the next worker to
call out dies; a settlement or bank step crashes before its commit, or meets its
handled fact again beside the workers; the clock moves, or passes the readers'
interval.

The monitor checks, one snapshot at a time, the payment, settlement and bank
rules (payment_checks.py), each match one the rule may make or a person made.
After the driver, faults off: every buyer pays and every payment is released,
one last clean cut, the bank's last day, both read; drained. Then the serial
fuzzer's drained checks, no delivery raised and no advisory lock held.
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
from postgresql_kit.rows import has_row, one_value

from mor.bank.accounts import create_bank_account, set_payout_destination
from mor.bank.entries import PspPayout
from mor.bank.fetch import start_reading
from mor.bank.port import BankProvider
from mor.bank.review import entries_of, linkable
from mor.db.connect import Connection, connect
from mor.dev_vendors.bank import BANK_FAULTS, BankFault
from mor.dev_vendors.psp import CUT_FAULTS, RECONCILIATION_DELAY, CutFault
from mor.ids import BankAccountId, BankEntryId, PspAccountId, SettlementPayoutId
from mor.messaging.guard import DuplicateGuard
from mor.messaging.routing import ConsumerName
from mor.money.currency import Currency
from mor.provider_accounts import ProviderAccountKind
from mor.psp.port import CaptureMode, SettlementMode, StatusMode
from mor.settlement.fetch import start_settlement_reading
from tests.budget import Profile, examples
from tests.concurrent.actions import (
    a_fact_is_met_again,
    a_local_step_crashes,
    all_paid,
    press_pay,
    release_payment,
    run_all_but,
    the_psp_releases_a_payment,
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
    until_quiet,
)
from tests.flow import reach
from tests.flow.payment_checks import (
    CreditLink,
    check_bank_drained,
    check_bank_matches,
    check_drained,
    check_every_action,
    check_every_moment,
    check_settlement_drained,
)
from tests.flow.settlement_checks import (
    SETTLEMENT_STEPS,
    credit_before_payout,
    lines_waiting,
    read_faults_off,
    settlement_reached,
)
from tests.helpers import (
    TEST_URL,
    VENDOR_TIMEOUT,
    RefusingTransport,
    empty_tables,
    wire,
)
from tests.payments.support import (
    ACTOR,
    SGD_PRICE,
    QuotedSession,
    Wiring,
    make_shop,
    quoted_session,
)
from tests.run_clock import RUN_START, check_moments


SESSIONS = 4
# How many of them are paid before the tasks start, at least.
LEAST_PAID = 2
# How many actions one run takes, at least and at most.
LEAST_ACTIONS = 20
MOST_ACTIONS = 40
# The seeds the replay test runs twice.
REPLAYED = (0, 1)
BANK = "bank-sgd"
# How often a person looks for a credit to link before giving up.
PAGE_LOOKS = 30
SAME_SITE = {"origin": "http://mor"}
ENTRIES_SHOWN = 100
READ_FAULTS = ("fail_500", "fail_500_after_work", "timeout_after_work")
BANK_READ_FAULTS = ("fail_500", "timeout")
STEPS = (*SETTLEMENT_STEPS, ConsumerName.PSP_INBOX_DECODE, ConsumerName.ORDER_CREATE)
# How often the driver waits for news before an action. A reader's chain of
# calls is one task, which stands aside at each answer: a driver that never
# waited was through its actions before the first report was read.
WAITS = (0, 0, 1, 2, 4)
# What waits for the tasks: a line and its order booked by two workers at once,
# and one bank account's credits and payouts matched by several.
WITHHELD = (ConsumerName.SETTLEMENT_LINE_BOOK, ConsumerName.BANK_ENTRY_MATCH)
# What our books know of a payment made before the tasks start: all of it, a
# webhook still to handle, or nothing, so that its settled line asks for it.
NEWS = ("handled", "waiting", "lost")
# What the driver does, the likelier the more often it is listed.
ACTIONS = (
    "a buyer pays",
    "a buyer pays",
    "the psp releases a payment",
    "the psp releases a payment",
    "the psp cuts a settlement",
    "the psp cuts a settlement",
    "the psp cuts a settlement",
    "the psp sends everything again",
    "the bank books its day",
    "the bank books its day",
    "the bank books its day",
    "a person links a credit",
    "a person links a credit",
    "a person links a credit",
    "a settlement read fails",
    "a bank read fails",
    "a connection refused",
    "a worker dies at its call",
    "a step crashes",
    "a step crashes",
    "a fact met again",
    "a fact met again",
    "the clock moves",
    "the clock moves",
    "the clock passes the interval",
    "the clock passes the interval",
    "the clock passes the interval",
)
MILESTONES = (
    "several lines booked",
    "a payout balanced",
    "a payout open: its net is off",
    "a balance transfer counted",
    "a credit matched to its payout",
    "a credit left for a person",
    "exception: unknown_reference",
    "exception: amount_differs",
    "exception: settled_twice",
    "exception: unknown_type",
    # Seen by the monitor while they last.
    "a line waited for its order",
    "a credit in suspense before its payout",
    # A person on the staff page, beside the workers.
    "a person linked a credit",
    "a link refused: sent twice",
    "a link refused: the rule matched while the page was read",
    "a worker died at its call",
    "a task paused at a lock",
)


@dataclass(frozen=True)
class SettlementRun:
    steps: list[str]
    reached: set[str]


@dataclass(kw_only=True)
class _Settlement:
    """One run: what its tasks share, its accounts and its sessions."""

    run: Run
    network: RefusingTransport
    control: httpx2.AsyncClient
    rng: random.Random
    guard: DuplicateGuard
    interval: timedelta  # both readers'
    bank_id: BankAccountId
    sessions: list[QuotedSession]
    # What a person linked, as the driver saw it accepted.
    links: dict[BankEntryId, SettlementPayoutId]
    # The link on its way: committed or not, the driver has no answer yet.
    sending: CreditLink | None
    met: set[str]


@dataclass(frozen=True)
class _BankPage:
    """What the staff page offers a person: the credits nothing explains and
    the payouts not matched yet."""

    entries: list[BankEntryId]
    payouts: list[SettlementPayoutId]


# --- the driver's actions -------------------------------------------------------


async def _cut(
    state: _Settlement, faults: Sequence[CutFault], bank_faults: Sequence[BankFault]
) -> None:
    response = await state.control.post(
        "http://mor/_fake/psp/acct/settlements",
        json={"faults": list(faults), "bank_faults": list(bank_faults)},
    )
    assert response.status_code == 200, response.text


async def _cut_with_faults(state: _Settlement) -> None:
    """Half the cuts are clean at the PSP and half at the bank."""
    faults = state.rng.sample(CUT_FAULTS, state.rng.choice((0, 0, 1, 2)))
    bank_faults = state.rng.sample(BANK_FAULTS, state.rng.choice((0, 0, 1, 2)))
    await _cut(state, faults, bank_faults)


async def _book_at_bank(state: _Settlement) -> None:
    response = await state.control.post(f"http://mor/_fake/bank/{BANK}/book")
    assert response.status_code == 200, response.text


async def _send_everything_again(state: _Settlement, *, everything: bool) -> None:
    response = await state.control.post(
        "http://mor/_fake/psp/acct/events/redeliver", json={"all": everything}
    )
    assert response.status_code == 200, response.text


async def _a_settlement_read_fails(state: _Settlement) -> None:
    async with await open_ours(state.run) as conn:
        waiting = await one_value(
            conn, "SELECT count(*)::int FROM fake_vendor.psp_fake_fault_next", {}, int
        )
    if waiting < 2:
        response = await state.control.post(
            "http://mor/_fake/psp/faults",
            json={
                "account": "acct",
                "operation": "settlements",
                "fault": state.rng.choice(READ_FAULTS),
            },
        )
        assert response.status_code == 204, response.text


async def _a_bank_read_fails(state: _Settlement) -> None:
    response = await state.control.post(
        "http://mor/_fake/bank/faults",
        json={"account": BANK, "fault": state.rng.choice(BANK_READ_FAULTS)},
    )
    assert response.status_code == 204, response.text


async def _send_link(state: _Settlement, sent: CreditLink) -> None:
    """The form sent. Whatever the workers do meanwhile, it is taken once at
    most, and refused only for a match that stands."""
    state.sending = sent
    response = await state.control.post(
        f"http://mor/staff/bank/{state.bank_id}/entries/{sent.entry_id}/link",
        data={"what": f"payout:{sent.payout_id}"},
        headers=SAME_SITE,
    )
    state.sending = None
    assert response.status_code == 303, response.text
    if response.headers["location"].endswith("?note=linked"):
        assert sent.entry_id not in state.links, sent
        assert sent.payout_id not in state.links.values(), sent
        state.links[sent.entry_id] = sent.payout_id
        state.met.add("a person linked a credit")
        return
    if state.links.get(sent.entry_id) == sent.payout_id:
        state.met.add("a link refused: sent twice")
    async with await open_ours(state.run) as conn:
        matched = await has_row(
            conn,
            "SELECT 1 FROM bank_match"
            " WHERE entry_id = %(entry)s OR payout_id = %(payout)s LIMIT 1",
            {"entry": sent.entry_id, "payout": sent.payout_id},
        )
    assert matched, f"refused, but neither side is matched: {sent}"
    if sent.entry_id not in state.links and (
        sent.payout_id not in state.links.values()
    ):
        state.met.add("a link refused: the rule matched while the page was read")


async def _offered(state: _Settlement) -> _BankPage | None:
    """The bank page once it offers a credit and a payout, looked at again
    whenever there is news, as both are there only until the rule matches
    them."""
    for _ in range(PAGE_LOOKS):
        page = _BankPage([], [])
        async with await open_ours(state.run) as conn:
            for entry in await entries_of(conn, state.bank_id, ENTRIES_SHOWN):
                if entry.psp_payout is None and entry.amount_minor > 0:
                    page.entries.append(entry.id)
            for choice in await linkable(conn, state.bank_id):
                if isinstance(choice.named, PspPayout):
                    page.payouts.append(choice.named.payout_id)
        if page.entries and page.payouts:
            return page
        await idle(state.run)
    return None


async def _a_person_links_a_credit(state: _Settlement) -> None:
    """A person opens the bank page, reads it while the workers go on, and
    links a credit it offered to a payout it offered; the form may go out
    twice."""
    page = await _offered(state)
    if page is None:
        return
    sent = CreditLink(state.rng.choice(page.entries), state.rng.choice(page.payouts))
    twice = state.rng.randrange(3) == 2
    await answered(state.run)
    await _send_link(state, sent)
    if twice:
        await _send_link(state, sent)


async def _act(state: _Settlement, action: str) -> None:
    rng = state.rng
    match action:
        case "a buyer pays":
            await press_pay(state.run, rng.choice(state.sessions))
        case "the psp releases a payment":
            await the_psp_releases_a_payment(state.run, state.control, rng)
        case "the psp cuts a settlement":
            await _cut_with_faults(state)
        case "the psp sends everything again":
            await _send_everything_again(state, everything=True)
        case "the bank books its day":
            await _book_at_bank(state)
        case "a person links a credit":
            await _a_person_links_a_credit(state)
        case "a settlement read fails":
            await _a_settlement_read_fails(state)
        case "a bank read fails":
            await _a_bank_read_fails(state)
        case "a connection refused":
            state.network.refuse_next = min(state.network.refuse_next + 1, 2)
        case "a worker dies at its call":
            state.network.crash_next = rng.choice(("before_send", "after_answer"))
        case "a step crashes":
            await a_local_step_crashes(state.run, rng, STEPS)
        case "a fact met again":
            await a_fact_is_met_again(state.run, rng, STEPS)
        case "the clock moves":
            move_clock(state.run, timedelta(seconds=rng.randint(0, 600)))
        case "the clock passes the interval":
            move_clock(state.run, state.interval)
        case _:
            raise AssertionError(f"unknown action {action!r}")


# --- the deep start -------------------------------------------------------------


async def _start_with_batches(
    state: _Settlement, http: httpx2.AsyncClient, psp_account_id: PspAccountId
) -> None:
    """Before the tasks start: some buyers have paid, each payment cut and
    paid out on its own. In half the runs both readers have read it all, and
    what books the lines and matches the credits is due at once; in the others
    they look first when the tasks start."""
    run = state.run
    rng = state.rng
    paid = rng.randint(LEAST_PAID, SESSIONS)
    async with await open_ours(run) as conn:
        for session in state.sessions[:paid]:
            await press_pay(run, session)
            await run_all_but(run, conn, http, WITHHELD)
            waiting = await waiting_payments(conn)
            assert len(waiting) == 1, waiting
            how = rng.choice(NEWS)
            push = "bad_signature" if how == "lost" else "once"
            await release_payment(state.control, waiting[0], push)
            if how == "handled":
                # A polled account's look is due only later.
                move_clock(run, timedelta(minutes=1))
                await run_all_but(run, conn, http, WITHHELD)
            await _cut_with_faults(state)
        if rng.randrange(2) == 0:
            await _book_at_bank(state)
        async with transaction(conn):
            now = run.clock[0]
            await start_settlement_reading(
                conn, psp_account_id, ACTOR, now, stream(run)
            )
            await start_reading(conn, state.bank_id, ACTOR, now, stream(run))
        if rng.randrange(2) == 0:
            # In `api` mode a payout's lines are listed only after a while.
            move_clock(run, RECONCILIATION_DELAY)
            await run_all_but(run, conn, http, WITHHELD)


async def _open_bank(
    control: httpx2.AsyncClient,
    psp_account: str,
) -> None:
    """The account at the fake bank, and the PSP told to pay into it."""
    opened = await control.post(
        f"http://mor/_fake/bank/{BANK}/setup", json={"currency": "SGD"}
    )
    assert opened.status_code == 204, opened.text
    pointed = await control.post(
        f"http://mor/_fake/bank/{BANK}/destinations", json={"psp_account": psp_account}
    )
    assert pointed.status_code == 204, pointed.text


# --- the run --------------------------------------------------------------------


async def _links_made(
    conn: Connection, state: _Settlement
) -> dict[BankEntryId, SettlementPayoutId]:
    """The links a person made by this snapshot: those accepted, and the one
    being sent if it is committed. Other tasks take turns between its commit
    and its answer, as the handler closes its connection."""
    links = dict(state.links)
    sent = state.sending
    if sent is not None and await has_row(
        conn,
        "SELECT 1 FROM bank_match WHERE entry_id = %(entry)s"
        " AND payout_id = %(payout)s AND actor_kind = 'staff' LIMIT 1",
        {"entry": sent.entry_id, "payout": sent.payout_id},
    ):
        links[sent.entry_id] = sent.payout_id
    return links


async def _every_moment(state: _Settlement, conn: Connection) -> None:
    await check_every_moment(conn)
    await check_bank_matches(conn, await _links_made(conn, state))
    # Not rules: moments, seen only while they last.
    if await lines_waiting(conn):
        state.met.add("a line waited for its order")
    if await credit_before_payout(conn):
        state.met.add("a credit in suspense before its payout")


async def _drive(state: _Settlement, actions: Sequence[str]) -> None:
    run = state.run
    for action in actions:
        for _ in range(state.rng.choice(WAITS)):
            await idle(run)
        await postgresql_scheduler.gate(run.schedule, f"turn: {action}")
        await _act(state, action)
    # Faults off; a crash scripted and never met is dropped too.
    async with await open_ours(run) as conn, transaction(conn):
        await read_faults_off(conn)
    state.network.refuse_next = 0
    state.network.crash_next = None
    await _send_everything_again(state, everything=False)
    await all_paid(run, state.control, state.sessions)
    await drain(run, 10)
    # One last cut with no faults, so every run settles what it took, and the
    # bank's last day, so every credit is read.
    await _cut(state, [], [])
    await _book_at_bank(state)
    for _ in range(3):
        move_clock(run, state.interval)
        await until_quiet(run)


async def _check_drained(state: _Settlement) -> None:
    async with await connect(TEST_URL) as conn:
        await check_every_action(conn)
        await check_drained(conn)
        await check_settlement_drained(conn)
        await check_bank_matches(conn, state.links)
        await check_bank_drained(conn, state.links)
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
        await check_moments(conn, RUN_START, state.run.clock[0])


async def _reached(state: _Settlement) -> set[str]:
    reached = set(state.met)
    async with await connect(TEST_URL) as conn:
        reached |= await settlement_reached(conn)
    if postgresql_scheduler.waited_at_a_lock(state.run.schedule["core"]["steps"]):
        reached.add("a task paused at a lock")
    if state.run.crashes:
        reached.add("a worker died at its call")
    return reached & set(MILESTONES)


async def _one_run(seed: int) -> SettlementRun:
    """The seed decides every step: the wiring, the driver's actions and what
    each picks, the turns and the ids."""
    rng = parallel_run.seeded(seed, "picks")
    actions = rng.choices(ACTIONS, k=rng.randint(LEAST_ACTIONS, MOST_ACTIONS))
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
    guard = rng.choice((DuplicateGuard.VENDOR_CONSTRAINT, DuplicateGuard.NONE))
    try:
        shop = await make_shop(
            TEST_URL,
            wired.control,
            Wiring(
                status_mode=rng.choice(tuple(StatusMode)),
                capture_mode=rng.choice(tuple(CaptureMode)),
                guard=guard,
                settlement_mode=rng.choice(tuple(SettlementMode)),
            ),
            ids,
        )
        interval = shop.account.settlement_interval
        async with await connect(TEST_URL) as conn, transaction(conn):
            bank = await create_bank_account(
                conn,
                BANK,
                BankProvider.FAKE,
                ProviderAccountKind.FAKE,
                f"http://mor/_fake/bank/{BANK}",
                "FAKE-SGD-0001",
                Currency.SGD,
                clock[0],
                ids,
                VENDOR_TIMEOUT,
                interval,
            )
            await set_payout_destination(conn, shop.account.id, bank, clock[0])
        await _open_bank(wired.control, shop.account.name)
        sessions: list[QuotedSession] = []
        for _ in range(SESSIONS):
            sessions.append(
                await quoted_session(
                    TEST_URL, shop.merchant_id, SGD_PRICE, ids, clock[0]
                )
            )
        state = _Settlement(
            run=run,
            network=wired.network,
            control=wired.control,
            rng=rng,
            guard=guard,
            interval=interval,
            bank_id=bank.id,
            sessions=sessions,
            links={},
            sending=None,
            met=set(),
        )
        await _start_with_batches(state, wired.http, shop.account.id)

        async def every_moment(conn: Connection) -> None:
            await _every_moment(state, conn)

        async def drive() -> None:
            await _drive(state, actions)

        await run_concurrently(run, wired.http, every_moment, drive)
        await _check_drained(state)
        return SettlementRun(run.schedule["core"]["steps"], await _reached(state))
    except (AssertionError, psycopg.Error, scheduler.Finding) as error:
        error.add_note(parallel_run.last_steps(run.schedule["core"]["steps"]))
        raise
    finally:
        await wired.http.aclose()
        await wired.control.aclose()


def test_settlement_and_the_bank_run_concurrently_with_each_line_booked_once(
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
        "settlement-runs",
        MILESTONES,
        tally,
        one_round,
        examples=examples(hypothesis_profile, 20),
        reach_dir=reach.REACH_DIR,
    )


def test_a_settlement_run_replays_the_same_steps_twice(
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
