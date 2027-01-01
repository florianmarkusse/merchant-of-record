"""Live updates over SSE: bridge shutdown, database notifications, waiting
streams, and graceful close of idle connections."""

import asyncio
import random
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlencode

import conventions_core.tasks
import httpx2
import postgresql_kit.connection
import psycopg
from conventions_core.tasks import Signal, Tasks, is_set, new_signal, set_signal
from fuzz_check import postgresql_scheduler, scheduler
from starlette.types import ASGIApp, Message, Scope
from sync_kit.hub import close_hub, publish_topic

from mor.checkout.sessions import find_session
from mor.db.connect import Connection, connect
from mor.emails import into_mailbox
from mor.live_topics import checkout_topic, order_topic
from mor.orders.store import order_by_session
from mor.public_ids import session_public_id
from mor.web import buyer
from mor.web.live import Live
from mor.web.main import make_app
from tests.cluster import ADMIN_URL
from tests.helpers import empty_tables, settings_at
from tests.payments.support import (
    FAT_SALE_KEYED,
    Setup,
    attempts_of,
    drain,
    pay_on_page,
    with_setup,
)
from tests.run_clock import RUN_START


REPO = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class _SseEvent:
    name: str
    data: str


@dataclass(frozen=True, kw_only=True)
class _StreamResult:
    status: int
    headers: dict[bytes, bytes]
    events: list[_SseEvent]
    ended: bool


def _parse_events(raw: bytes) -> list[_SseEvent]:
    parsed: list[_SseEvent] = []
    for block in raw.decode("utf-8").split("\n\n"):
        if not block.strip() or block.startswith(":"):
            continue
        event = ""
        data = ""
        for line in block.splitlines():
            if line.startswith("event: "):
                event = line.removeprefix("event: ")
            elif line.startswith("data: "):
                data = line.removeprefix("data: ")
        if event:
            parsed.append(_SseEvent(event, data))
    return parsed


async def _collect_stream(
    app: ASGIApp,
    tasks: Tasks,
    path: str,
    query: str,
    *,
    stop_after_events: int,
    after_first_event: Signal | None = None,
    host: str = "mor",
) -> _StreamResult:
    scope: Scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": query.encode("ascii"),
        "headers": [(b"host", host.encode("ascii"))],
        "root_path": "",
    }
    disconnected = new_signal()
    status = 0
    headers: dict[bytes, bytes] = {}
    body = bytearray()
    events: list[_SseEvent] = []
    stream_ended = False

    async def receive() -> Message:
        await tasks["wait_any"]("stream disconnect", [disconnected])
        return {"type": "http.disconnect"}

    async def send(message: Message) -> None:
        nonlocal status, stream_ended
        if message["type"] == "http.response.start":
            status = int(message["status"])
            for name, value in message.get("headers", []):
                headers[name.lower()] = value
        elif message["type"] == "http.response.body":
            chunk = bytes(message.get("body", b""))
            body.extend(chunk)
            events[:] = _parse_events(bytes(body))
            if after_first_event is not None and events:
                set_signal(after_first_event)
            if not message.get("more_body", False):
                stream_ended = True
                set_signal(disconnected)
            elif len(events) >= stop_after_events:
                set_signal(disconnected)

    await app(scope, receive, send)
    return _StreamResult(
        status=status, headers=headers, events=events, ended=stream_ended
    )


async def _no_sleep(seconds: float) -> None:
    return None


