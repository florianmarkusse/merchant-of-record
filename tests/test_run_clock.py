"""The check that a fuzzed run's stored times come from its own clock."""

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from mor.audit import Actor, ActorKind
from mor.db.connect import connect, transaction
from mor.probe.flow import start_probe
from tests.run_clock import (
    AHEAD,
    GIVEN,
    RUN_START,
    WHOLE_DAYS,
    check_moments,
)


ACTOR = Actor(ActorKind.SYSTEM, "test")
WALL_CLOCK_LIKE = datetime(2026, 12, 1, tzinfo=UTC)
END = RUN_START + timedelta(hours=1)


async def _check_after_a_probe_at(url: str, now: datetime) -> None:
    async with await connect(url) as conn:
        async with transaction(conn):
            await start_probe(conn, ACTOR, now)
        await check_moments(conn, RUN_START, END)


def test_times_within_the_run_pass(database_url: str) -> None:
    asyncio.run(_check_after_a_probe_at(database_url, RUN_START))
    asyncio.run(_check_after_a_probe_at(database_url, END))


@pytest.mark.parametrize("now", [WALL_CLOCK_LIKE, END + timedelta(seconds=1)])
def test_a_time_outside_the_run_is_named(database_url: str, now: datetime) -> None:
    with pytest.raises(AssertionError, match=r"public\.probe\.created_at holds"):
        asyncio.run(_check_after_a_probe_at(database_url, now))


def test_a_wall_clock_time_inside_a_fact_is_named(database_url: str) -> None:
    async def scenario() -> None:
        async with await connect(database_url) as conn:
            async with transaction(conn):
                await start_probe(conn, ACTOR, RUN_START)
            async with transaction(conn):
                await conn.execute("ALTER TABLE outbox DISABLE TRIGGER USER")
                await conn.execute(
                    "UPDATE outbox SET payload = payload ||"
                    """ '{"occurred_at": "2026-12-01T10:00:00Z"}'"""
                )
                await conn.execute("ALTER TABLE outbox ENABLE TRIGGER USER")
            await check_moments(conn, RUN_START, END)

    with pytest.raises(AssertionError, match=r"public\.outbox\.payload holds"):
        asyncio.run(scenario())


def test_every_excused_column_exists(database_url: str) -> None:
    async def scenario() -> set[str]:
        async with await connect(database_url) as conn:
            cur = await conn.execute("SELECT source FROM test_support.moment")
            return {row[0] for row in await cur.fetchall()}

    assert (AHEAD | GIVEN | WHOLE_DAYS) - asyncio.run(scenario()) == set()


TESTS = Path(__file__).resolve().parent
# Goes with the echo flow (docs/plan-conventions.md, 6c): its fake reads the
# wall clock.
NOT_CONVERTED = {"flow/test_echo_flow_fuzz.py"}


def test_every_fuzzer_checks_its_stored_times() -> None:
    fuzzers: set[str] = set()
    checking: set[str] = set()
    for path in sorted(TESTS.rglob("test_*.py")):
        if path == Path(__file__).resolve():
            continue
        text = path.read_text()
        name = path.relative_to(TESTS).as_posix()
        if "(RuleBasedStateMachine)" in text or "run_concurrently(" in text:
            fuzzers.add(name)
        if "check_moments(" in text:
            checking.add(name)
    assert len(fuzzers) > 5
    assert fuzzers - checking == NOT_CONVERTED
