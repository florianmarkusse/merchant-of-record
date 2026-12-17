"""Shipments with tracking under real concurrency (docs/plan-architecture.md
§10, layer 3): what the serial shipment fuzzer cannot show, such as a
missing lock, a match reading rows it does not lock, or a webhook landing
inside a worker's step.

A run starts with sixteen quoted sessions of one shop over two carriers,
each with its own account: two of the three duplicate guards and two of
the three tracking modes, drawn from the seed, and a buyer in four whose
address the carrier refuses. Then eight workers, a monitor and the driver
run at once. The driver's actions, drawn from the seed: a buyer pays (or
presses pay again); the PSP releases a payment; the carrier releases a
label's next events, the rest, or a later step out of turn, pushed once,
twice or badly signed; failed pushes redelivered; a tracking page fetched;
a carrier fault scripted; the next connection refused; the next worker to
call out dies; a local step crashes before its commit; a handled fact met
again by its consumer, beside the workers; a person books a stuck shipment
again; the clock moves.

The monitor checks, one snapshot at a time, the payment rules
(payment_checks.py), the label rules per account (label_checks.py) and the
tracking rule (tracking_checks.py). After the driver, faults off: every
buyer pays (one whose quote lapsed is refused) and every payment is
released; drained; every stuck shipment
booked again and drained; failed pushes redelivered and every kept label's
page fetched; drained. Then the fuzzer's drained checks, per account, and
no delivery raised (a deadlock, a serialization failure or an unexpected
unique violation raises) and no advisory lock held.
"""

import asyncio
import random
from collections import Counter
from dataclasses import dataclass
from datetime import timedelta

import httpx2
from postgresql_kit.connection import transaction
from postgresql_kit.rows import one_value
from psycopg.rows import class_row

from mor.carriers.accounts import create_carrier_account
from mor.carriers.records import CarrierProvider, CarrierTrackingMode, PriceExpiry
from mor.checkout import addresses
from mor.db.connect import Connection, connect
from mor.fakes.carrier import SCRIPTS, Script
from mor.ids import (
    CarrierAccountId,
    CarrierCode,
    CheckoutSessionId,
    ServiceCode,
    ShipmentId,
)
from mor.messaging.delivery import Candidate
from mor.messaging.guard import DuplicateGuard
from mor.messaging.routing import Local, consumer_kind
from mor.messaging.worker import find_candidates
from mor.payments.flow import pay
from mor.provider_accounts import ProviderAccountKind
from mor.psp.port import CaptureMode, StatusMode
from mor.seed import carrier_flavour
from mor.shipments.flow import book_again
from mor.shipments.inbound import store_inbox
from tests.concurrent.run import (
    Run,
    drain,
    pause,
    run_concurrently,
    seeds,
)
from tests.flow import reach
from tests.flow.label_checks import check_labels, label_counts
from tests.flow.payment_checks import (
    check_drained,
    check_every_action,
    check_every_moment,
    crash_in_a_local_step,
    handled_locally,
    meet_again,
)
from tests.flow.tracking_checks import (
    check_events_routed,
    check_tracking_drained,
    tracking_reached,
)
from tests.helpers import (
    TEST_URL,
    VENDOR_TIMEOUT,
    RefusingTransport,
    carrier_faults_off,
    empty_tables,
    wire,
)
from tests.payments.support import (
    ACTOR,
    SG_ADDRESS,
    SGD_PRICE,
    Wiring,
    make_shop,
    quoted_session,
)
from tests.quote.fixtures import quote_market
from tests.run_clock import RUN_START, check_moments


