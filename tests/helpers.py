import random
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable, Container
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal, LiteralString

import conventions_core.tasks
import httpx2
import postgresql_kit.connection
import psycopg
from email_kit.dev import OutgoingEmail
from fuzz_check import replay
from messaging_kit.outcome import Failed
from postgresql_kit.administration import replace_database_async
from postgresql_kit.connection import Connect, transaction
from postgresql_kit.migration_runner import Migrated
from postgresql_kit.rows import (
    all_values,
    has_row,
    one_value,
)
from postgresql_test_kit.digest import table_digests_async
from postgresql_test_kit.reset import reset_async
from starlette.types import ASGIApp, Receive, Scope, Send

import mor.dev_vendors.app
import mor.dev_vendors.connection
import mor.web.main
import tests.cluster
from mor.carriers.accounts import create_carrier_account
from mor.carriers.records import CarrierProvider, PriceExpiry
from mor.config import DEV_SECRET_KEYS, Environment, Settings
from mor.db.connect import Connection, connect
from mor.db.migrate import migrate
from mor.dev_vendors.migrate import migrate_fakes
from mor.emails import into_mailbox
from mor.ids import CarrierCode
from mor.messaging.delivery import (
    Candidate,
)
from mor.messaging.routing import (
    ConsumerName,
    Effect,
    EffectConsumer,
    Local,
    LocalConsumer,
    consumer_kind,
)
from mor.messaging.worker import find_candidates, run_one
from mor.provider_accounts import ProviderAccountKind
from mor.sealed import parse_secret_keys


# What the tests encrypt secrets with (`mor.sealed`).
KEYS = parse_secret_keys(DEV_SECRET_KEYS)

# The suite's own databases on the checkout's test cluster, dropped and
# recreated by every run (isolated per pytest-xdist worker when set).
TEST_URL = tests.cluster.url(tests.cluster.TEST_DB)
SCRATCH_URL = tests.cluster.url(tests.cluster.SCRATCH_DB)


async def recreate_test_database() -> None:
    """Recreate the suite's test database while the caller holds its run lock."""
    at = datetime(2026, 1, 1, tzinfo=UTC)
    await replace_database_async(TEST_URL)
    ours = await migrate(TEST_URL, at)
    assert isinstance(ours, Migrated), ours
    fakes = await migrate_fakes(TEST_URL, Environment.TEST, at)
    assert isinstance(fakes, Migrated), fakes


async def empty_tables(database_url: str) -> None:
    """Reset application and fake-vendor tables before the next test or replay."""
    async with await postgresql_kit.connection.connect(database_url) as conn:
        async with transaction(conn):
            await reset_async(conn, scope="public_and_fake_vendor")
        # Every TRUNCATE rewrites the catalog's rows, which the cluster's
        # autovacuum=off leaves: without this, 2,400 examples left 114 MB
        # and slowed each emptying from 55 to 77 ms.
        await conn.execute("VACUUM pg_class")


async def fake_carrier(conn: Connection, now: datetime, rng: random.Random) -> None:
    """The account at the fake carrier that the synthetic services are routed to."""
    await create_carrier_account(
        conn,
        CarrierCode("carrier"),
        CarrierProvider.FAKE,
        ProviderAccountKind.FAKE,
        "http://mor/_fake/carrier/keyed/acct",
        VENDOR_TIMEOUT,
        timedelta(hours=24),
        PriceExpiry.CARRIER_FIRST,
        now,
        rng,
    )


async def advisory_locks_held(database_url: str) -> int:
    """Advisory locks held in this database by any session: a worker must
    leave none. Only this database: the run itself holds one in another
    (`tests.cluster.only_run`)."""
    async with await connect(database_url) as conn:
        return await one_value(
            conn,
            "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory'"
            " AND database = (SELECT oid FROM pg_database"
            " WHERE datname = current_database())",
            {},
            int,
        )


async def count_rows(url: str, sql: LiteralString) -> int:
    """The single count a `SELECT count(*) …` gives."""
    async with await connect(url) as conn:
        return await one_value(conn, sql, {}, int)