def test_live_bridge_shutdown_replays(database_url: str, rng: random.Random) -> None:
    async def exercise(seed: int) -> list[str]:
        turn = seed

        def pick(count: int, locks: bool) -> int:
            nonlocal turn
            turn += 1
            return turn % count

        schedule = postgresql_scheduler.new_schedule(pick)
        tasks = scheduler.tasks(schedule["core"])
        backing_off = new_signal()
        started = new_signal()
        shutdown = new_signal()
        lifespan_events: list[str] = []

        async def unavailable(url: str) -> Connection:
            raise psycopg.OperationalError("listener unavailable")

        async def sleep(seconds: float) -> None:
            set_signal(backing_off)
            await tasks["wait_any"]("listener retry", [new_signal()])

        async def receive() -> Message:
            if not is_set(started):
                return {"type": "lifespan.startup"}
            await tasks["wait_any"]("shutdown requested", [shutdown])
            return {"type": "lifespan.shutdown"}

        async def send(message: Message) -> None:
            lifespan_events.append(str(message["type"]))
            if message["type"] == "lifespan.startup.complete":
                set_signal(started)

        async def stop_worker() -> None:
            await tasks["wait_any"]("started", [started])
            await tasks["wait_any"]("listener backed off", [backing_off])
            set_signal(shutdown)

        runtime = Live(clock=lambda: RUN_START, sleep=sleep, tasks=tasks)
        app = make_app(
            settings_at(database_url),
            None,
            lambda: RUN_START,
            lambda: rng,
            postgresql_kit.connection.connect,
            httpx2.AsyncClient(),
            into_mailbox([]),
            runtime=runtime,
            live_connect=unavailable,
        )

        async def run_lifespan() -> None:
            await app({"type": "lifespan", "state": {}}, receive, send)

        async with (
            asyncio.timeout(5),
            await postgresql_kit.connection.connect(ADMIN_URL) as observer,
        ):
            await postgresql_scheduler.run(
                schedule,
                [
                    {"name": "worker", "coroutine": run_lifespan()},
                    {"name": "stop", "coroutine": stop_worker()},
                ],
                observer,
            )
        assert lifespan_events == [
            "lifespan.startup.complete",
            "lifespan.shutdown.complete",
        ]
        assert is_set(runtime.hub.closed)
        scheduler.assert_sites_run(
            schedule["core"]["sites"],
            scheduler.listed_sites(
                REPO,
                "tests/web/test_live_updates.py::test_live_bridge_shutdown_replays",
            ),
        )
        return schedule["core"]["steps"]

    for seed in range(8):
        assert asyncio.run(exercise(seed)) == asyncio.run(exercise(seed))


def test_checkout_and_invoice_transitions_notify_a_separate_session(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup) -> None:
        noticed: list[str] = []
        async with await postgresql_kit.connection.connect(database_url) as listener:
            await listener.execute("LISTEN sync_kit")
            await pay_on_page(setup)
            await drain(setup)
            (attempt,) = await attempts_of(setup)
            assert attempt.action is not None
            await setup.wired.control.post(attempt.action.url, data={"outcome": "paid"})
            await drain(setup)
            async with await connect(database_url) as conn:
                order = await order_by_session(conn, setup.session_id)
            assert order is not None
            wanted = {
                str(checkout_topic(setup.session_id)),
                str(order_topic(order.id)),
            }
            async with asyncio.timeout(3):
                async for notice in listener.notifies():
                    noticed.append(notice.payload)
                    if wanted <= set(noticed):
                        break
        assert wanted <= set(noticed)

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