SESSIONS = 16
ACTIONS = 200
WEBHOOK_SECRET = "whsec-carrier-concurrent"
REFUSED_ADDRESS = SG_ADDRESS | {addresses.LINE1: "REFUSE 1 Example Road"}
# The quote set's two services, each carried by a carrier of its own.
CARRIERS = (
    (CarrierCode("carrier"), ServiceCode("exp")),
    (CarrierCode("carrier_b"), ServiceCode("eco")),
)
SERVICES = (
    "exp,carrier,Express,VN,express,yes,5000,0.5,30,verified,,,,,,\n"
    "eco,carrier_b,Economy,VN,economy,no,5000,0.5,2,verified,,,,,,\n"
)
FAULTS = (
    ("book", "fail_500"),
    ("book", "fail_500_after_work"),
    ("book", "timeout_after_work"),
    ("find", "fail_500"),
    ("find", "timeout_after_work"),
    ("cancel", "fail_500"),
    ("cancel", "fail_500_after_work"),
    ("cancel", "timeout_after_work"),
)
GUARDS = (
    DuplicateGuard.VENDOR_CONSTRAINT,
    DuplicateGuard.COMPENSABLE,
    DuplicateGuard.NONE,
)
TRACKING_MODES = (
    CarrierTrackingMode.PUSH_FAT,
    CarrierTrackingMode.PUSH_THIN,
    CarrierTrackingMode.POLL,
)
PUSHES = ("once", "once", "twice", "bad_signature")
# The driver's actions and their weights.
ACTIONS_WEIGHED = {
    "a buyer pays": 3,
    "the psp releases a payment": 3,
    "the carrier releases events": 6,
    "failed pushes redelivered": 1,
    "a page fetched": 2,
    "a fault scripted": 1,
    "a connection refused": 1,
    "a worker dies at its call": 1,
    "a local step crashes": 1,
    "a fact met again": 1,
    "a person books again": 1,
    "the clock moves": 2,
}
MILESTONES = (
    "shipment_label_booked",
    "shipment_label_failed",
    "shipment_needs_person",
    "shipment_booking_retried",
    "an event before its label was ours, matched",
    "matched by both sides",
    "an extra label's event kept unmatched",
    "a worker died at its call",
)
TALLY: Counter[str] = Counter()


@dataclass(frozen=True, kw_only=True)
class _Account:
    id: CarrierAccountId
    guard: DuplicateGuard
    mode: CarrierTrackingMode
    base: str  # the fake's account, under its flavour


@dataclass(frozen=True, kw_only=True)
class _Session:
    id: CheckoutSessionId
    option: str
    refused: bool  # the buyer's address is one the carrier refuses


@dataclass(kw_only=True)
class _Shipments:
    """One run: what its tasks share, its accounts and its sessions."""

    run: Run
    network: RefusingTransport
    control: httpx2.AsyncClient
    rng: random.Random
    accounts: list[_Account]
    sessions: list[_Session]


# --- the deep start -------------------------------------------------------------


async def _make_accounts(
    rng: random.Random, control: httpx2.AsyncClient, ids: random.Random
) -> list[_Account]:
    """One account per carrier, two guards and two tracking modes apart."""
    guards = rng.sample(GUARDS, 2)
    modes = rng.sample(TRACKING_MODES, 2)
    accounts: list[_Account] = []
    for (carrier, _), guard, mode in zip(CARRIERS, guards, modes, strict=True):
        base = f"http://mor/_fake/carrier/{carrier_flavour(guard)}/{carrier}"
        async with await connect(TEST_URL) as conn, transaction(conn):
            account_id = await create_carrier_account(
                conn,
                carrier,
                CarrierProvider.FAKE,
                ProviderAccountKind.FAKE,
                base,
                VENDOR_TIMEOUT,
                timedelta(hours=24),
                PriceExpiry.CARRIER_FIRST,
                RUN_START,
                ids,
                book_guard=guard,
                tracking_mode=mode,
                webhook_secret=WEBHOOK_SECRET,
            )
        match mode:
            case CarrierTrackingMode.PUSH_FAT | CarrierTrackingMode.PUSH_THIN:
                subscribed = await control.post(
                    f"{base}/webhooks",
                    json={
                        "url": f"http://mor/webhooks/carrier/{account_id}",
                        "secret": WEBHOOK_SECRET,
                        "payload": (
                            "fat" if mode == CarrierTrackingMode.PUSH_FAT else "thin"
                        ),
                    },
                )
                assert subscribed.status_code == 204, subscribed.text
            case CarrierTrackingMode.POLL:
                pass
        accounts.append(_Account(id=account_id, guard=guard, mode=mode, base=base))
    return accounts


