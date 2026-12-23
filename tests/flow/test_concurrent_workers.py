"""Layer 3 (design-architecture.md §10): real workers on their own connections
against the same rows, at once (echo jobs, invoice numbers, a webhook racing
a capture). It checks that the locks do what the serial fuzzer assumes; the
probes are in `tests/concurrent/test_probe_runs.py`."""

import asyncio
import random
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import conventions_core.tasks
import httpx2
from conventions_core.tasks import Handle
from messaging_kit.outcome import Done, Failed, Ran, RunResult
from messaging_kit.postgresql import (
    finish_delivery,
    try_lock_aggregate,
    unlock_aggregate,
)
from postgresql_kit.connection import transaction
from postgresql_kit.rows import fetch_all, one_value

import mor.payments.flow
from mor.audit import Actor, ActorKind
from mor.db.connect import connect
from mor.dev_vendors.echo import make_app
from mor.echo.flow import create_echo_account, create_echo_job
from mor.echo.port import EchoProvider
from mor.ids import ActorId, PaymentAttemptId
from mor.messaging.guard import DuplicateGuard
from mor.messaging.routing import ConsumerName
from mor.messaging.worker import find_candidates, run_one
from mor.payments.flow import CaptureCall
from mor.payments.transitions import AttemptState
from mor.psp.port import CaptureMode, StatusMode
from tests.helpers import ENV, NO_HTTP, advisory_locks_held, count_rows, never_answer
from tests.payments.support import (
    FAT_SALE_KEYED,
    SGD_PRICE,
    Setup,
    Wiring,
    approve_at_the_psp,
    attempts_of,
    drain,
    drain_all_but_invoices,
    pay_on_page,
    quoted_session,
    release,
    with_setup,
)
from tests.races import (
    new_race,
    run_race,
    turns_from,
    waited_at_a_lock,
    work_until_idle,
)


@dataclass(frozen=True)
class _Invoice:
    number: int


@dataclass(frozen=True)
class _DueDelivery:
    consumer: ConsumerName


NOW = datetime(2026, 11, 16, 9, 30, tzinfo=UTC)
WORKERS = 6
ECHO_JOBS_PER_PROVIDER = 30


def test_many_workers_send_every_echo_once_across_the_call(
    database_url: str, rng: random.Random
) -> None:
    # The advisory lock is held across the vendor call, between two commits.
    # Without it a second worker sees a `sent` request with no answer and,
    # on `plain`, hands a job that is being sent to a person.
    # Off the scheduler until the echo flow goes (6c): its fake opens its own
    # connections, so asyncio decides the order here.
    async def scenario() -> list[RunResult]:
        async with await connect(database_url) as conn, transaction(conn):
            for provider in EchoProvider:
                flavour = provider.value.removeprefix("fake_")
                account_id = await create_echo_account(
                    conn,
                    provider,
                    f"http://fake/_fake/echo/{flavour}/acct",
                    timedelta(seconds=5),
                )
                for _ in range(ECHO_JOBS_PER_PROVIDER):
                    await create_echo_job(
                        conn,
                        account_id,
                        "hello",
                        Actor(ActorKind.SYSTEM, ActorId("test")),
                        NOW,
                        rng,
                    )
        results: list[RunResult] = []

        async def work(http: httpx2.AsyncClient) -> None:
            async with await connect(database_url) as conn:
                await work_until_idle(conn, http, NOW, rng, results, limit=20)

        tasks = conventions_core.tasks.plain()
        transport = httpx2.ASGITransport(
            app=make_app(database_url, NO_HTTP, never_answer)
        )
        async with httpx2.AsyncClient(transport=transport) as http:
            workers: list[Handle[None]] = []
            for number in range(1, WORKERS + 1):
                workers.append(tasks["spawn"](f"worker {number}", work(http)))
            for worker in workers:
                await tasks["wait_any"]("a worker's end", [worker])
                tasks["result"](worker)
        return results

    results = asyncio.run(scenario())

    for result in results:
        assert not isinstance(result, Failed), result

    async def checks() -> None:
        jobs = 3 * ECHO_JOBS_PER_PROVIDER
        echoed = "SELECT count(*) FROM echo_job WHERE state = 'echoed'"
        assert await count_rows(database_url, echoed) == jobs
        made = "SELECT count(*) FROM fake_vendor.echo"
        assert await count_rows(database_url, made) == jobs
        assert await advisory_locks_held(database_url) == 0

    asyncio.run(checks())


INVOICED_ORDERS = 24


