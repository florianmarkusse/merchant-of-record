"""Our connection uses `postgresql_kit.connection`, so a write outside a
transaction is refused (the kit's own tests cover locks, commits, forced
rollback and nesting)."""

import asyncio
import random
from datetime import UTC, datetime

import psycopg
import pytest

from mor.audit import Actor, ActorKind
from mor.db.connect import connect
from mor.ids import ActorId
from mor.probe.flow import start_probe
from tests.helpers import count_rows


ACTOR = Actor(ActorKind.SYSTEM, ActorId("test"))
NOW = datetime(2026, 12, 1, 9, 30, tzinfo=UTC)
PROBES = "SELECT count(*) FROM probe"


def test_a_write_outside_a_transaction_is_refused(
    database_url: str, rng: random.Random
) -> None:
    async def body() -> None:
        async with await connect(database_url) as conn:
            with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
                await start_probe(conn, ACTOR, NOW, rng)
        assert await count_rows(database_url, PROBES) == 0

    asyncio.run(body())