# --- the driver's actions -------------------------------------------------------


async def _pay(state: _Shipments, session: _Session) -> None:
    """A buyer presses pay. On a session paying already, or whose quote
    lapsed, it is refused as a value, and nothing is committed but what
    `pay` made."""
    async with await connect(TEST_URL) as conn, transaction(conn):
        await pay(
            conn,
            session.id,
            session.option,
            "card",
            "http://mor/c/back",
            ACTOR,
            state.run.clock[0],
            state.run.rng,
        )


async def _waiting_payments(conn: Connection) -> list[str]:
    cur = await conn.execute(
        "SELECT id FROM fake_vendor.psp_fake_payment"
        " WHERE status = 'requires_action' ORDER BY id"
    )
    found: list[str] = []
    for row in await cur.fetchall():
        found.append(str(row[0]))
    return found


async def _release_payment(state: _Shipments, payment_id: str, push: str) -> None:
    response = await state.control.post(
        f"http://mor/_fake/psp/acct/payments/{payment_id}/release",
        json={"outcome": "paid", "push": push},
    )
    assert response.status_code == 200, response.text


async def _the_psp_releases_a_payment(state: _Shipments) -> None:
    async with await connect(TEST_URL) as conn:
        waiting = await _waiting_payments(conn)
    if waiting:
        push = state.rng.choice(("once", "once", "twice"))
        await _release_payment(state, state.rng.choice(waiting), push)


@dataclass(frozen=True, kw_only=True)
class _FakeLabel:
    """A live label at the fake, with the steps it released."""

    tracking_number: str
    flavour: str
    account: str
    script: str
    released: list[int]


def _unreleased(label: _FakeLabel) -> list[int]:
    script: Script | None = None
    for known in SCRIPTS:
        if known == label.script:
            script = known
    assert script is not None, label
    steps: list[int] = []
    for step in range(len(SCRIPTS[script])):
        if step not in label.released:
            steps.append(step)
    return steps


async def _live_labels(conn: Connection) -> list[_FakeLabel]:
    """Every live label at the fake, ours or not (an extra label, one whose
    booking answer was lost)."""
    async with conn.cursor(row_factory=class_row(_FakeLabel)) as cur:
        await cur.execute(
            """
            SELECT c.tracking_number, c.flavour::text AS flavour, c.account,
                   c.script::text AS script,
                   array(SELECT e.step FROM fake_vendor.carrier_track_event e
                         WHERE e.tracking_number = c.tracking_number
                         ORDER BY e.step) AS released
            FROM fake_vendor.carrier_shipment c
            WHERE c.state = 'live'
            ORDER BY c.tracking_number
            """
        )
        return await cur.fetchall()


def _account_of(state: _Shipments, label: _FakeLabel) -> _Account:
    for account in state.accounts:
        if account.base.endswith(f"/{label.flavour}/{label.account}"):
            return account
    raise AssertionError(f"no account for {label}")


async def _the_carrier_releases_events(state: _Shipments) -> None:
    """A live label's next step, the rest of its script, or a later step
    out of turn; pushed once, twice or badly signed where its account
    pushes. What another action released or cancelled meanwhile is
    refused by the fake (409)."""
    async with await connect(TEST_URL) as conn:
        labels = await _live_labels(conn)
    with_news: list[_FakeLabel] = []
    for label in labels:
        if _unreleased(label):
            with_news.append(label)
    if not with_news:
        return
    label = state.rng.choice(with_news)
    steps = _unreleased(label)
    account = _account_of(state, label)
    body: dict[str, object] = {"tracking_number": label.tracking_number}
    how = state.rng.choice(("next", "next", "all", "later"))
    if how == "all":
        body["all"] = True
    elif how == "later" and len(steps) > 1:
        body["step"] = state.rng.choice(steps[1:])
    if account.mode != CarrierTrackingMode.POLL:
        body["push"] = state.rng.choice(PUSHES)
    response = await state.control.post(f"{account.base}/events/release", json=body)
    assert response.status_code in (200, 409), response.text


