"""Every query's row order is proven (the conventions' fuzzing.md, Checks), in
`src/mor` and in the tests a fuzzer runs: one of at most one row, or sorted
without ties. `proof.py` says how."""

import ast
import asyncio
from dataclasses import dataclass
from pathlib import Path

import pytest
from psycopg.rows import class_row

from mor.db.connect import connect
from tests.row_order.functions import (
    BUILT_AT_RUNTIME,
    function_refusals,
    row_trigger_refusals,
    script_refusals,
)
from tests.row_order.schema import Schema, load_schema
from tests.row_order.source import (
    Unread,
    as_postgres_reads,
    python_files,
    read_statements,
    sql_functions,
)


REPO = Path(__file__).resolve().parent.parent.parent

# Not held to it: the echo flow, until it goes (6c).
IGNORED = frozenset(
    {
        "src/mor/echo",
        "src/mor/fakes/echo.py",
        "tests/echo",
        "tests/flow/test_echo_flow_fuzz.py",
    }
)

# SQL the check cannot read, and why that is sound. Only that: the rest of the
# file is held to it.
UNREADABLE = {
    "src/mor/db/migrate.py": "runs the migration files",
    "tests/concurrent/run.py": "makes a trigger on every table",
    "tests/helpers.py": "empties every table, in one statement",
    "tests/replay.py": "makes a view of every table",
    "tests/run_clock.py": "makes a view of every table",
}


@pytest.fixture
def schema(migrated_test_database: str) -> Schema:
    async def body() -> Schema:
        async with await connect(migrated_test_database) as conn:
            return await load_schema(conn)

    return asyncio.run(body())


def _imported(file: Path) -> set[Path]:
    """The test modules a test file imports."""
    found: set[Path] = set()
    for node in ast.walk(ast.parse(file.read_text())):
        names: list[str] = []
        if isinstance(node, ast.Import):
            for alias in node.names:
                names.append(alias.name)
        if isinstance(node, ast.ImportFrom) and node.module is not None:
            names.append(node.module)
            for alias in node.names:
                names.append(f"{node.module}.{alias.name}")
        for name in names:
            path = REPO / (name.replace(".", "/") + ".py")
            if name.startswith("tests.") and path.exists():
                found.add(path)
    return found


def _imports_hypothesis(file: Path) -> bool:
    for node in ast.walk(ast.parse(file.read_text())):
        if isinstance(node, ast.ImportFrom) and node.module is not None:
            if node.module.split(".")[0] == "hypothesis":
                return True
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] == "hypothesis":
                    return True
    return False


def _fuzzer_files() -> list[Path]:
    """The tests a fuzzer runs: what imports Hypothesis, the concurrent runs,
    and every test module these import."""
    wanted: list[Path] = []
    for file in python_files(REPO / "tests"):
        if _imports_hypothesis(file) or file.parent.name == "concurrent":
            wanted.append(file)
    found: set[Path] = set()
    while wanted:
        file = wanted.pop()
        if file not in found:
            found.add(file)
            wanted += sorted(_imported(file))
    return sorted(found)


def _is_ignored(name: str) -> bool:
    for ignored in IGNORED:
        if name == ignored or name.startswith(f"{ignored}/"):
            return True
    return False


def _search_path(name: str) -> tuple[str, ...]:
    """As the connection of whoever runs the file's SQL sets it."""
    return ("fake_vendor",) if name.startswith("src/mor/fakes/") else ("public",)