def test_many_workers_number_invoices_without_a_gap(database_url: str) -> None:
    """Paid orders waiting for their invoices, issued by workers at once:
    the series row's lock hands out 1…n, each once."""

    async def body(setup: Setup) -> None:
        await approve_at_the_psp(setup)
        await drain_all_but_invoices(setup)
        for _ in range(INVOICED_ORDERS - 1):
            quoted = await quoted_session(
                setup.url, setup.shop.merchant_id, SGD_PRICE, setup.rng, setup.clock[0]
            )
            paid = Setup(
                url=setup.url,
                wired=setup.wired,
                clock=setup.clock,
                rng=setup.rng,
                shop=setup.shop,
                session_id=quoted.session_id,
                option=quoted.option,
            )
            await approve_at_the_psp(paid)
            await drain_all_but_invoices(paid)
        assert await count_rows(setup.url, "SELECT count(*) FROM invoice") == 0
        results: list[RunResult] = []
        race = new_race(turns_from(setup.rng))

        async def work() -> None:
            async with await connect(
                setup.url, open_connection=race.open_connection
            ) as conn:
                await work_until_idle(
                    conn, NO_HTTP, setup.clock[0], setup.rng, results, limit=5
                )

        await run_race(setup.url, race, [work() for _ in range(WORKERS)])
        assert waited_at_a_lock(race), "no worker waited for another"
        for result in results:
            assert not isinstance(result, Failed), result
        async with await connect(setup.url) as conn:
            invoices = await fetch_all(
                conn, "SELECT number FROM invoice ORDER BY number", {}, _Invoice
            )
            next_number = await one_value(
                conn, "SELECT next_number FROM invoice_series", {}, int
            )
        numbers = [issued.number for issued in invoices]
        assert numbers == list(range(1, INVOICED_ORDERS + 1))
        assert next_number == INVOICED_ORDERS + 1
        assert await advisory_locks_held(setup.url) == 0

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


def test_a_webhook_is_applied_while_the_capture_call_is_out(
    database_url: str,
) -> None:
    """A local consumer does not wait for an effect's advisory lock
    (design-messaging.md §6): the PSP's `captured` webhook is applied
    while our capture call is still out, and the capture's `complete` then
    finds the attempt captured and changes nothing more."""
    wiring = Wiring(
        status_mode=StatusMode.PUSH_FAT,
        capture_mode=CaptureMode.AUTHORISE_CAPTURE,
        guard=DuplicateGuard.VENDOR_CONSTRAINT,
    )

    async def body(setup: Setup) -> None:
        await pay_on_page(setup)
        await drain(setup)
        (attempt,) = await attempts_of(setup)
        await release(setup, attempt, "paid")
        now = setup.clock[0]
        other = await connect(setup.url)
        # Everything up to the capture: the authorised webhook.
        capture = None
        for _ in range(20):
            for found in await find_candidates(other, now, 50):
                if found.consumer == ConsumerName.PSP_PAYMENT_CAPTURE:
                    capture = found
                else:
                    result = await run_one(
                        other, setup.wired.http, ENV, found, now, setup.rng
                    )
                    assert not isinstance(result, Failed), result
            if capture is not None:
                break
        assert capture is not None
        capturing = await connect(setup.url)
        try:
            async with other:
                # The capture: prepared, the call made (the fake pushes the
                # `captured` webhook during it), no `complete` yet.
                assert await try_lock_aggregate(capturing, capture)
                attempt_id = PaymentAttemptId(capture.aggregate_id)
                async with transaction(capturing):
                    prepared = await mor.payments.flow.prepare_capture(
                        capturing, attempt_id, now, setup.rng
                    )
                assert isinstance(prepared, CaptureCall)
                answer = await mor.payments.flow.send_capture(
                    setup.wired.http, ENV, prepared
                )

                # Meanwhile another worker applies the webhook on the same
                # attempt, which used to wait as "busy".
                applied = False
                for _ in range(10):
                    for found in await find_candidates(other, now, 50):
                        if found == capture:
                            continue
                        result = await run_one(
                            other, setup.wired.http, ENV, found, now, setup.rng
                        )
                        assert not isinstance(result, Failed), result
                        if found.consumer == ConsumerName.PAYMENT_EVENT_APPLY:
                            assert isinstance(result, Ran), result
                            applied = True
                assert applied
                (attempt,) = await attempts_of(setup)
                assert attempt.state == AttemptState.CAPTURED

            async with transaction(capturing):
                completed = await mor.payments.flow.complete_capture(
                    capturing, attempt_id, prepared, answer, now, setup.rng
                )
                assert isinstance(completed, Done), completed
                await finish_delivery(capturing, capture, now)
        finally:
            await unlock_aggregate(capturing, capture)
            await capturing.close()
        await drain(setup)

        (attempt,) = await attempts_of(setup)
        assert attempt.state == AttemptState.CAPTURED
        charges = "SELECT count(*) FROM fake_vendor.psp_fake_charge"
        assert await count_rows(setup.url, charges) == 1
        assert await count_rows(setup.url, "SELECT count(*) FROM order_") == 1
        assert await count_rows(setup.url, "SELECT count(*) FROM journal_entry") == 1
        # Nothing due is left open (the session's expiry is due tomorrow).
        async with await connect(setup.url) as conn:
            due = await fetch_all(
                conn,
                "SELECT consumer FROM outbox_delivery"
                " WHERE handled_at IS NULL AND not_before <= %(now)s",
                {"now": setup.clock[0]},
                _DueDelivery,
            )
            assert due == []
        assert await advisory_locks_held(setup.url) == 0

    asyncio.run(with_setup(database_url, wiring, body))