async def _redeliver(state: _Shipments) -> None:
    for account in state.accounts:
        if account.mode != CarrierTrackingMode.POLL:
            response = await state.control.post(
                f"{account.base}/events/redeliver", json={}
            )
            assert response.status_code == 200, response.text


@dataclass(frozen=True, kw_only=True)
class _Tracked:
    tracking_number: str
    carrier_account_id: CarrierAccountId


async def _fetchable(state: _Shipments) -> list[tuple[_Tracked, _Account]]:
    """Our kept labels on accounts that fetch pages (thin and poll)."""
    async with await connect(TEST_URL) as conn:
        async with conn.cursor(row_factory=class_row(_Tracked)) as cur:
            await cur.execute(
                "SELECT tracking_number, carrier_account_id FROM shipment"
                " WHERE tracking_number IS NOT NULL"
                " ORDER BY tracking_number, carrier_account_id"
            )
            tracked = await cur.fetchall()
    found: list[tuple[_Tracked, _Account]] = []
    for label in tracked:
        for account in state.accounts:
            if (
                account.id == label.carrier_account_id
                and account.mode != CarrierTrackingMode.PUSH_FAT
            ):
                found.append((label, account))
    return found


async def _fetch_page(state: _Shipments, label: _Tracked, account: _Account) -> None:
    """A kept label's events fetched by its tracking number, as
    `carrier_poll` will (6b step 5) on a poll and on a thin notice."""
    page = await state.control.get(
        f"{account.base}/tracking", params={"tracking_number": label.tracking_number}
    )
    assert page.status_code == 200, page.text
    async with await connect(TEST_URL) as conn, transaction(conn):
        await store_inbox(
            conn,
            account.id,
            CarrierTrackingMode.POLL,
            page.content,
            state.run.clock[0],
            state.run.rng,
        )


async def _a_fault_is_scripted(state: _Shipments) -> None:
    async with await connect(TEST_URL) as conn:
        waiting = await one_value(
            conn, "SELECT count(*)::int FROM fake_vendor.carrier_fault", {}, int
        )
    if waiting < 2:
        operation, fault = state.rng.choice(FAULTS)
        response = await state.control.post(
            "http://mor/_fake/carrier/faults",
            json={"operation": operation, "fault": fault},
        )
        assert response.status_code == 204, response.text


async def _a_local_step_crashes(state: _Shipments) -> None:
    async with await connect(TEST_URL) as conn:
        due = await find_candidates(conn, state.run.clock[0], 50)
    local: list[Candidate] = []
    for candidate in due:
        if isinstance(consumer_kind(candidate.consumer), Local):
            local.append(candidate)
    if local:
        await crash_in_a_local_step(
            state.rng.choice(local), state.run.clock[0], state.run.rng
        )


async def _a_fact_is_met_again(state: _Shipments) -> None:
    async with await connect(TEST_URL) as conn:
        handled = await handled_locally(conn)
    if handled:
        await meet_again(state.rng.choice(handled), state.run.clock[0], state.run.rng)


async def _stuck() -> list[ShipmentId]:
    async with await connect(TEST_URL) as conn:
        cur = await conn.execute(
            "SELECT id FROM shipment"
            " WHERE booking_state IN ('label_failed', 'needs_person')"
            " ORDER BY (SELECT min(o.seq) FROM outbox o"
            "           WHERE o.aggregate_id = shipment.id), id"
        )
        rows = await cur.fetchall()
    found: list[ShipmentId] = []
    for row in rows:
        found.append(ShipmentId(row[0]))
    return found