async def fact_types(url: str, aggregate_id: uuid.UUID) -> list[str]:
    """The facts sent about it, oldest first."""
    async with await connect(url) as conn:
        facts = await all_values(
            conn,
            "SELECT message_type::text AS message_type FROM outbox"
            " WHERE aggregate_id = %(aggregate_id)s"
            " ORDER BY seq",
            {"aggregate_id": aggregate_id},
            str,
        )
    return facts


async def carrier_faults_off(conn: Connection) -> None:
    """Every fault scripted at the fake carrier and not yet met goes, locked
    first in their order (the row-order check, `tests/row_order/`)."""
    await conn.execute(
        """
        WITH faults AS (
          SELECT seq FROM fake_vendor.carrier_fault ORDER BY seq FOR UPDATE
        )
        DELETE FROM fake_vendor.carrier_fault f USING faults WHERE f.seq = faults.seq
        """
    )


async def carrier_faults_waiting(conn: Connection) -> int:
    """How many scripted at the fake carrier are not yet met."""
    return await one_value(
        conn, "SELECT count(*)::int FROM fake_vendor.carrier_fault", {}, int
    )


async def shop_faults_off(conn: Connection) -> None:
    """The same at the fake shop platform."""
    await conn.execute(
        """
        WITH faults AS (
          SELECT seq FROM fake_vendor.shop_fake_fault ORDER BY seq FOR UPDATE
        )
        DELETE FROM fake_vendor.shop_fake_fault f USING faults WHERE f.seq = faults.seq
        """
    )


async def shop_faults_waiting(conn: Connection) -> int:
    return await one_value(
        conn, "SELECT count(*)::int FROM fake_vendor.shop_fake_fault", {}, int
    )


async def trace_state(conn: Connection) -> None:
    """What the database holds now, for the replay check
    (docs/design-replay.md); nothing when no trace is written."""
    if replay.tracing():
        replay.write_table_digests(await table_digests_async(conn))


ENV = Environment.TEST


def _no_outside_calls(request: httpx2.Request) -> httpx2.Response:
    raise AssertionError(f"unexpected outside call: {request.url}")


# For tests whose consumers never call out (the probe): any request fails.
NO_HTTP = httpx2.AsyncClient(transport=httpx2.MockTransport(_no_outside_calls))


class WorkerCrash(BaseException):
    """The worker's process dying in the middle of a call. Not an
    `Exception`, so the worker's own failure handling never sees it, as it
    would not see a killed process."""


# When the network kills the worker: before the request leaves (the vendor
# never hears of it) or after the vendor answered (its work done, the
# answer lost).
type CrashPoint = Literal["before_send", "after_answer"]


@dataclass(frozen=True, kw_only=True)
class HeldCall:
    """A call for a refund still on its way when we gave up on its answer: the PSP
    gets it whenever the test sends it on (`tests.flow.refund_actions`)."""

    url: str
    key: str | None
    body: bytes


