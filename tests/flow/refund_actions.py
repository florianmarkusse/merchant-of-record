"""What the serial refund fuzzer and the concurrent refund runs do alike: the start
from paid payments, what the PSP and the buyer's bank do, a person who looks at the PSP
before trying again, and the drain (docs/design-refunds.md §11)."""

import random
from collections.abc import Container, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

import httpx2
from messaging_kit.outcome import Failed
from postgresql_kit.connection import transaction
from postgresql_kit.rows import fetch_all, has_row, one_value

from mor.db.connect import Connection
from mor.ids import PspPaymentId, PspRefundId, RefundId
from mor.messaging.routing import ConsumerName
from mor.messaging.worker import find_candidates, run_one
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.payments.flow import Paying, pay
from mor.refunds.requests import (
    DisputeOpen,
    NotStuck,
    TriedAgain,
    TriedSince,
    try_again,
)
from tests.flow.payment_checks import catch_up, psp_faults_off
from tests.helpers import ENV, KEYS, TEST_URL, RefusingTransport
from tests.payments.support import ACTOR, SGD_PRICE, Shop, quoted_session, want_again


REFUND_LOCAL_STEPS = (
    ConsumerName.REFUND_SECOND_CAPTURE,
    ConsumerName.REFUND_EVENT_APPLY,
    ConsumerName.CREDIT_NOTE_ISSUE,
    ConsumerName.SETTLEMENT_LINE_BOOK,
)
REFUND_CALLS = (ConsumerName.PSP_REFUND_CREATE, ConsumerName.PSP_REFUND_POLL)
# Of a refund's call, as scripted at the fake.
REFUND_FAULTS = (
    "fail_500",
    "fail_500_after_work",
    "timeout_after_work",
    "timeout_after_work",
    "balance_short",
)
PSP = "http://mor/_fake/psp/acct"
PRICES = (
    SGD_PRICE,
    Money(30_000, Currency.SGD),
    Money(400_000, Currency.VND),
    Money(1_999, Currency.USD),
)
# What a payment made before the run's own steps came to:
#   invoiced         an order with its invoice
#   ordered          an order whose invoice is still to be issued
#   taken twice      an ordered one, beside a first attempt that was declined and that
#                    the PSP captured after all
#   taken for none   the same, with no order beside it
type Kind = Literal["invoiced", "ordered", "taken twice", "taken for none"]
type Push = Literal["once", "twice", "bad_signature"]
KINDS: tuple[Kind, ...] = ("invoiced", "ordered", "taken twice", "taken for none")
# Without a second capture: a polled account never hears of one after its attempt's end,
# and one that authorises first is never told to take it.
KINDS_ONCE: tuple[Kind, ...] = ("invoiced", "ordered")
PUSHES: tuple[Push, ...] = ("once", "once", "twice", "bad_signature")
DRAIN_ROUNDS = 8


@dataclass(kw_only=True)
class Refunding:
    """What a run's steps share. `clock[0]` is its time."""

    http: httpx2.AsyncClient
    control: httpx2.AsyncClient
    network: RefusingTransport
    clock: list[datetime]
    rng: random.Random
    shop: Shop
    keyed: bool
    # The refunds one of whose calls came late: to an account that takes no key, or
    # after the PSP had refused the same try.
    late: set[str]


async def _post(world: Refunding, path: str, body: dict[str, object]) -> None:
    done = await world.control.post(f"{PSP}/{path}", json=body)
    assert done.status_code in (200, 201), (path, done.text)


# --- the start --------------------------------------------------------------------


async def books_but(
    worker: Connection, world: Refunding, withheld: Container[ConsumerName]
) -> None:
    """All that is due, but those of `withheld`; a polled account's look is due only
    later, so the clock passes it first."""
    world.clock[0] += timedelta(minutes=1)
    among: list[ConsumerName] = []
    for consumer in ConsumerName:
        if consumer not in withheld:
            among.append(consumer)
    await run_only(worker, world, among)


