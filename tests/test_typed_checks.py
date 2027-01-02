"""No id or code flows into a slot declared as its base, and no row leaves
persistence with a closed column as `str` (the conventions' `typed-checks`
package says what each is): a slot that holds an id is declared with the id's
type, and a widening that is meant (a vendor payload, HTML text) is spelled
with the base's constructor, `str(country)`."""

import asyncio
import pathlib

import schema_check.postgresql
from schema_check.rules import ClosedColumns
from typed_checks.scan import findings

from mor.db.connect import connect


REPO = pathlib.Path(__file__).resolve().parent.parent


async def _closed_columns(database_url: str) -> ClosedColumns:
    async with await connect(database_url) as conn:
        return await schema_check.postgresql.closed_columns_async(conn)


def test_the_typed_checks_find_nothing(migrated_test_database: str) -> None:
    schema = asyncio.run(_closed_columns(migrated_test_database))
    assert findings(project=REPO, roots=("src",), schema=schema) == []