async def _book_again(state: _Shipments, shipment_id: ShipmentId) -> None:
    async with await connect(TEST_URL) as conn, transaction(conn):
        await book_again(conn, shipment_id, ACTOR, state.run.clock[0], state.run.rng)


async def _act(state: _Shipments, action: str) -> None:
    rng = state.rng
    match action:
        case "a buyer pays":
            await _pay(state, rng.choice(state.sessions))
        case "the psp releases a payment":
            await _the_psp_releases_a_payment(state)
        case "the carrier releases events":
            await _the_carrier_releases_events(state)
        case "failed pushes redelivered":
            await _redeliver(state)
        case "a page fetched":
            fetchable = await _fetchable(state)
            if fetchable:
                label, account = rng.choice(fetchable)
                await _fetch_page(state, label, account)
        case "a fault scripted":
            await _a_fault_is_scripted(state)
        case "a connection refused":
            state.network.refuse_next = min(state.network.refuse_next + 1, 2)
        case "a worker dies at its call":
            state.network.crash_next = rng.choice(("before_send", "after_answer"))
        case "a local step crashes":
            await _a_local_step_crashes(state)
        case "a fact met again":
            await _a_fact_is_met_again(state)
        case "a person books again":
            stuck = await _stuck()
            if stuck:
                await _book_again(state, rng.choice(stuck))
        case "the clock moves":
            state.run.clock[0] += timedelta(seconds=rng.randint(0, 120))
        case _:
            raise AssertionError(f"unknown action {action!r}")


# --- the run --------------------------------------------------------------------


async def _every_moment(state: _Shipments, conn: Connection) -> None:
    await check_every_moment(conn)
    for account in state.accounts:
        await check_labels(conn, account.id, account.guard)
    await check_events_routed(conn)


async def _all_paid(state: _Shipments) -> None:
    """Every buyer pays and every payment is released, until no attempt is
    open; each round the clock passes the retries. A buyer whose quote
    lapsed meanwhile is refused and has no order."""
    for _ in range(20):
        for session in state.sessions:
            await _pay(state, session)
        await drain(state.run, 1)
        async with await connect(TEST_URL) as conn:
            waiting = await _waiting_payments(conn)
            open_attempts = await one_value(
                conn,
                "SELECT count(*)::int FROM payment_attempt WHERE state IN"
                " ('requested', 'action_required', 'authorised', 'cancelling')",
                {},
                int,
            )
        if not waiting and open_attempts == 0:
            return
        for payment_id in waiting:
            await _release_payment(state, payment_id, "once")
        await drain(state.run, 1)
    async with await connect(TEST_URL) as conn:
        cur = await conn.execute(
            "SELECT state::text, count(*) FROM payment_attempt GROUP BY 1 ORDER BY 1"
        )
        attempts = await cur.fetchall()
    raise AssertionError(f"attempts still open (state, count): {attempts}")


async def _drive(state: _Shipments) -> None:
    names = list(ACTIONS_WEIGHED)
    weights = list(ACTIONS_WEIGHED.values())
    for _ in range(ACTIONS):
        await _act(state, state.rng.choices(names, weights)[0])
        await pause(state.rng)
    # Faults off; a crash scripted and never met is dropped too.
    async with await connect(TEST_URL) as conn, transaction(conn):
        await carrier_faults_off(conn)
    state.network.refuse_next = 0
    state.network.crash_next = None
    await _all_paid(state)
    await drain(state.run, 10)
    # Not one shipment left booking; a person books the stuck ones again
    # (on a carrier without keys, after checking it holds no label).
    for shipment_id in await _stuck():
        await _book_again(state, shipment_id)
    await drain(state.run, 10)
    # What the carrier said reaches us: pushes that failed are sent again,
    # and every kept label's page is fetched.
    await _redeliver(state)
    for label, account in await _fetchable(state):
        await _fetch_page(state, label, account)
    await drain(state.run, 3)