async def run_only(
    worker: Connection, world: Refunding, among: Container[ConsumerName]
) -> None:
    """What is due of `among`, and what it leads to of them."""
    for _ in range(50):
        ran = False
        for candidate in await find_candidates(worker, world.clock[0], 100):
            if candidate.consumer not in among:
                continue
            result = await run_one(
                worker, world.http, ENV, KEYS, candidate, world.clock[0], world.rng
            )
            assert not isinstance(result, Failed), result
            ran = True
        if not ran:
            return
    raise AssertionError("the books never caught up")


async def _attempt_paid(
    worker: Connection,
    world: Refunding,
    price: Money,
    lines: int,
    method: str,
    outcomes: Sequence[Literal["declined", "paid"]],
    withheld: Container[ConsumerName],
) -> PspPaymentId | None:
    """A buyer's attempts, each ended as `outcomes` says and that booked. The PSP's id
    of the one that was declined."""
    quoted = await quoted_session(
        TEST_URL,
        world.shop.merchant_id,
        price,
        world.rng,
        world.clock[0],
        line_count=lines,
    )
    declined: PspPaymentId | None = None
    for outcome in outcomes:
        async with transaction(worker):
            paying = await pay(
                worker,
                quoted.session_id,
                quoted.option,
                method,
                "http://mor/c/back",
                ACTOR,
                world.clock[0],
                world.rng,
            )
        assert isinstance(paying, Paying), paying
        await catch_up(worker, world.http, world.clock[0], world.rng)
        payment_id = PspPaymentId(
            await one_value(
                worker,
                "SELECT id FROM fake_vendor.psp_fake_payment"
                " WHERE reference = %(reference)s ORDER BY id LIMIT 1",
                {"reference": str(paying.attempt_id)},
                str,
            )
        )
        await _post(world, f"payments/{payment_id}/release", {"outcome": outcome})
        if outcome == "declined":
            declined = payment_id
        await books_but(worker, world, withheld)
    return declined


async def take_payment(
    worker: Connection,
    world: Refunding,
    kind: Kind,
    price: Money,
    lines: int,
    method: str,
) -> None:
    """One buyer's, as `kind` says. A capture after an attempt's end is left for the
    run's steps to hear of."""
    outcomes: Sequence[Literal["declined", "paid"]]
    match kind:
        case "invoiced" | "ordered":
            outcomes = ("paid",)
        case "taken twice":
            outcomes = ("declined", "paid")
        case "taken for none":
            outcomes = ("declined",)
    withheld = () if kind == "invoiced" else (ConsumerName.INVOICE_ISSUE,)
    declined = await _attempt_paid(
        worker, world, price, lines, method, outcomes, withheld
    )
    if declined is not None:
        await _capture_the_declined(worker, world, declined)


async def _capture_the_declined(
    worker: Connection, world: Refunding, payment_id: PspPaymentId
) -> None:
    async with transaction(worker):
        await want_again(worker, payment_id)
    await _post(world, f"payments/{payment_id}/release", {"outcome": "paid"})


# --- the PSP and the buyer's bank -------------------------------------------------


@dataclass(frozen=True)
class _TheirId:
    id: PspRefundId


async def refunds_there(conn: Connection, status: str) -> list[PspRefundId]:
    found = await fetch_all(
        conn,
        "SELECT id FROM fake_vendor.psp_fake_refund"
        " WHERE status::text = %(status)s ORDER BY id",
        {"status": status},
        _TheirId,
    )
    return [refund.id for refund in found]


async def end_refund(
    world: Refunding, refund_id: PspRefundId, outcome: str, push: Push
) -> bool:
    """What the buyer's bank says: a pending refund ends, or money comes back. False
    if another task ended it meanwhile."""
    told = await world.control.post(
        f"{PSP}/refunds/{refund_id}/release", json={"outcome": outcome, "push": push}
    )
    assert told.status_code in (200, 409), told.text
    return told.status_code == 200