def test_every_query_gives_its_rows_in_one_order(schema: Schema) -> None:
    files = [*python_files(REPO / "src"), *_fuzzer_files()]
    functions = sql_functions(files)
    found: list[str] = []
    unreadable: set[str] = set()
    proven = 0
    for file in files:
        name = file.relative_to(REPO).as_posix()
        if _is_ignored(name):
            continue
        for statement in read_statements(file.read_text(), functions):
            if isinstance(statement, Unread):
                unreadable.add(name)
                if name not in UNREADABLE:
                    found.append(
                        f"{name}:{statement.line}: cannot read {statement.code}"
                    )
                continue
            sql = as_postgres_reads(statement.sql)
            why = script_refusals(sql, schema, search_path=_search_path(name))
            proven += not why
            for refusal in why:
                if refusal == BUILT_AT_RUNTIME:
                    unreadable.add(name)
                    if name in UNREADABLE:
                        continue
                found.append(f"{name}:{statement.line}: {refusal}")
    assert found == [], "\n".join(found)
    assert unreadable == set(UNREADABLE), "a file the list names is read in full"
    assert proven > 400, "the check reads nothing"


@dataclass(frozen=True)
class _Routine:
    name: str
    schema_name: str
    definition: str


@dataclass(frozen=True)
class _View:
    name: str


async def _routines(database_url: str) -> list[_Routine]:
    async with await connect(database_url) as conn:
        cur = await conn.cursor(row_factory=class_row(_Routine)).execute(
            """
            SELECT p.proname::text AS name, n.nspname::text AS schema_name,
                   pg_get_functiondef(p.oid) AS definition
            FROM pg_proc p
            JOIN pg_namespace n ON n.oid = p.pronamespace
            WHERE n.nspname IN ('public', 'fake_vendor')
            ORDER BY p.oid
            """
        )
        return await cur.fetchall()


async def _views(database_url: str) -> list[_View]:
    async with await connect(database_url) as conn:
        cur = await conn.cursor(row_factory=class_row(_View)).execute(
            """
            SELECT c.relname::text AS name
            FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname IN ('public', 'fake_vendor') AND c.relkind IN ('v', 'm')
            ORDER BY c.oid
            """
        )
        return await cur.fetchall()


def test_every_function_reads_its_rows_in_one_order(
    migrated_test_database: str, schema: Schema
) -> None:
    routines = asyncio.run(_routines(migrated_test_database))
    assert routines
    found: list[str] = []
    for routine in routines:
        for refusal in function_refusals(
            routine.definition, schema, search_path=(routine.schema_name,)
        ):
            found.append(f"{routine.name}: {refusal}")
    assert found == []


@dataclass(frozen=True)
class _RowTrigger:
    table_name: str
    name: str
    function_name: str


async def _row_triggers(database_url: str) -> list[_RowTrigger]:
    """Triggers that fire for each row; one per statement sees every row at
    once."""
    async with await connect(database_url) as conn:
        cur = await conn.cursor(row_factory=class_row(_RowTrigger)).execute(
            """
            SELECT n.nspname || '.' || c.relname AS table_name,
                   t.tgname::text AS name, p.proname::text AS function_name
            FROM pg_trigger t
            JOIN pg_class c ON c.oid = t.tgrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            JOIN pg_proc p ON p.oid = t.tgfoid
            WHERE NOT t.tgisinternal AND t.tgtype & 1 = 1
            ORDER BY t.oid
            """
        )
        return await cur.fetchall()


def test_no_trigger_for_each_row_has_an_effect_that_follows_the_row_order(
    migrated_test_database: str, schema: Schema
) -> None:
    routines: dict[str, str] = {}
    for routine in asyncio.run(_routines(migrated_test_database)):
        assert routine.name not in routines, f"two functions are {routine.name}"
        routines[routine.name] = routine.definition
    triggers = asyncio.run(_row_triggers(migrated_test_database))
    assert triggers
    found: list[str] = []
    for trigger in triggers:
        create = routines[trigger.function_name]
        for refusal in row_trigger_refusals(create, routines, schema):
            found.append(f"{trigger.table_name} {trigger.name}: {refusal}")
    assert found == []


def test_the_schema_has_no_view_the_check_would_have_to_read(
    migrated_test_database: str,
) -> None:
    assert asyncio.run(_views(migrated_test_database)) == []
