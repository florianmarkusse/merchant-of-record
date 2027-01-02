"""Database enums come back as our StrEnums. Enum label parity against
`pg_enum` is checked in `test_schema.py` via `schema_check.postgresql`."""

import asyncio
from dataclasses import dataclass

import psycopg
import pytest
from postgresql_kit.rows import one_row, one_value

from mor.db.connect import connect
from mor.merchants.records import KeyState, KybState
from mor.messaging.routing import ConsumerName


@dataclass(frozen=True)
class _ReadBack:
    state: KybState
    states: list[KybState]


def test_an_enum_column_reads_back_as_its_member(database_url: str) -> None:
    async def body() -> _ReadBack:
        async with await connect(database_url) as conn:
            return await one_row(
                conn,
                "SELECT %(state)s::merchant_kyb_state AS state,"
                " %(states)s::merchant_kyb_state[] AS states",
                {"state": KybState.APPROVED, "states": [KybState.PENDING]},
                _ReadBack,
            )

    read = asyncio.run(body())
    assert read == _ReadBack(KybState.APPROVED, [KybState.PENDING])
    assert type(read.state) is KybState


def test_a_member_of_another_enum_is_refused(database_url: str) -> None:
    async def body() -> None:
        async with await connect(database_url) as conn:
            await one_value(
                conn,
                "SELECT %(state)s = 'approved'::merchant_kyb_state",
                {"state": KeyState.ACTIVE},
                bool,
            )

    with pytest.raises(psycopg.errors.UndefinedFunction):
        asyncio.run(body())


def test_a_retired_label_is_refused(database_url: str) -> None:
    async def body() -> None:
        async with await connect(database_url) as conn:
            await one_value(conn, "SELECT 'echo_poll'::consumer_name", {}, ConsumerName)

    with pytest.raises(psycopg.DataError, match="echo_poll"):
        asyncio.run(body())


@dataclass(frozen=True)
class _Gaps:
    states: list[KybState | None]


def test_an_array_of_members_keeps_its_gaps(database_url: str) -> None:
    async def body() -> _Gaps:
        async with await connect(database_url) as conn:
            return await one_row(
                conn,
                "SELECT %(states)s AS states",
                {"states": [KybState.PENDING, None]},
                _Gaps,
            )

    assert asyncio.run(body()) == _Gaps([KybState.PENDING, None])