async def script_fault(world: Refunding, operation: str, fault: str) -> None:
    scripted = await world.control.post(
        "http://mor/_fake/psp/faults",
        json={"account": "acct", "operation": operation, "fault": fault},
    )
    assert scripted.status_code == 204, scripted.text


async def send_events_again(world: Refunding, *, everything: bool) -> None:
    await _post(world, "events/redeliver", {"all": everything})


async def cut(world: Refunding) -> None:
    await _post(world, "settlements", {})


async def dashboard_refund(conn: Connection, world: Refunding, amount: int) -> bool:
    """A person refunds the first payment on the PSP's own dashboard; false if it
    refuses, as not that much is left or it gives no parts back."""
    payment_id = await one_value(
        conn,
        "SELECT id FROM fake_vendor.psp_fake_payment WHERE status = 'captured'"
        " ORDER BY id LIMIT 1",
        {},
        str,
    )
    made = await world.control.post(
        f"{PSP}/payments/{payment_id}/dashboard-refund", json={"amount_minor": amount}
    )
    assert made.status_code in (201, 409), made.text
    return made.status_code == 201


async def a_held_call_arrives(conn: Connection, world: Refunding) -> None:
    """The oldest call we gave up on reaches the PSP. With a key it is the try's own
    refund, unless the try ended without one meanwhile."""
    call = world.network.held.pop(0)
    refused = await has_row(
        conn,
        "SELECT 1 FROM refund_request"
        " WHERE idempotency_key = %(key)s AND state = 'refused'",
        {"key": call.key},
    )
    if refused or not world.keyed:
        sent = httpx2.Response(200, content=call.body).json()
        world.late.add(str(sent["reference"]))
    headers = {"content-type": "application/json"}
    if call.key is not None:
        headers["idempotency-key"] = call.key
    try:
        await world.control.post(call.url, content=call.body, headers=headers)
    except httpx2.ReadTimeout:
        pass  # a scripted hang; nobody reads the answer either way


# --- a person ---------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class StuckRefund:
    """One the staff page offers to try again, and what the PSP shows of it."""

    id: RefundId
    tries: int
    amount_minor: int
    standing: int
    room: int


async def stuck_refunds(conn: Connection) -> list[StuckRefund]:
    return await fetch_all(
        conn,
        """
        SELECT r.id, r.amount_minor,
          (SELECT count(*) FROM refund_request t WHERE t.refund_id = r.id) AS tries,
          (SELECT count(*) FROM fake_vendor.psp_fake_refund f
            WHERE f.reference = r.id::text AND f.status <> 'failed') AS standing,
          a.amount_minor - (SELECT coalesce(sum(f.amount_minor), 0)::bigint
            FROM fake_vendor.psp_fake_refund f
            WHERE f.payment_id = a.provider_payment_id AND f.status <> 'failed')
          - (SELECT coalesce(sum(d.amount_minor), 0)::bigint
            FROM fake_vendor.psp_fake_dispute d
            WHERE d.payment_id = a.provider_payment_id
              AND d.status IN ('lost', 'accepted'))
            AS room
        FROM refund r JOIN payment_attempt a ON a.id = r.attempt_id
        WHERE r.state IN ('failed', 'needs_person')
        ORDER BY r.id, a.id
        """,
        {},
        StuckRefund,
    )


async def send_try_again(
    conn: Connection, world: Refunding, refund_id: RefundId, seen: int
) -> TriedAgain | NotStuck | TriedSince | DisputeOpen:
    async with transaction(conn):
        return await try_again(conn, refund_id, seen, ACTOR, world.clock[0], world.rng)


# --- the drain --------------------------------------------------------------------