class RefusingTransport(httpx2.AsyncBaseTransport):
    """The network between us and the fakes: the fakes' app in-process, plus
    "connection refused", a worker's crash and a call that arrives late, on
    demand, which no app can produce. A fake of the network, not of our code.
    Inherits because httpx2 transports must. A concurrent run gives other tasks
    their turns in `answered`, between a vendor's answer and our code."""

    def __init__(
        self,
        inner: httpx2.AsyncBaseTransport,
        answered: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self.inner = inner
        self.answered = answered
        self.refuse_next = 0
        self.crash_next: CrashPoint | None = None
        self.lose_next_answer = False
        self.hold_next_refund = False
        self.held: list[HeldCall] = []
        # How often each idempotency key reached a vendor, whatever it answered.
        self.arrived: Counter[str] = Counter()

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        if self.refuse_next > 0:
            self.refuse_next -= 1
            raise httpx2.ConnectError("connection refused", request=request)
        if self.crash_next == "before_send":
            self.crash_next = None
            raise WorkerCrash
        if self.hold_next_refund and request.method == "POST":
            if request.url.path.endswith("/refunds"):
                self.hold_next_refund = False
                self.held.append(
                    HeldCall(
                        url=str(request.url),
                        key=request.headers.get("idempotency-key"),
                        body=await request.aread(),
                    )
                )
                raise httpx2.ReadTimeout("no answer: still on its way", request=request)
        key = request.headers.get("idempotency-key")
        if key is not None:
            self.arrived[key] += 1
        response = await self.inner.handle_async_request(request)
        if self.lose_next_answer:
            self.lose_next_answer = False
            raise httpx2.ReadTimeout("the answer was lost", request=request)
        if self.answered is not None:
            await self.answered()
        if self.crash_next == "after_answer":
            self.crash_next = None
            raise WorkerCrash
        return response


async def time_out_at_once() -> None:
    """A fake vendor's hang (`timeout_after_work`) as the network sees it:
    the work is done and the call ends as a timeout now, not after a wall
    clock ran out (`mor.dev_vendors.hang`). Our clients take a transport timeout
    and their own `asyncio.timeout` alike as "no answer"; the tests that
    build a fake by hand take `never_answer` for the latter."""
    raise httpx2.ReadTimeout("the fake vendor hung: timed out at once")


async def never_answer() -> None:
    """A fake vendor's hang that only the caller's own timeout ends."""
    tasks = conventions_core.tasks.plain()
    never = conventions_core.tasks.new_signal()
    await tasks["wait_any"]("an answer that never comes", [never])


# Every vendor account's timeout under `wire()`. No call ever needs it (a
# hang ends at once there), so it only has to be longer than the slowest
# answer: a stalled event loop once took 148 ms against 100 ms, a timeout
# the replay did not see, and the soak failed as flaky (20-Nov-2026). In a
# concurrent run a call stands still while other tasks take their turns, so it
# is longer than a whole run.
VENDOR_TIMEOUT = timedelta(minutes=30)


def settings_at(
    url: str,
    environment: Environment = ENV,
    *,
    staff_sign_in_required: bool = False,
) -> Settings:
    """Our app's settings in a test, on the database at `url`."""
    return Settings(
        environment=environment,
        database_url=url,
        self_url="http://mor",
        fake_psp_origin="http://fake-psp.shops.mor",
        storefront_origin="http://{slug}.shops.mor",
        secret_keys=KEYS,
        staff_sign_in_required=staff_sign_in_required,
    )


@dataclass(kw_only=True)
class Wired:
    """Our app with the fakes mounted, all in-process. `http` is how our
    code reaches vendors (through `network`, which can refuse); the fakes'
    webhooks come back into our app through their own client."""

    app: ASGIApp
    http: httpx2.AsyncClient
    network: RefusingTransport
    mailbox: list[OutgoingEmail]  # what our app sent, oldest first
    # How the fakes reach us: webhooks, and our extension in a fake shop.
    from_fakes: RefusingTransport
    control: httpx2.AsyncClient  # test control: bypasses the refusing network


def wire(
    database_url: str,
    clock: Callable[[], datetime],
    make_rng: Callable[[], random.Random],
    *,
    open_connection: Connect = postgresql_kit.connection.connect,
    open_at_fakes: Connect = mor.dev_vendors.connection.connect,
    answered: Callable[[], Awaitable[None]] | None = None,
    staff_sign_in_required: bool = False,
) -> Wired:
    """A concurrent run hands in its scheduler's connections, ours and the
    fakes', and its turn at a vendor's answer (`tests/concurrent/run.py`)."""
    # Our app mounts the fakes and the fakes post webhooks to our app: the
    # fakes' client forwards to an app that exists only a line later.
    built: list[ASGIApp] = []
    mailbox: list[OutgoingEmail] = []

    async def our_app(scope: Scope, receive: Receive, send: Send) -> None:
        await built[0](scope, receive, send)

    from_fakes = RefusingTransport(httpx2.ASGITransport(app=our_app))
    outgoing = httpx2.AsyncClient(transport=from_fakes)
    fakes = mor.dev_vendors.app.make_app(
        database_url, open_at_fakes, outgoing, clock, time_out_at_once
    )
    network = RefusingTransport(httpx2.ASGITransport(app=our_app), answered)
    http = httpx2.AsyncClient(transport=network)
    app = mor.web.main.make_app(
        settings_at(database_url, staff_sign_in_required=staff_sign_in_required),
        mor.web.main.Fakes(fakes, outgoing),
        clock,
        make_rng,
        open_connection,
        http,
        into_mailbox(mailbox),
    )
    built.append(app)
    return Wired(
        app=app,
        http=http,
        network=network,
        from_fakes=from_fakes,
        mailbox=mailbox,
        control=httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app)),
    )


