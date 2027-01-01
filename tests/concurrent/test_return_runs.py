"""Returns under real concurrency (docs/design-refunds.md §8, §11; docs/design-
architecture.md §10, layer 3): what the serial return-flow cannot show, such as a scan
beside the close of its return, or a label booked again as its buyer is refunded
without one.

A run starts from two orders whose parcels arrived, of two units a line, and with one
of the scenes where people and steps that must not both win meet over the first one's
return. What is due then is left for the tasks, and the two people begin with what the
scene has them do. Then up to eight workers, a monitor, the driver and the two people
go on together.

The people are the buyer, on the order page; the merchant, through its API; and ours,
on the staff pages: they ask for returns, judge claims, refund units beside any return,
open closed ones again, book a label again or refund without one, some turns after they
read what there is to do. The driver is the carrier and the clock: it tells of parcels,
once or twice; a call fails, or a worker dies at it; a local step crashes, or a due or
handled fact is met beside the workers; hours and weeks pass.

The monitor checks the rules of return_checks.py, and those of the payments, refunds,
labels, tracking and polling, one snapshot at a time. Then the serial fuzzer's drain,
by one worker, and its drained checks. No delivery and no request raises: a double that
only a key refuses shows as a failed one.
"""

import random
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

import httpx2
from fuzz_check import parallel_run, postgresql_scheduler, turns
from postgresql_kit.connection import transaction
from postgresql_kit.rows import one_value

