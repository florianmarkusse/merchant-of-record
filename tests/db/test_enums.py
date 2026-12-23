"""Database enums come back as our StrEnums. Enum label parity against
`pg_enum` is checked in `test_schema.py` via `schema_check.postgresql`."""

import asyncio

from mor.db.connect import connect
from mor.merchants.records import KybState


def test_an_enum_column_reads_back_as_its_member(database_url: str) -> None:
    async def body() -> tuple[object, ...] | None:
        async with await connect(database_url) as conn:
            cur = await conn.execute(
                "SELECT %(state)s::merchant_kyb_state,"
                " %(states)s::merchant_kyb_state[]",
                {"state": KybState.APPROVED, "states": [KybState.PENDING]},
            )
            return await cur.fetchone()

    row = asyncio.run(body())
    assert row == (KybState.APPROVED, [KybState.PENDING])
    assert row is not None
    assert type(row[0]) is KybState
