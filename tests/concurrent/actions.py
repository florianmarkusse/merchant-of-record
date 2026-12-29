"""What the drivers of the concurrent flow runs do alike: a buyer pays, the PSP
releases a payment, a local step crashes, a handled fact is met again. Each
takes the run (`tests/concurrent/run.py`) and opens its own connection, so that
the workers' statements go in between."""

import random
from collections.abc import Container, Sequence
from dataclasses import dataclass

import httpx2
from messaging_kit.outcome import Ran
from postgresql_kit.connection import transaction
from postgresql_kit.rows import fetch_all, one_value

from mor.db.connect import Connection
from mor.ids import PspPaymentId
from mor.messaging.delivery import Candidate
from mor.messaging.routing import ConsumerName, Local, consumer_kind
from mor.messaging.worker import find_candidates, run_one
from mor.payments.flow import pay
from tests.concurrent.run import Run, drain, idle, open_ours, stream
from tests.flow.payment_checks import (
    StoredDelivery,
    crash_in_a_local_step,
    due_locally,
    handled_locally,
    meet_again,
)
from tests.helpers import ENV, KEYS
from tests.payments.support import ACTOR, QuotedSession


# How often the driver looks for a fact that is due before giving up.
DUE_LOOKS = 10


async def press_pay(run: Run, session: QuotedSession) -> None:
    """A buyer presses pay. On a session paying already, or whose quote
    lapsed, it is refused as a value, and nothing is committed but what
    `pay` made."""
    async with await open_ours(run) as conn, transaction(conn):
        await pay(
            conn,
            session.session_id,
            session.option,
            "card",
            "http://mor/c/back",
            ACTOR,
            run.clock[0],
            stream(run),
        )


@dataclass(frozen=True)
class _WaitingPayment:
    id: PspPaymentId


async def waiting_payments(conn: Connection) -> list[PspPaymentId]:
    payments = await fetch_all(
        conn,
        "SELECT id FROM fake_vendor.psp_fake_payment"
        " WHERE status = 'requires_action' ORDER BY id",
        {},
        _WaitingPayment,
    )
    return [waiting.id for waiting in payments]


async def _ask_release(
    control: httpx2.AsyncClient, payment_id: PspPaymentId, push: str
) -> httpx2.Response:
    return await control.post(
        f"http://mor/_fake/psp/acct/payments/{payment_id}/release",
        json={"outcome": "paid", "push": push},
    )


async def release_payment(
    control: httpx2.AsyncClient, payment_id: PspPaymentId, push: str
) -> None:
    response = await _ask_release(control, payment_id, push)
    assert response.status_code == 200, response.text


async def the_psp_releases_a_payment(
    run: Run, control: httpx2.AsyncClient, rng: random.Random
) -> None:
    """Refused if a worker cancelled the payment since we looked."""
    async with await open_ours(run) as conn:
        waiting = await waiting_payments(conn)
    if waiting:
        push = rng.choice(("once", "once", "twice"))
        response = await _ask_release(control, rng.choice(waiting), push)
        if response.status_code != 200:
            assert response.status_code == 409, response.text
            assert response.json()["error"] == "not_waiting", response.text


@dataclass(frozen=True)
class _AttemptCount:
    state: str
    attempts: int


async def all_paid(
    run: Run, control: httpx2.AsyncClient, sessions: Sequence[QuotedSession]
) -> None:
    """Every buyer pays and every payment is released, until no attempt is
    open; each round the clock passes the retries. A buyer whose quote
    lapsed meanwhile is refused and has no order."""
    for _ in range(20):
        for session in sessions:
            await press_pay(run, session)
        await drain(run, 1)
        async with await open_ours(run) as conn:
            waiting = await waiting_payments(conn)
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
            await release_payment(control, payment_id, "once")
        await drain(run, 1)
    async with await open_ours(run) as conn:
        attempts = await fetch_all(
            conn,
            "SELECT state::text AS state, count(*) AS attempts FROM payment_attempt"
            " GROUP BY 1 ORDER BY 1",
            {},
            _AttemptCount,
        )
    raise AssertionError(f"attempts still open: {attempts}")


async def a_local_step_crashes(
    run: Run, rng: random.Random, among: Container[ConsumerName]
) -> ConsumerName | None:
    """Which step crashed; none if none was due."""
    async with await open_ours(run) as conn:
        due = await find_candidates(conn, run.clock[0], 50)
    local: list[Candidate] = []
    for candidate in due:
        if candidate.consumer in among and isinstance(
            consumer_kind(candidate.consumer), Local
        ):
            local.append(candidate)
    if not local:
        return None
    chosen = rng.choice(local)
    await crash_in_a_local_step(
        chosen, run.clock[0], stream(run), open_connection=run.open_connection
    )
    return chosen.consumer


async def _met_again(
    run: Run,
    rng: random.Random,
    among: Container[ConsumerName],
    found: Sequence[StoredDelivery],
) -> ConsumerName | None:
    meetable: list[StoredDelivery] = []
    for delivery in found:
        if ConsumerName(delivery.consumer) in among:
            meetable.append(delivery)
    if not meetable:
        return None
    chosen = rng.choice(meetable)
    await meet_again(
        chosen, run.clock[0], stream(run), open_connection=run.open_connection
    )
    return ConsumerName(chosen.consumer)


async def a_fact_is_met_again(
    run: Run, rng: random.Random, among: Container[ConsumerName]
) -> ConsumerName | None:
    """Which step met its handled fact again; none if none was handled."""
    async with await open_ours(run) as conn:
        handled = await handled_locally(conn)
    return await _met_again(run, rng, among, handled)


async def a_due_fact_is_met_twice(
    run: Run, rng: random.Random, consumer: ConsumerName
) -> bool:
    """A fact not handled yet handed to its consumer beside the worker that
    runs its delivery, before or after it: only the lock the step takes on its
    row keeps the two apart. Looked for again whenever there is news, as it is
    due only until a worker commits; false if none came."""
    for _ in range(DUE_LOOKS):
        async with await open_ours(run) as conn:
            due = await due_locally(conn, run.clock[0])
        met = await _met_again(run, rng, (consumer,), due)
        if met is not None:
            return True
        await idle(run)
    return False


async def run_all_but(
    run: Run,
    conn: Connection,
    http: httpx2.AsyncClient,
    withheld: Container[ConsumerName],
) -> None:
    """Before the tasks start: every delivery due now, one after the other, but
    those of `withheld`, which the workers then meet all at once."""
    ran = True
    while ran:
        ran = False
        for candidate in await find_candidates(conn, run.clock[0], 100):
            if candidate.consumer in withheld:
                continue
            result = await run_one(
                conn, http, ENV, KEYS, candidate, run.clock[0], stream(run)
            )
            assert isinstance(result, Ran), result
            ran = True
