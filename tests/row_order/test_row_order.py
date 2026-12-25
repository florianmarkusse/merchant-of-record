"""Every statement's row order is proven, and its write order (the
conventions' fuzzing.md, Checks), in `src/mor`, in the tests a fuzzer runs and
in the migrated schema's functions, triggers and views. The check is the
conventions' `row_order` package; this hands it what is particular to here."""

from pathlib import Path

import fuzz_check.replay_postgresql
import postgresql_test_kit.reset
import pytest
from postgresql_kit.rows_sync import has_row
from row_order.code import (
    Code,
    code_refusals,
    imports_hypothesis,
    python_files,
    with_imports,
)
from row_order.postgresql import database_refusals, load_schema, migration_refusals
from row_order.schema import Schema

from tests.cluster import connect_sync


REPO = Path(__file__).resolve().parent.parent.parent

# As the connection of whoever runs the file's SQL sets it.
SEARCH_PATHS = {"src/mor/dev_vendors": ("fake_vendor",)}
SCHEMAS = ("public", "fake_vendor", "test_support")


@pytest.fixture
def schema(migrated_test_database: str) -> Schema:
    with connect_sync(migrated_test_database) as conn:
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
        search_path=("public",),
        ignored=frozenset(),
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
            search_path=("public",),
            search_paths={},
        ),
        schema,
    )
    assert outcome.refusals == [], "\n".join(outcome.refusals)
    assert outcome.proven == 4


def test_the_view_installers_give_and_touch_their_rows_in_one_order(
    schema: Schema,
) -> None:
    """The views' own queries are proven in the database, below."""
    folder = Path(fuzz_check.replay_postgresql.__file__).parent
    outcome = code_refusals(
        Code(
            root=folder,
            files=[
                folder / "replay_postgresql.py",
                folder / "run_clock_postgresql.py",
            ],
            driver="psycopg",
            ignored=frozenset(),
            search_path=("public",),
            search_paths={},
            builds_views={
                "replay_postgresql.py": ("test_support.table_digest",),
                "run_clock_postgresql.py": ("test_support.moment",),
            },
        ),
        schema,
    )
    assert outcome.refusals == [], "\n".join(outcome.refusals)
    assert outcome.proven == 14


def test_the_schema_holds_no_sql_with_another_order(
    migrated_test_database: str, schema: Schema
) -> None:
    with connect_sync(migrated_test_database) as conn:
        # An absent view is no refusal.
        for view in ("table_digest", "moment"):
            assert has_row(
                conn,
                "SELECT FROM pg_views"
                " WHERE schemaname = 'test_support' AND viewname = %(view)s",
                {"view": view},
            ), f"no view test_support.{view}"
        outcome = database_refusals(conn, schema, SCHEMAS)
    assert outcome.refusals == [], "\n".join(outcome.refusals)
    assert outcome.proven > 60, "the check reads nothing"


def test_the_migrations_hold_no_sql_with_another_order(
    scratch_database_url: str,
) -> None:
    with connect_sync(scratch_database_url) as conn:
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
