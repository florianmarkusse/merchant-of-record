"""Every statement's row order is proven, and its write order (the
conventions' fuzzing.md, Checks), in `src/mor`, in the tests a fuzzer runs and
in the migrated schema's functions and triggers. The check is the conventions'
`row_order` package; this hands it what is particular to here."""

from pathlib import Path

import postgresql_test_kit.reset
import psycopg
import pytest
from row_order.code import (
    Code,
    code_refusals,
    imports_hypothesis,
    python_files,
    with_imports,
)
from row_order.postgresql import database_refusals, load_schema, migration_refusals
from row_order.schema import Schema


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

# As the connection of whoever runs the file's SQL sets it.
SEARCH_PATHS = {"src/mor/fakes": ("fake_vendor",)}
SCHEMAS = ("public", "fake_vendor")


@pytest.fixture
def schema(migrated_test_database: str) -> Schema:
    with psycopg.connect(migrated_test_database, autocommit=True) as conn:
        return load_schema(conn)


def _fuzzer_files() -> list[Path]:
    """The tests a fuzzer runs: what imports Hypothesis, the concurrent runs,
    and every test module these import."""
    starts: list[Path] = []
    for file in python_files(REPO / "tests"):
        if imports_hypothesis(file) or file.parent.name == "concurrent":
            starts.append(file)
    return with_imports(REPO, starts, "tests")


def test_every_statement_gives_and_touches_its_rows_in_one_order(
    schema: Schema,
) -> None:
    code = Code(
        root=REPO,
        files=[*python_files(REPO / "src"), *_fuzzer_files()],
        driver="psycopg",
        ignored=IGNORED,
        unreadable={},
        search_path=("public",),
        search_paths=SEARCH_PATHS,
        module_roots=("src", "."),
    )
    outcome = code_refusals(code, schema)
    assert outcome.refusals == [], "\n".join(outcome.refusals)
    assert outcome.proven > 400, "the check reads nothing"


def test_the_shared_reset_gives_and_touches_its_rows_in_one_order(
    schema: Schema,
) -> None:
    source = Path(postgresql_test_kit.reset.__file__)
    outcome = code_refusals(
        Code(
            root=source.parent,
            files=[source],
            driver="psycopg",
            ignored=frozenset(),
            unreadable={},
            search_path=("public",),
            search_paths={},
        ),
        schema,
    )
    assert outcome.refusals == [], "\n".join(outcome.refusals)
    assert outcome.proven == 4


def test_the_schema_holds_no_sql_with_another_order(
    migrated_test_database: str, schema: Schema
) -> None:
    with psycopg.connect(migrated_test_database, autocommit=True) as conn:
        outcome = database_refusals(conn, schema, SCHEMAS)
    assert outcome.refusals == [], "\n".join(outcome.refusals)
    assert outcome.proven > 60, "the check reads nothing"


def test_the_migrations_hold_no_sql_with_another_order(
    scratch_database_url: str,
) -> None:
    with psycopg.connect(scratch_database_url, autocommit=True) as conn:
        outcome = migration_refusals(conn, REPO / "migrations", search_path=("public",))
        assert outcome.refusals == [], "\n".join(outcome.refusals)
        assert outcome.proven > 400, "the check reads nothing"

        conn.execute("CREATE SCHEMA fake_vendor")
        conn.execute("SET search_path = fake_vendor")
        fakes = migration_refusals(
            conn, REPO / "migrations_fake", search_path=("fake_vendor",)
        )
        assert fakes.refusals == [], "\n".join(fakes.refusals)
        assert fakes.proven > 100, "the check reads nothing"