from mor.carriers.records import CarrierTrackingMode
from mor.db.connect import Connection, connect
from mor.ids import OrderId
from mor.merchants.return_settings import KeepIt
from mor.messaging.guard import DuplicateGuard
from mor.messaging.routing import ConsumerName
from mor.orders.store import lock_order
from mor.psp.port import CaptureMode, StatusMode
from mor.public_ids import order_public_id, return_public_id, shipment_public_id
from mor.refunds.records import RefundReason
from mor.returns.records import ReturnUnits
from mor.returns.requests import ReturnAsked, ask_return
from tests.budget import Profile, examples
from tests.concurrent.actions import (
    a_due_fact_is_met_twice,
    a_fact_is_met_again,
    a_local_step_crashes,
)
from tests.concurrent.run import (
    Run,
    answered,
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
from tests.flow import reach
from tests.flow.fake_labels import labels_with_news
from tests.flow.label_checks import check_labels
from tests.flow.payment_checks import (
    check_drained,
    check_every_action,
    check_every_moment,
)
from tests.flow.polling_checks import (
    POLL_INTERVAL,
    check_polling,
    check_polling_ended,
)
from tests.flow.refund_checks import check_refunds, check_refunds_ended
from tests.flow.return_actions import (
    RETURN_LOCAL_STEPS,
    closed,
    drain_returns,
    release,
    send_order,
    take_scans_back,
    to_judge,
    tracking_number_of,
    without_label,
)
from tests.flow.return_checks import (
    ReturnBooks,
    ReturnRow,
    check_returns,
    check_returns_drained,
    read_books,
    returns_reached,
    units_free,
)
from tests.flow.tracking_checks import (
    check_events_routed,
    check_milestones,
    check_statuses,
    check_tracking_drained,
)
from tests.helpers import (
    ENV,
    TEST_URL,
    RefusingTransport,
    carrier_faults_off,
    run_all_but,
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
from tests.returns.support import (
    BUYER,
    DAY,
    HOUR,
    carrier_is_back,
    carrier_leaves,
    depot,
    want,
)
from tests.run_clock import RUN_START, check_moments
from tests.shipments.support import Carrier, make_carrier


ORDERS = 2
LEAST_ACTIONS = 8
MOST_ACTIONS = 18
LEAST_VISITS = 2
MOST_VISITS = 6
# How often a person looks for something to do before leaving it.
LOOKS = 6
# How many turns pass between the page and the form.
READING_TURNS = (0, 1, 1, 8)
SAME_SITE = {"origin": "http://mor"}
# How the first order's return stands as the tasks start, and who meets over it.
type Scene = Literal[
    "it arrives as its 14 days end, and its units are refunded",
    "it is scanned as it closes",
    "its scan is taken back as it closes",
    "it is sent as it is opened again",
    "it is opened again as its carrier is asked",
    "its label is booked again and it is refunded without",
    "its claim is judged by the merchant and by us",
    "it is asked for twice at once",
]
SCENES: tuple[Scene, ...] = (
    "it arrives as its 14 days end, and its units are refunded",
    "it is scanned as it closes",
    "its scan is taken back as it closes",
    "it is sent as it is opened again",
    "it is opened again as its carrier is asked",
    "its label is booked again and it is refunded without",
    "its claim is judged by the merchant and by us",
    "it is asked for twice at once",
)
WITHOUT_PARCEL: tuple[Scene, ...] = (
    "its claim is judged by the merchant and by us",
    "it is asked for twice at once",
)
PUSHING = (CarrierTrackingMode.PUSH_FAT, CarrierTrackingMode.PUSH_THIN)
FAULTS = (
    ("book", "fail_500_after_work"),
    ("book", "timeout_after_work"),
    ("find", "timeout_after_work"),
    ("track", "fail_500"),
)
# The driver's, the likelier the more often it is listed.
ACTIONS = (
    "the carrier tells of a parcel",
    "the carrier tells of a parcel",
    "the carrier tells of a parcel",
    "the carrier tells of a parcel",
    "a carrier's call goes wrong",
    "a worker dies at its call",
    "a local step crashes",
    "a fact met again",
    "a due fact met twice",
    "a due fact met twice",
    "hours pass",
    "hours pass",
    "weeks pass",
    "weeks pass",
)
# A person's, after those of the scene.
type Visit = Literal[
    "the buyer asks",
    "the merchant judges",
    "we judge",
    "the merchant refunds units",
    "we open one again",
    "we refund without a label",
    "we book a label again",
    "we take a scan back",
]
VISITS: tuple[Visit, ...] = (
    "the buyer asks",
    "the buyer asks",
    "the merchant judges",
    "we judge",
    "the merchant refunds units",
    "we open one again",
    "we open one again",
    "we refund without a label",
    "we book a label again",
)
MILESTONES = (
    "a return whose goods the buyer keeps",
    "a return refunded on its arrival",
    "a return refunded after 14 days",
    "a return refunded at a late pickup",
    "a return refunded without a label",
    "a claim approved",
    "a claim rejected",
    "a return closed",
    "a return refunded after it was opened again",
    "together: it is sent as it is opened again",
    "opened again while the carrier answered",
    "together: its label is booked again and it is refunded without",
    "together: its claim is judged by the merchant and by us",
    "together: it is asked for twice at once",
    "its scan came before the close",
    "its close came before the scan",
    "its scan was taken back before the close",
    "its label won",
    "its refund without one won",
    "one form made the return, and the other found it",
    "the second judge came too late",
    "a due fact met twice",
    "a worker died at its call",
    "a task paused at a lock",
)


@dataclass(kw_only=True)
class _Opened:
    """Returns opened again so far, and whether one was as a vendor's answer was on
    its way to a worker."""

    times: int = 0
    answering: int = 0
    beside_an_answer: bool = False


@dataclass(kw_only=True)
class _Returns:
    """One run: what its tasks share."""

    run: Run
    setup: Setup
    network: RefusingTransport
    carrier: Carrier
    mode: CarrierTrackingMode
    rng: random.Random  # the driver's picks
    auth: dict[str, str]
    orders: list[OrderId]
    scene: Scene
    scan_first: (
        bool  # in "it is scanned as it closes", the scan starts before the close
    )
    keys: int  # sent to the merchant's API
    under_way: list[Visit]  # requests not answered yet
    opened: _Opened
    forms_read: int  # buyers who read the page in "it is asked for twice at once"
    first_acted: bool  # one of the two people in a two-person scene already started
    met: set[str]


# --- what the people ask ------------------------------------------------------------


async def _reads(state: _Returns, rng: random.Random) -> None:
    for _ in range(rng.choice(READING_TURNS)):
        await postgresql_scheduler.gate(state.run.schedule, "turn: reads the page")


async def _post(
    state: _Returns,
    visit: Visit,
    url: str,
    *,
    form: dict[str, str] | None = None,
    body: object = None,
) -> httpx2.Response:
    """The answer, never an error of ours. Beside another that is under way, the two
    meet."""
    headers = SAME_SITE
    if form is None:
        state.keys += 1
        headers = {**state.auth, "idempotency-key": f"k-{state.keys}"}
    # Where only one request is a person's, the workers do the other step.
    meeting = _FIRST[state.scene]
    if len(meeting) == 2 and state.under_way:
        if {visit, state.under_way[-1]} == set(meeting):
            state.met.add(f"together: {state.scene}")
    state.under_way.append(visit)
    answer = await state.setup.wired.control.post(
        f"http://mor{url}", data=form, json=body, headers=headers
    )
    state.under_way.remove(visit)
    assert answer.status_code < 500 and answer.status_code not in (400, 401, 403), (
        url,
        answer.text,
    )
    return answer


async def _books(state: _Returns) -> ReturnBooks:
    async with await open_ours(state.run) as conn:
        return await read_books(conn)


async def _found(
    state: _Returns,
    rng: random.Random,
    among: Callable[[ReturnBooks], list[ReturnRow]],
) -> ReturnRow | None:
    """One there is something to do about, looked for again whenever there is news."""
    for _ in range(LOOKS):
        found = among(await _books(state))
        if found:
            return rng.choice(found)
        await idle(state.run)
    return None


async def _the_buyer_asks(state: _Returns, rng: random.Random, first: bool) -> None:
    """By the form of the page as they read it. `first`: of the first order."""
    order_id = state.orders[0] if first else rng.choice(state.orders)
    books = await _books(state)
    number = 1
    for row in books.returns:
        if row.order_id == order_id:
            number += 1
    async with await open_ours(state.run) as conn:
        token = await one_value(
            conn,
            "SELECT buyer_token FROM order_ WHERE id = %(order_id)s",
            {"order_id": order_id},
            str,
        )
    form = {"number": str(number)}
    for line_no, free in units_free(books, order_id).items():
        form[f"units-{line_no}"] = str(rng.randint(1, 2) if first else free)
    way = rng.choice(("withdraw", "withdraw", "claim"))
    if way == "claim":
        form["reason"] = "defective"
        form["explanation"] = "a seam is open"
    # Both tabs read `number = 1` before either submits.
    if first and state.scene == "it is asked for twice at once":
        state.forms_read += 1
        # Keep one unit free and differ on withdraw vs claim so whichever tab loses
        # still sees MayReturn and the "meanwhile" refusal instead of NotReturnable.
        form["units-0"] = "1"
        if state.forms_read == 1:
            way = "withdraw"
            form.pop("reason", None)
            form.pop("explanation", None)
            for _ in range(50):
                if state.forms_read >= 2:
                    break
                await idle(state.run)
        else:
            if rng.randrange(4) != 0:
                way = "claim"
                form["reason"] = "defective"
                form["explanation"] = "a seam is open"
            turns.tell_news(state.run.shared.turns)
    else:
        await _reads(state, rng)
    answer = await _post(state, "the buyer asks", f"/o/{token}/{way}", form=form)
    assert answer.status_code in (303, 409), answer.text
    if "meanwhile" in answer.text:
        state.met.add("one form made the return, and the other found it")


async def _the_merchant_judges(state: _Returns, rng: random.Random) -> None:
    claim = await _found(state, rng, to_judge)
    if claim is None:
        return
    await _reads(state, rng)
    decision = rng.choice(("approve", "approve", "reject"))
    body = {"reason": "worn already"} if decision == "reject" else {}
    answer = await _post(
        state,
        "the merchant judges",
        f"/v1/returns/{return_public_id(claim.id)}/{decision}",
        body=body,
    )
    assert answer.status_code in (200, 409, 422), answer.text
    if answer.status_code != 200:
        state.met.add("the second judge came too late")


async def _staff_step(
    state: _Returns, visit: Visit, row: ReturnRow, step: str, because: str = ""
) -> str:
    """What the page then says."""
    answer = await _post(
        state,
        visit,
        f"/staff/returns/{return_public_id(row.id)}",
        form={"step": step, "because": because},
    )
    assert answer.status_code == 303, answer.text
    return httpx2.URL(answer.headers["location"]).params["note"]


async def _we_judge(state: _Returns, rng: random.Random) -> None:
    claim = await _found(state, rng, to_judge)
    if claim is None:
        return
    await _reads(state, rng)
    step = rng.choice(("approve", "approve", "reject"))
    note = await _staff_step(state, "we judge", claim, step, "worn already")
    if "decided before" in note:
        state.met.add("the second judge came too late")


async def _the_merchant_refunds(
    state: _Returns, rng: random.Random, first: bool
) -> None:
    order_id = state.orders[0] if first else rng.choice(state.orders)
    await _reads(state, rng)
    answer = await _post(
        state,
        "the merchant refunds units",
        "/v1/refunds",
        body={
            "order_id": order_public_id(order_id),
            "reason": "withdrawal",
            "lines": [{"line": 0, "quantity": rng.choice((1, 1, 2))}],
        },
    )
    assert answer.status_code in (201, 409, 422), answer.text


async def _we_open_again(state: _Returns, rng: random.Random, first: bool) -> None:
    row = await _found(state, rng, closed)
    if row is None:
        return
    if first and state.scene == "it is opened again as its carrier is asked":
        # Wait for the due poll to reach its carrier answer and stand aside.
        for _ in range(50):
            if state.opened.answering > 0:
                break
            await idle(state.run)
    else:
        await _reads(state, rng)
    beside = state.opened.answering > 0
    note = await _staff_step(state, "we open one again", row, "reopen")
    if "until" in note:
        state.opened.times += 1
        if beside or state.opened.answering > 0:
            state.opened.beside_an_answer = True
    if state.scene == "it is sent as it is opened again" and "until" in note:
        state.met.add("together: it is sent as it is opened again")


async def _we_refund_without(state: _Returns, rng: random.Random, first: bool) -> None:
    row = await _found(state, rng, without_label)
    if row is None:
        return
    if first and not state.first_acted:
        state.first_acted = True
    else:
        await _reads(state, rng)
    note = await _staff_step(state, "we refund without a label", row, "refund")
    if "goes back to the buyer" in note:
        state.met.add("its refund without one won")


async def _we_book_again(state: _Returns, rng: random.Random, first: bool) -> None:
    row = await _found(state, rng, without_label)
    if row is None:
        return
    assert row.shipment_id is not None
    if first and not state.first_acted:
        state.first_acted = True
    elif first:
        # Booking reaches the lock in fewer statements than refunding, so let the
        # refund keep its head start when shuffled first.
        for _ in range(rng.choice((1, 2, 4))):
            await postgresql_scheduler.gate(state.run.schedule, "turn: reads the page")
    else:
        await _reads(state, rng)
    answer = await _post(
        state,
        "we book a label again",
        f"/staff/shipments/{shipment_public_id(row.shipment_id)}/book",
        form={},
    )
    assert answer.status_code == 303, answer.text
    if "is+booked+again" in answer.headers["location"].replace("%20", "+"):
        state.met.add("its label won")


async def _we_take_a_scan_back(state: _Returns) -> None:
    """The first order's."""
    row = (await _books(state)).returns[0]
    assert row.shipment_id is not None
    async with await open_ours(state.run) as conn:
        await take_scans_back(
            conn, row.shipment_id, state.run.clock[0], stream(state.run)
        )


async def _visits(
    state: _Returns, visit: Visit, rng: random.Random, first: bool
) -> None:
    match visit:
        case "the buyer asks":
            await _the_buyer_asks(state, rng, first)
        case "the merchant judges":
            await _the_merchant_judges(state, rng)
        case "we judge":
            await _we_judge(state, rng)
        case "the merchant refunds units":
            await _the_merchant_refunds(state, rng, first)
        case "we open one again":
            await _we_open_again(state, rng, first)
        case "we refund without a label":
            await _we_refund_without(state, rng, first)
        case "we book a label again":
            await _we_book_again(state, rng, first)
        case "we take a scan back":
            await _we_take_a_scan_back(state)


# --- the scenes -------------------------------------------------------------------


# What the two people do first.
_FIRST: dict[Scene, tuple[Visit, ...]] = {
    "it arrives as its 14 days end, and its units are refunded": (
        "the merchant refunds units",
    ),
    "it is scanned as it closes": (),
    "its scan is taken back as it closes": ("we take a scan back",),
    "it is sent as it is opened again": ("we open one again",),
    "it is opened again as its carrier is asked": ("we open one again",),
    "its label is booked again and it is refunded without": (
        "we book a label again",
        "we refund without a label",
    ),
    "its claim is judged by the merchant and by us": (
        "the merchant judges",
        "we judge",
    ),
    "it is asked for twice at once": ("the buyer asks", "the buyer asks"),
}


async def _ask_first(
    conn: Connection, state: _Returns, reason: Literal["withdrawal", "defective"]
) -> None:
    async with transaction(conn):
        order = await lock_order(conn, state.orders[0])
        asked = await ask_return(
            conn,
            order,
            1,
            RefundReason.WITHDRAWAL
            if reason == "withdrawal"
            else RefundReason.DEFECTIVE,
            "a seam is open",
            [ReturnUnits(0, state.rng.randint(1, 2))],
            ENV,
            BUYER,
            state.run.clock[0],
            state.setup.rng,
        )
    assert isinstance(asked, ReturnAsked), asked


async def _until(
    conn: Connection,
    state: _Returns,
    moment: datetime,
    withheld: Sequence[ConsumerName] = (),
) -> None:
    clock = state.run.clock
    clock[0] = max(clock[0], moment)
    await run_all_but(conn, state.setup.wired.http, withheld, clock[0], state.setup.rng)


async def _set(conn: Connection, state: _Returns) -> None:
    """The scene, up to where its people and steps meet."""
    clock = state.run.clock
    scene = state.scene
    match scene:
        case "it is asked for twice at once":
            return
        case "its claim is judged by the merchant and by us":
            await _ask_first(conn, state, "defective")
            return
        case "its label is booked again and it is refunded without":
            await carrier_leaves(state.setup)
            await _ask_first(conn, state, "withdrawal")
            await _until(conn, state, clock[0])
            await carrier_is_back(state.setup)
            return
        case (
            "it arrives as its 14 days end, and its units are refunded"
            | "it is scanned as it closes"
            | "its scan is taken back as it closes"
            | "it is sent as it is opened again"
            | "it is opened again as its carrier is asked"
        ):
            pass
    asked_at = clock[0]
    await _ask_first(conn, state, "withdrawal")
    await _until(conn, state, clock[0])
    row = (await read_books(conn)).returns[0]
    assert row.closes_at is not None, row
    number = await tracking_number_of(conn, row.id)
    control = state.setup.wired.control
    match scene:
        case "it arrives as its 14 days end, and its units are refunded":
            await _until(conn, state, asked_at + DAY)
            await release(control, state.carrier, number)
            await _until(conn, state, asked_at + 14 * DAY - HOUR)
            withheld = (ConsumerName.RETURN_REFUND,)
            await release(control, state.carrier, number, whole=True)
            await _until(conn, state, asked_at + 14 * DAY, withheld)
        case "it is scanned as it closes":
            await _until(conn, state, row.closes_at - HOUR)
            await release(control, state.carrier, number)
            withheld = (ConsumerName.RETURN_CLOSE, ConsumerName.SHIPMENT_EVENT_APPLY)
            # `return_close` is older in `outbox_delivery`, so at `closes_at` it is
            # claimed first; in half the runs the scan gets a one-second head start.
            start_at = (
                row.closes_at - timedelta(seconds=1)
                if state.scan_first
                else row.closes_at
            )
            await _until(conn, state, start_at, withheld)
        case "its scan is taken back as it closes":
            await _until(conn, state, row.closes_at - DAY)
            await release(control, state.carrier, number)
            withheld = (ConsumerName.RETURN_CLOSE, ConsumerName.RETURN_REFUND)
            await _until(conn, state, row.closes_at - HOUR, withheld)
            await _until(conn, state, row.closes_at, withheld)
        case "it is sent as it is opened again":
            await _until(conn, state, row.closes_at)
            await release(control, state.carrier, number)
            withheld = (ConsumerName.SHIPMENT_EVENT_APPLY,)
            await _until(conn, state, row.closes_at + HOUR, withheld)
        case "it is opened again as its carrier is asked":
            await _until(conn, state, row.closes_at)
            withheld = (ConsumerName.CARRIER_POLL,)
            await _until(conn, state, row.closes_at + 2 * DAY, withheld)


# --- the driver ---------------------------------------------------------------------


async def _the_carrier_tells(state: _Returns) -> None:
    async with await open_ours(state.run) as conn:
        labels = await labels_with_news(conn)
    if not labels:
        return
    label = state.rng.choice(labels)
    body: dict[str, object] = {"tracking_number": label.tracking_number}
    if state.rng.randrange(3) == 0:
        body["all"] = True
    if state.mode != CarrierTrackingMode.POLL:
        body["push"] = state.rng.choice(("once", "once", "twice"))
    answer = await state.setup.wired.control.post(
        f"{state.carrier.base}/events/release", json=body
    )
    assert answer.status_code in (200, 409), answer.text


async def _act(state: _Returns, action: str) -> None:
    rng = state.rng
    match action:
        case "the carrier tells of a parcel":
            await _the_carrier_tells(state)
        case "a carrier's call goes wrong":
            operation, fault = rng.choice(FAULTS)
            answer = await state.setup.wired.control.post(
                "http://mor/_fake/carrier/faults",
                json={"operation": operation, "fault": fault},
            )
            assert answer.status_code == 204, answer.text
        case "a worker dies at its call":
            state.network.crash_next = rng.choice(("before_send", "after_answer"))
        case "a local step crashes":
            await a_local_step_crashes(state.run, rng, RETURN_LOCAL_STEPS)
        case "a fact met again":
            await a_fact_is_met_again(state.run, rng, RETURN_LOCAL_STEPS)
        case "a due fact met twice":
            if await a_due_fact_is_met_twice(
                state.run, rng, rng.choice(RETURN_LOCAL_STEPS)
            ):
                state.met.add("a due fact met twice")
        case "hours pass":
            move_clock(state.run, timedelta(hours=rng.randint(1, 30)))
        case "weeks pass":
            move_clock(state.run, timedelta(days=rng.choice((4, 14, 16, 31))))
        case _:
            raise AssertionError(f"unknown action {action!r}")


async def _drive(state: _Returns, actions: Sequence[str]) -> None:
    for action in actions:
        await postgresql_scheduler.gate(state.run.schedule, f"turn: {action}")
        await _act(state, action)
    await until_people_left(state.run)
    state.network.crash_next = None
    await drain(state.run, 3)


# --- the run --------------------------------------------------------------------


async def _start(state: _Returns, lines: int) -> None:
    """Before the tasks start; see the module's docstring."""
    setup = state.setup
    async with await connect(TEST_URL) as conn:
        for _ in range(ORDERS):
            quoted = await quoted_session(
                TEST_URL,
                setup.shop.merchant_id,
                SGD_PRICE,
                setup.rng,
                state.run.clock[0],
                line_count=lines,
            )
            setup.session_id = quoted.session_id
            setup.option = quoted.option
            state.orders.append(
                await send_order(conn, setup, state.carrier, state.mode, "delivered")
            )
        await _set(conn, state)


async def _every_moment(state: _Returns, conn: Connection) -> None:
    await check_every_moment(conn)  # its first read fixes the snapshot
    await check_returns(conn, state.run.clock[0])
    await check_refunds(conn, ())
    await check_events_routed(conn)
    await check_statuses(conn)
    await check_milestones(conn)
    await check_polling(conn)


async def _drain_and_check(state: _Returns, seed: int, guard: DuplicateGuard) -> None:
    """By one worker, on connections of its own: the schedule is over."""
    clock = state.run.clock
    ids = parallel_run.seeded(seed, "drain")
    wired = wire(TEST_URL, lambda: clock[0], lambda: ids)
    async with wired.http, wired.control:
        async with await connect(TEST_URL) as conn:
            async with transaction(conn):
                await carrier_faults_off(conn)
            await drain_returns(
                conn, wired.http, wired.control, clock, ids, state.carrier, state.mode
            )
            await check_every_action(conn)
            await check_drained(conn)
            await check_returns_drained(conn, clock[0])
            await check_refunds(conn, ())
            await check_refunds_ended(conn, ())
            await check_labels(conn, state.carrier.id, guard)
            await check_polling(conn)
            await check_polling_ended(conn)
            await check_tracking_drained(conn, state.carrier.id, state.mode)
            await check_moments(conn, RUN_START, clock[0])


async def _how_it_ended(conn: Connection, state: _Returns) -> set[str]:
    """Which of the two that met over the first return won."""
    books = await read_books(conn)
    if not books.returns:
        return set()
    row = books.returns[0]
    was_closed = await one_value(
        conn,
        "SELECT count(*)::int FROM outbox WHERE message_type = 'return_closed'"
        " AND payload->>'return_id' = %(return_id)s",
        {"return_id": str(row.id)},
        int,
    )
    match state.scene:
        case "it is scanned as it closes":
            if was_closed:
                return {"its close came before the scan"}
            return {"its scan came before the close"}
        case "its scan is taken back as it closes":
            if was_closed:  # which a standing scan forbids
                return {"its scan was taken back before the close"}
            return set()
        case (
            "it is asked for twice at once"
            | "it arrives as its 14 days end, and its units are refunded"
            | "it is sent as it is opened again"
            | "it is opened again as its carrier is asked"
            | "its label is booked again and it is refunded without"
            | "its claim is judged by the merchant and by us"
        ):
            return set()


async def _reached(state: _Returns) -> set[str]:
    async with await connect(TEST_URL) as conn:
        reached = await returns_reached(conn)
        reached |= await _how_it_ended(conn, state)
    reached |= run_reached(state.run)
    if state.opened.beside_an_answer and state.mode == CarrierTrackingMode.POLL:
        reached.add("opened again while the carrier answered")
    return (reached | state.met) & set(MILESTONES)


async def _one_run(seed: int) -> parallel_run.Ended:
    """The seed decides every step: the wiring, the scene, what each task picks, the
    turns and the ids."""
    rng = parallel_run.seeded(seed, "picks")
    actions = rng.choices(ACTIONS, k=rng.randint(LEAST_ACTIONS, MOST_ACTIONS))
    scene = rng.choice(SCENES)
    scan_first = scene == "it is scanned as it closes" and rng.randrange(2) == 0
    if scan_first:
        # Advance past `closes_at` as the tasks run so `return_close` races the scan.
        actions.insert(0, "hours pass")
    guard = rng.choice(tuple(DuplicateGuard))
    # A poll would read the scan whenever it is due, not as the return closes.
    mode = rng.choice(PUSHING)
    if scene == "it is opened again as its carrier is asked":
        mode = CarrierTrackingMode.POLL
    elif scene not in (
        "it is scanned as it closes",
        "it is sent as it is opened again",
    ):
        mode = rng.choice(tuple(CarrierTrackingMode))
    opened = _Opened()

    async def answer_on_its_way(run: Run) -> None:
        before = opened.times
        opened.answering += 1
        turns.tell_news(run.shared.turns)
        try:
            await answered(run)
        finally:
            opened.answering -= 1
        if opened.times > before:
            opened.beside_an_answer = True

    async with started(seed, people=True, at_answer=answer_on_its_way) as live:
        run = live.run
        wired = live.wired
        ids = stream(run)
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
        # A scene without a parcel may as well be about goods the buyer keeps.
        keeps = scene in WITHOUT_PARCEL and rng.randrange(2) == 0
        await want(setup, KeepIt() if keeps else depot())
        state = _Returns(
            run=run,
            setup=setup,
            network=wired.network,
            carrier=await make_carrier(setup, mode, guard, poll_interval=POLL_INTERVAL),
            mode=mode,
            rng=rng,
            auth=await merchant_auth(setup),
            orders=[],
            scene=scene,
            scan_first=scan_first,
            keys=0,
            under_way=[],
            opened=opened,
            forms_read=0,
            first_acted=False,
            met=set(),
        )
        await _start(state, rng.choice((1, 1, 2)))
        left = list(_FIRST[scene])
        rng.shuffle(left)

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
        await _drain_and_check(state, seed, guard)
        return parallel_run.Ended(run.schedule["core"]["steps"], await _reached(state))


def test_returns_run_concurrently_and_each_ends_once(
    migrated_test_database: str,
    hypothesis_profile: Profile,
) -> None:
    parallel_run.run_seeds(
        "return-runs",
        MILESTONES,
        _one_run,
        examples=examples(hypothesis_profile, 20),
        reach_dir=reach.REACH_DIR,
        # Opened again by a person whose clock is behind the poll's; and a parcel that
        # arrived after its close, of which one line was refunded since.
        pinned=(7844, 529115),
    )


def test_a_return_run_replays_the_same_steps_twice(
    migrated_test_database: str,
) -> None:
    assert_replays(_one_run)