async def _catch_up_for_long(worker: Connection, world: Refunding) -> None:
    for _ in range(DRAIN_ROUNDS):
        world.clock[0] += timedelta(minutes=5)
        await catch_up(worker, world.http, world.clock[0], world.rng)


async def _pending_paid(worker: Connection, world: Refunding) -> None:
    for refund_id in await refunds_there(worker, "pending"):
        assert await end_refund(world, refund_id, "succeeded", "once")


async def _unsettled(conn: Connection) -> bool:
    """A payment, a refund, money that came back or that a dispute moved, which no batch
    has."""
    return await one_value(
        conn,
        """
        SELECT EXISTS (SELECT 1 FROM fake_vendor.psp_fake_payment p
            WHERE p.status = 'captured' AND NOT EXISTS (
              SELECT 1 FROM fake_vendor.psp_fake_settled s WHERE s.payment_id = p.id))
          OR EXISTS (SELECT 1 FROM fake_vendor.psp_fake_event v
            WHERE v.kind = 'refund_succeeded' AND NOT EXISTS (
              SELECT 1 FROM fake_vendor.psp_fake_refund_settled s
              WHERE s.refund_id = v.refund_id AND s.type = 'refund'))
          OR EXISTS (SELECT 1 FROM fake_vendor.psp_fake_refund f
            JOIN fake_vendor.psp_fake_event v ON v.refund_id = f.id
            WHERE f.status = 'failed' AND v.kind = 'refund_succeeded'
              AND NOT EXISTS (SELECT 1 FROM fake_vendor.psp_fake_refund_settled s
                WHERE s.refund_id = f.id AND s.type = 'refund_returned'))
          OR EXISTS (SELECT 1 FROM fake_vendor.psp_fake_event v
            WHERE v.kind IN ('dispute_funds_taken', 'dispute_funds_returned')
              AND NOT EXISTS (SELECT 1 FROM fake_vendor.psp_fake_dispute_settled s
                WHERE s.event_id = v.id))
        """,
        {},
        bool,
    )


async def _settle_everything(worker: Connection, world: Refunding) -> None:
    """The PSP pays nothing out while refunds and disputes leave less than its smallest
    payout, so other buyers pay until it does; then all of it is read. A dispute that is
    lost and won many times, beside cancelled orders, took more than 12 of them."""
    for _ in range(60):
        await cut(world)
        if not await _unsettled(worker):
            break
        await take_payment(
            worker, world, "invoiced", Money(30_000, Currency.SGD), 1, "card"
        )
    else:
        raise AssertionError("the PSP never settled it all")
    for _ in range(3):
        world.clock[0] += world.shop.account.settlement_interval
        await catch_up(worker, world.http, world.clock[0], world.rng)
    await _catch_up_for_long(worker, world)


async def drain_refunds(worker: Connection, world: Refunding) -> None:
    """Faults off, every call and all news arrived, every pending refund paid, and
    settled. Then a person tries each stuck one again that the PSP can still pay."""
    async with transaction(worker):
        await psp_faults_off(worker)
    world.network.refuse_next = 0
    world.network.crash_next = None
    world.network.hold_next_refund = False
    while world.network.held:
        await a_held_call_arrives(worker, world)
    await _catch_up_for_long(worker, world)
    await _pending_paid(worker, world)
    await send_events_again(world, everything=False)
    await _catch_up_for_long(worker, world)
    await _settle_everything(worker, world)
    tried = 0
    for stuck in await stuck_refunds(worker):
        # Read again: the one before it may have taken what was left.
        for now in await stuck_refunds(worker):
            if now.id != stuck.id or now.standing > 0 or now.room < now.amount_minor:
                continue
            sent = await send_try_again(worker, world, now.id, now.tries)
            assert isinstance(sent, TriedAgain), (now, sent)
            tried += 1
            await _catch_up_for_long(worker, world)
            await _pending_paid(worker, world)
            await _catch_up_for_long(worker, world)
    if tried > 0:
        await _settle_everything(worker, world)
