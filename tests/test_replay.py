"""The state digest the replay check compares (`fuzz_check.replay_postgresql`)."""

import asyncio
import random
import uuid
from datetime import UTC, datetime

from fuzz_check.replay_postgresql import TableDigest, table_digests_async
from postgresql_kit.connection import transaction

from mor.audit import Actor, ActorKind
from mor.db.connect import connect
from mor.ids import ActorId, ProbeId
from mor.messaging.facts import ProbeStartedV1
from mor.messaging.store import append_fact
from mor.probe.flow import start_probe
from tests.helpers import empty_tables


NOW = datetime(2026, 12, 1, tzinfo=UTC)
CLI = Actor(ActorKind.SYSTEM, ActorId("test"))


async def _digests(url: str) -> list[TableDigest]:
    async with await connect(url) as conn:
        return await table_digests_async(conn)


async def _probes_at(url: str, moments: list[datetime]) -> list[TableDigest]:
    await empty_tables(url)
    rng = random.Random(0)
    async with await connect(url) as conn, transaction(conn):
        for now in moments:
            await start_probe(conn, CLI, now, rng)
    return await _digests(url)


def test_the_digests_name_every_table_with_rows(database_url: str) -> None:
    found = asyncio.run(_probes_at(database_url, [NOW]))
    assert [(table.table_name, table.row_count) for table in found] == [
        ("public.outbox", 1),
        ("public.outbox_delivery", 1),
        ("public.probe", 1),
    ]


def test_the_same_rows_have_the_same_digests(database_url: str) -> None:
    first = asyncio.run(_probes_at(database_url, [NOW, NOW]))
    assert asyncio.run(_probes_at(database_url, [NOW, NOW])) == first


def test_one_other_value_changes_its_tables_digest(database_url: str) -> None:
    first = asyncio.run(_probes_at(database_url, [NOW]))
    second = asyncio.run(_probes_at(database_url, [NOW.replace(microsecond=1)]))
    changed: list[str] = []
    for before, after in zip(first, second, strict=True):
        if before != after:
            changed.append(after.table_name)
    assert "public.probe" in changed


def test_a_row_that_only_moved_within_its_table_changes_no_digest(
    database_url: str, rng: random.Random
) -> None:
    async def body() -> None:
        async with await connect(database_url) as conn:
            async with transaction(conn):
                for number in range(2):
                    fact = ProbeStartedV1(probe_id=ProbeId(uuid.UUID(int=number)))
                    await append_fact(conn, fact, CLI, NOW, rng)
            before = await table_digests_async(conn)
            async with transaction(conn):
                # An update writes the row anew, behind the other.
                await conn.execute(
                    "UPDATE outbox_delivery SET attempts = attempts"
                    " WHERE seq = (SELECT min(seq) FROM outbox_delivery)"
                )
            assert await table_digests_async(conn) == before

    asyncio.run(body())
