"""The check that a fuzzed run's stored times come from its own clock."""

import asyncio
import random
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fuzz_check.run_clock import (
    assert_excused_columns_exist,
    assert_fuzzers_check_moments,
)
from fuzz_check.run_clock_postgresql import known_moment_sources_async
from postgresql_kit.connection import transaction

from mor.audit import Actor, ActorKind
from mor.carriers.port import ShipmentEventKind
from mor.db.connect import connect
from mor.ids import (
    ActorId,
    CarrierEventId,
    CarrierInboxId,
    PaymentAttemptId,
    PspEventId,
    PspInboxId,
    PspPaymentId,
    ShipmentId,
)
from mor.messaging.facts import CarrierEventReceivedV1, Fact, PspEventReceivedV1
from mor.messaging.store import append_fact
from mor.probe.flow import start_probe
from mor.psp.port import PspEventKind
from tests.run_clock import (
    AHEAD,
    CARRIER_DATES,
    GIVEN,
    RUN_START,
    WHOLE_DAYS,
    check_moments,
)


ACTOR = Actor(ActorKind.SYSTEM, ActorId("test"))
WALL_CLOCK_LIKE = datetime(2026, 12, 1, tzinfo=UTC)
END = RUN_START + timedelta(hours=1)


async def _check_after_a_probe_at(url: str, now: datetime, rng: random.Random) -> None:
    async with await connect(url) as conn:
        async with transaction(conn):
            await start_probe(conn, ACTOR, now, rng)
        await check_moments(conn, RUN_START, END)


def test_times_within_the_run_pass(database_url: str, rng: random.Random) -> None:
    asyncio.run(_check_after_a_probe_at(database_url, RUN_START, rng))
    asyncio.run(_check_after_a_probe_at(database_url, END, rng))


@pytest.mark.parametrize("now", [WALL_CLOCK_LIKE, END + timedelta(seconds=1)])
def test_a_time_outside_the_run_is_named(
    database_url: str, now: datetime, rng: random.Random
) -> None:
    with pytest.raises(AssertionError, match=r"public\.probe\.created_at holds"):
        asyncio.run(_check_after_a_probe_at(database_url, now, rng))


def _psp_event(occurred_at: datetime) -> PspEventReceivedV1:
    return PspEventReceivedV1(
        payment_attempt_id=PaymentAttemptId(uuid.UUID(int=1)),
        vendor_event_id=PspEventId("evt_1"),
        provider_payment_id=PspPaymentId("pay_1"),
        kind=PspEventKind.CAPTURED,
        amount_minor=100,
        currency="SGD",
        occurred_at=occurred_at,
        inbox_id=PspInboxId(uuid.UUID(int=2)),
    )


def _carrier_event(occurred_at: datetime) -> CarrierEventReceivedV1:
    return CarrierEventReceivedV1(
        shipment_id=ShipmentId(uuid.UUID(int=3)),
        carrier_event_id=CarrierEventId("TE_1"),
        kind=ShipmentEventKind.PICKED_UP,
        carrier_code="picked_up",
        occurred_at=occurred_at,
        inbox_id=CarrierInboxId(uuid.UUID(int=4)),
    )


async def _check_after_fact(
    url: str, fact: Fact, rng: random.Random, *, dated_ahead: bool = False
) -> None:
    async with await connect(url) as conn:
        async with transaction(conn):
            await append_fact(conn, fact, ACTOR, RUN_START, rng)
        await check_moments(conn, RUN_START, END, dated_ahead=dated_ahead)


def test_times_within_the_run_pass_inside_facts_too(
    database_url: str, rng: random.Random
) -> None:
    asyncio.run(_check_after_fact(database_url, _psp_event(END), rng))
    asyncio.run(_check_after_fact(database_url, _carrier_event(END), rng))


@pytest.mark.parametrize("fact", [_psp_event, _carrier_event])
def test_a_wall_clock_time_inside_a_fact_is_named(
    database_url: str, fact: Callable[[datetime], Fact], rng: random.Random
) -> None:
    planted = fact(WALL_CLOCK_LIKE)
    named = rf"public\.outbox\.payload \({planted.message_type}\) holds"
    with pytest.raises(AssertionError, match=named):
        asyncio.run(_check_after_fact(database_url, planted, rng))


def test_a_carriers_event_lies_ahead_only_in_a_run_that_dated_it_so(
    database_url: str, rng: random.Random
) -> None:
    ahead = END + timedelta(hours=2)
    with pytest.raises(AssertionError, match=r"\(carrier_event_received\) holds"):
        asyncio.run(_check_after_fact(database_url, _carrier_event(ahead), rng))
    asyncio.run(
        _check_after_fact(database_url, _carrier_event(ahead), rng, dated_ahead=True)
    )
    with pytest.raises(AssertionError, match=r"\(psp_event_received\) holds"):
        asyncio.run(
            _check_after_fact(database_url, _psp_event(ahead), rng, dated_ahead=True)
        )


def test_every_excused_column_exists(database_url: str) -> None:
    async def scenario() -> set[str]:
        async with await connect(database_url) as conn:
            return await known_moment_sources_async(conn)

    assert_excused_columns_exist(
        asyncio.run(scenario()),
        ahead=AHEAD | CARRIER_DATES,
        whole_days=WHOLE_DAYS,
        given=GIVEN,
    )


REPO = Path(__file__).resolve().parent.parent
# Goes with the echo flow (docs/plan-conventions.md, 6c): its fake reads the
# wall clock.
NOT_CONVERTED = frozenset({"flow/test_echo_flow_fuzz.py"})


def test_every_fuzzer_checks_its_stored_times() -> None:
    assert_fuzzers_check_moments(
        REPO,
        extra_fuzzer_marks=("run_concurrently",),
        not_converted=NOT_CONVERTED,
        min_fuzzers=6,
    )