def test_checkout_events_morphs_then_reloads_and_closes_on_shutdown(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup) -> None:
        await pay_on_page(setup)
        async with await connect(database_url) as conn:
            session = await find_session(conn, setup.session_id)
            assert session is not None
            attempts = await attempts_of(setup)
            initial = buyer.status_text(session, attempts[-1] if attempts else None)
        tasks = conventions_core.tasks.plain()
        runtime = Live(clock=lambda: setup.clock[0], sleep=_no_sleep, tasks=tasks)
        app = make_app(
            settings_at(database_url),
            None,
            lambda: setup.clock[0],
            lambda: setup.rng,
            postgresql_kit.connection.connect,
            httpx2.AsyncClient(),
            into_mailbox([]),
            runtime=runtime,
        )
        public_id = session_public_id(setup.session_id)
        path = f"/c/{public_id}/events"
        query = urlencode({"status": initial})

        # First: idle stream closes promptly when the hub closes.
        started = new_signal()

        async def close_soon() -> None:
            await tasks["wait_any"]("first event", [started])
            close_hub(runtime.hub)

        async with asyncio.timeout(5):
            stream_task = tasks["spawn"](
                "checkout stream",
                _collect_stream(
                    app,
                    tasks,
                    path,
                    query,
                    stop_after_events=5,
                    after_first_event=started,
                ),
            )
            closer = tasks["spawn"]("close hub", close_soon())
            await tasks["wait_any"]("stream closed", [stream_task])
            await tasks["wait_any"]("closer done", [closer])
            tasks["result"](closer)
            result = tasks["result"](stream_task)
        assert result.status == 200
        assert result.headers[b"cache-control"] == b"no-store"
        assert result.headers[b"x-accel-buffering"] == b"no"
        assert result.ended is True
        assert result.events[0].name == "morph"
        assert "waiting-status" in result.events[0].data

        # Second: once the state moves, publishing reloads the connected stream.
        runtime2 = Live(clock=lambda: setup.clock[0], sleep=_no_sleep, tasks=tasks)
        app2 = make_app(
            settings_at(database_url),
            None,
            lambda: setup.clock[0],
            lambda: setup.rng,
            postgresql_kit.connection.connect,
            httpx2.AsyncClient(),
            into_mailbox([]),
            runtime=runtime2,
        )
        seen_first = new_signal()

        async def advance_and_notify() -> None:
            await tasks["wait_any"]("initial morph", [seen_first])
            await drain(setup)
            publish_topic(runtime2.hub, checkout_topic(setup.session_id))

        async with asyncio.timeout(5):
            stream_task2 = tasks["spawn"](
                "checkout stream reload",
                _collect_stream(
                    app2,
                    tasks,
                    path,
                    query,
                    stop_after_events=2,
                    after_first_event=seen_first,
                ),
            )
            notifier = tasks["spawn"]("advance state", advance_and_notify())
            await tasks["wait_any"]("stream reloaded", [stream_task2])
            await tasks["wait_any"]("notifier done", [notifier])
            tasks["result"](notifier)
            result2 = tasks["result"](stream_task2)
        assert result2.events[0].name == "morph"
        assert result2.events[1].name == "reload"

        # Third: connecting with a stale status immediately sends reload.
        async with asyncio.timeout(5):
            stale = await _collect_stream(app2, tasks, path, query, stop_after_events=1)
        assert stale.events == [_SseEvent("reload", "{}")]

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


def test_order_events_send_private_headers_and_reload_when_stale(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup) -> None:
        await pay_on_page(setup)
        await drain(setup)
        (attempt,) = await attempts_of(setup)
        assert attempt.action is not None
        await setup.wired.control.post(attempt.action.url, data={"outcome": "paid"})
        await drain(setup)
        async with await connect(database_url) as conn:
            order = await order_by_session(conn, setup.session_id)
        assert order is not None
        tasks = conventions_core.tasks.plain()
        runtime = Live(clock=lambda: setup.clock[0], sleep=_no_sleep, tasks=tasks)
        app = make_app(
            settings_at(database_url),
            None,
            lambda: setup.clock[0],
            lambda: setup.rng,
            postgresql_kit.connection.connect,
            httpx2.AsyncClient(),
            into_mailbox([]),
            runtime=runtime,
        )
        # The invoice is already issued by drain(setup), so status=preparing is stale.
        async with asyncio.timeout(5):
            result = await _collect_stream(
                app,
                tasks,
                f"/o/{order.buyer_token}/events",
                urlencode({"status": "preparing"}),
                stop_after_events=1,
            )
        assert result.status == 200
        assert result.headers[b"referrer-policy"] == b"no-referrer"
        assert result.headers[b"x-robots-tag"] == b"noindex"
        assert result.headers[b"cache-control"] == b"no-store"
        assert result.events == [_SseEvent("reload", "{}")]

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


def test_sync_js_is_served(database_url: str, rng: random.Random) -> None:
    async def body() -> None:
        await empty_tables(database_url)
        runtime = Live(
            clock=lambda: RUN_START,
            sleep=_no_sleep,
            tasks=conventions_core.tasks.plain(),
        )
        app = make_app(
            settings_at(database_url),
            None,
            lambda: RUN_START,
            lambda: rng,
            postgresql_kit.connection.connect,
            httpx2.AsyncClient(),
            into_mailbox([]),
            runtime=runtime,
        )
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app)
        ) as client:
            answer = await client.get("http://mor/sync-kit/sync.js")
        assert answer.status_code == 200
        assert answer.headers["content-type"].startswith("text/javascript")
        assert "EventSource" in answer.text

    asyncio.run(body())
