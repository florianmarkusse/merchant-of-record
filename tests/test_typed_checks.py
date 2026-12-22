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

# The folder pytest's `cache.mkdir("typed-checks")` names, made here since
# the checks run pytest without its cache plugin.
CACHE = REPO / ".pytest_cache" / "d" / "typed-checks"


async def _closed_columns(database_url: str) -> ClosedColumns:
    async with await connect(database_url) as conn:
        return await schema_check.postgresql.closed_columns_async(conn)


def test_the_typed_checks_find_nothing(migrated_test_database: str) -> None:
    schema = asyncio.run(_closed_columns(migrated_test_database))
    CACHE.mkdir(parents=True, exist_ok=True)
    assert findings(project=REPO, roots=("src",), cache=CACHE, schema=schema) == []