async def deliver(
    worker: Connection,
    http: httpx2.AsyncClient,
    candidate: Candidate,
    now: datetime,
    rng: random.Random,
) -> None:
    """The worker runs one delivery, or finds it done or busy. One that fails is a
    bug of ours."""
    result = await run_one(worker, http, ENV, KEYS, candidate, now, rng)
    assert not isinstance(result, Failed), result


async def due_of(
    conn: Connection, now: datetime, among: Container[ConsumerName]
) -> list[Candidate]:
    due: list[Candidate] = []
    for candidate in await find_candidates(conn, now, 100):
        if candidate.consumer in among:
            due.append(candidate)
    return due


async def run_only(
    worker: Connection,
    http: httpx2.AsyncClient,
    among: Container[ConsumerName],
    now: datetime,
    rng: random.Random,
) -> None:
    """What is due of `among`, and what it leads to of them."""
    for _ in range(100):
        due = await due_of(worker, now, among)
        if not due:
            return
        for candidate in due:
            await deliver(worker, http, candidate, now, rng)
    raise AssertionError("the worker never caught up")


async def run_all_but(
    worker: Connection,
    http: httpx2.AsyncClient,
    withheld: Container[ConsumerName],
    now: datetime,
    rng: random.Random,
) -> None:
    """All that is due and what it leads to, but `withheld`."""
    among = [consumer for consumer in ConsumerName if consumer not in withheld]
    await run_only(worker, http, among, now, rng)


async def crash(conn: psycopg.AsyncConnection[tuple[object, ...]]) -> None:
    """Close a connection as a crashed worker would, and wait until its
    server process is gone. PostgreSQL frees the connection's advisory
    locks as that process exits, a moment after the client closes; a check
    right after must not see that moment. Production needs no such wait:
    a worker that meets the lock in it gets "busy" and tries later."""
    pid = conn.info.backend_pid
    await conn.close()
    async with await postgresql_kit.connection.connect(TEST_URL) as probe:
        # Only ends a test whose process never does.
        for _ in range(100_000):
            alive = await has_row(
                probe,
                "SELECT 1 FROM pg_stat_activity WHERE pid = %(pid)s",
                {"pid": pid},
            )
            if not alive:
                return
    raise AssertionError(f"backend {pid} still alive long after close")


async def crash_around_a_call(
    candidate: Candidate,
    with_call: bool,
    http: httpx2.AsyncClient,
    network: RefusingTransport,
    now: datetime,
    rng: random.Random,
) -> bool:
    """A worker runs the delivery and dies at its first vendor call: before
    the request is sent, or (`with_call`) after the vendor answered. Its
    committed steps stay; its advisory lock goes with its connection. True
    if it died; False if the delivery called no vendor (it ran to its end,
    or was busy, not due or handled)."""
    network.crash_next = "after_answer" if with_call else "before_send"
    crashing = await connect(TEST_URL)
    try:
        try:
            await run_one(crashing, http, ENV, KEYS, candidate, now, rng)
        except WorkerCrash:
            return True
        return False
    finally:
        network.crash_next = None
        await crash(crashing)


def local_consumer(candidate: Candidate) -> LocalConsumer:
    """The candidate's consumer, which the test knows is a local one."""
    kind = consumer_kind(candidate.consumer)
    assert isinstance(kind, Local), candidate
    return kind.consumer


def effect_consumer(candidate: Candidate) -> EffectConsumer:
    """The candidate's consumer, which the test knows is an effect one."""
    kind = consumer_kind(candidate.consumer)
    assert isinstance(kind, Effect), candidate
    return kind.consumer
