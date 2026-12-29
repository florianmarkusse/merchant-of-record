"""The view the replay check reads (`tests/conftest.py`) covers our own tables."""

import asyncio
import random
from datetime import UTC, datetime

from postgresql_kit.connection import transaction
from postgresql_test_kit.digest import table_digests_async

from mor.audit import Actor, ActorKind
from mor.db.connect import connect
from mor.ids import ActorId
from mor.probe.flow import start_probe


NOW = datetime(2026, 12, 1, tzinfo=UTC)
CLI = Actor(ActorKind.SYSTEM, ActorId("test"))


def test_the_digests_name_every_table_with_rows(
    database_url: str, rng: random.Random
) -> None:
    async def body() -> None:
        async with await connect(database_url) as conn:
            async with transaction(conn):
                await start_probe(conn, CLI, NOW, rng)
            found = await table_digests_async(conn)
        assert [(table.table_name, table.row_count) for table in found] == [
            ("public.outbox", 1),
            ("public.outbox_delivery", 1),
            ("public.probe", 1),
        ]

    asyncio.run(body())