async def _check_drained(state: _Shipments) -> None:
    async with await connect(TEST_URL) as conn:
        await check_every_action(conn)
        await check_drained(conn)
        await check_events_routed(conn)
        shipments = 0
        failed = 0
        for account in state.accounts:
            await check_labels(conn, account.id, account.guard)
            await check_tracking_drained(conn, account.id, account.mode)
            for shipment in await label_counts(conn, account.id):
                shipments += 1
                match shipment.booking_state:
                    case "labelled":
                        assert shipment.live == 1, shipment
                    case "label_failed":
                        failed += 1
                    case _:
                        raise AssertionError(
                            f"left {shipment.booking_state}: {shipment}"
                        )
        cur = await conn.execute("SELECT session_id FROM order_ ORDER BY session_id")
        ordered: set[CheckoutSessionId] = set()
        for row in await cur.fetchall():
            ordered.add(CheckoutSessionId(row[0]))
        refused = 0
        for session in state.sessions:
            if session.id in ordered and session.refused:
                refused += 1
        assert shipments == len(ordered)
        # Only a refused address fails for good.
        assert failed == refused
        due = await one_value(
            conn,
            "SELECT count(*)::int FROM outbox_delivery"
            " WHERE handled_at IS NULL AND not_before <= %(now)s",
            {"now": state.run.clock[0]},
            int,
        )
        assert due == 0, f"{due} deliveries left due"
        await check_moments(conn, RUN_START, state.run.clock[0])


async def _reached(state: _Shipments) -> set[str]:
    async with await connect(TEST_URL) as conn:
        cur = await conn.execute(
            "SELECT DISTINCT message_type::text FROM outbox ORDER BY message_type"
        )
        reached = {row[0] for row in await cur.fetchall()} & set(MILESTONES)
        reached |= await tracking_reached(conn, state.accounts[0].mode)
    if state.run.crashes:
        reached.add("a worker died at its call")
    return reached & set(MILESTONES)


async def _one_run(seed: int) -> None:
    rng = random.Random(seed)
    # The ids come from a source of their own: how many are made depends on
    # the timing, and the driver's actions must not.
    ids = random.Random(rng.getrandbits(64))
    await empty_tables(TEST_URL)
    clock = [RUN_START]
    wired = wire(TEST_URL, lambda: clock[0], lambda: ids)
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
            market=quote_market({"services": SERVICES}),
        )
        accounts = await _make_accounts(rng, wired.control, ids)
        sessions: list[_Session] = []
        for _ in range(SESSIONS):
            refuse = rng.random() < 0.25
            _, service = rng.choice(CARRIERS)
            session_id, option = await quoted_session(
                TEST_URL,
                shop.merchant_id,
                SGD_PRICE,
                ids,
                clock[0],
                buyer=REFUSED_ADDRESS if refuse else SG_ADDRESS,
                service=service,
            )
            sessions.append(_Session(id=session_id, option=option, refused=refuse))
        state = _Shipments(
            run=Run(url=TEST_URL, http=wired.http, clock=clock, rng=ids),
            network=wired.network,
            control=wired.control,
            rng=rng,
            accounts=accounts,
            sessions=sessions,
        )

        async def every_moment(conn: Connection) -> None:
            await _every_moment(state, conn)

        async def drive() -> None:
            await _drive(state)

        await run_concurrently(state.run, every_moment, drive)
        await _check_drained(state)
        reach.record(TALLY, await _reached(state))
        print(
            f"seed {seed}: {state.run.snapshots} snapshots checked,"
            f" {state.run.crashes} workers died"
        )
    finally:
        await wired.http.aclose()
        await wired.control.aclose()


def test_shipments_run_concurrently_with_every_label_and_event_once(
    migrated_test_database: str,
) -> None:
    TALLY.clear()
    for seed in seeds("shipment runs"):
        try:
            asyncio.run(_one_run(seed))
        except BaseException as error:
            error.add_note(f"replay with CONCURRENT_SEED={seed}")
            raise
    reach.finish("shipment-runs", MILESTONES, TALLY)
