# Complete row-order verification (zero `UNREADABLE`)

Eliminate every `UNREADABLE` entry in `tests/row_order/test_row_order.py` so
every SQL statement in `src/mor`, `migrations/`, `migrations_fake/`
and the fuzzer harness is parsed by `pglast` and proven by `row_order`.

Status as of 25-Dec-2026. When step 6 is done, this plan file goes and the
rules that stay live in `~/Desktop/conventions/fuzzing.md` and `AGENTS.md`.

## Where this stands

Steps 1 and 2 are done: `row_order.postgresql.migration_refusals` and
`Code.runs_migrations` are in `~/Desktop/conventions/row_order/`, `migrations/`
is squashed to `0039_baseline.sql`, `migrations_fake/` is squashed to
`0014_baseline.sql` (both verified identical to the old chains on an empty
database, and `mor_dev` and `mor_sandbox` are updated to match), and
`src/mor/db/migrate.py` runs no SQL of its own (the shared runner does). Nothing is deployed (there is
no server).

Merchant setup now uses the shared reset and verified database identifiers.
The source scan has no unreadable files.

The shared prover reads views (step 5): `view_refusals` in
`row_order/proof.py`, called by `database_refusals` and `migration_refusals`,
and `Code.builds_views` for SQL built in Python. The two view installers in
`fuzz_check` run with `prepare=True`, which it asks for.

**Next, prove the `test_support` views here in step 6**, the last one. It
depends on nothing else. On the migrated test database `database_refusals`
gave 76 proven with `test_support` and 74 without, and no refusals.

## Rules applied

- **Shared `fuzzing.md` ("The Row-Order Check", "Checks"):** every query and
  multi-row write is proven by `row_order`; prover changes live in
  `~/Desktop/conventions/row_order/` with labelled test cases in
  `~/Desktop/conventions/tests/`, and `~/Desktop/conventions/hooks/audit.py`
  runs across all projects after each prover change.
- **Shared `house-rules.md` ("Storage"):** applied migrations are never edited,
  but may be squashed into one baseline file once every database in use is
  at that number, shown equal to the old chain on an empty database.
- **Shared `house-rules.md` ("Agent Workflow"):** one plan step per session,
  each ending with `/handoff`.

## Design principles (no parser bandaids)

Each supported dynamic SQL call is verified by parsing real SQL with
`pglast` and running `row_order.proof`, never by prefix-matching strings or
exempting a file:

1. **Migrations (`src/mor/db/migrate.py`):** Mirror `row_order.sqlite`:
   `Code.runs_migrations` matches the runner's `execute` call, and
   `postgresql.migration_refusals` replays each numbered migration file one
   statement at a time on an empty PostgreSQL database, proving every
   statement against `load_schema(conn)` just before it executes.
2. **Dynamic DDL `EXECUTE` (`tests/helpers.py`):**
   In `row_order.functions`, resolve `PLpgSQL_stmt_dynexecute` only when its
   expression is built solely from safe identifier/literal formatting
   (`format('<literal>', ...)` with `%I`/`%L` placeholders, or a variable
   assigned solely from `string_agg(format('%I.%I', ...), ', ' ORDER BY ...)`).
   Substitute synthetic identifiers (`_row_order_id_`), parse the resulting
   SQL with `pglast.parse_sql`, require a single statement, and prove it with
   `proof.refusals`. Any `%s` injection, multi-statement string, or dynamic
   DML (`DELETE`, `UPDATE`, `INSERT`, `SELECT`) that `proof.refusals` cannot
   prove is still refused.
3. **Dynamic views (`test_support.table_digest`, `test_support.moment`):** A view is an
   unordered relation (like a CTE or subquery in `FROM`): its internal
   evaluation must not depend on row order (no unordered `string_agg` or
   `array_agg`, no untied `LIMIT`, `DISTINCT ON`, or `ARRAY(...)`) and calls
   no volatile function (`nextval` numbers rows as they are read), while its
   outer `ORDER BY` is proven at each caller's `SELECT`.
   `postgresql.database_refusals` reads `pg_get_viewdef(c.oid)` and proves
   every view in the checked schemas. The code that builds one is Python, not
   PL/pgSQL: `Code.builds_views` (symmetric with `runs_migrations`) maps a file
   to the views it builds, and accepts
   `execute(f"CREATE VIEW <schema>.<name> AS {…}", prepare=True)`, the text
   given there or by the one `return` of a function of the module.
   PostgreSQL refuses several statements in one it prepares, so the unread
   rest can only be the view's query, which `database_refusals` proves.

## Steps

Each step is one session. Before committing code, run full checks
(`python3 ~/Desktop/conventions/hooks/agent_hook.py checks`), and after any
change in `~/Desktop/conventions/row_order/`, also run
`python3 ~/Desktop/conventions/hooks/audit.py`. End every step with `/handoff`.

### 1. PostgreSQL migrations in `row_order` (`~/Desktop/conventions`)

- Generalize `Code.runs_migrations` in `row_order/code.py` so it works for
  psycopg's `execute` (not only SQLite's `executescript`) and accepts one or
  more folders per runner file (`str | Sequence[str]`), since
  `src/mor/db/migrate.py` runs both `migrations/` and `migrations_fake/`.
- Add `migration_refusals(conn, folder, *, search_path=("public",)) -> Outcome`
  in `row_order/postgresql.py`:
  - Iterates numbered `*.sql` files in order, splits each with
    `pglast.parse_sql`, and checks each statement against `load_schema(conn)`
    just before executing it on `conn`.
  - Treats pure PostgreSQL DDL (`CreateStmt`, `AlterTableStmt`, `IndexStmt`,
    `CreateEnumStmt`, `AlterEnumStmt`, `CreateSchemaStmt`, `CreateSeqStmt`,
    `AlterSeqStmt`, `CreateTrigStmt`, `DropStmt`, `CommentStmt`, etc.) as
    order-independent; checks `CREATE FUNCTION`, `DO`, DML, and row triggers
    with the existing provers.
- Add unit tests in `~/Desktop/conventions/tests/` (including a failing
  migration with an unlocked multi-row `UPDATE` and a failing function).
- Run `~/Desktop/conventions/hooks/audit.py`.
Done.

### 2. Squash migrations and remove `migrate.py` from `UNREADABLE` (`merchant-of-record`)

- Confirm `mor_dev` and `mor_sandbox` are migrated to head; migrate them if
  behind.
- Squash `migrations/` into one baseline file numbered as the last replaced
  migration, and `migrations_fake/` into one baseline file numbered as its
  last replaced migration. Verify each baseline produces the exact same
  schema (and any seed rows) as the old chain on an empty database.
- Update `tests/row_order/test_row_order.py`:
  - Pass `module_roots=("src", ".")` and `runs_migrations` for
    `src/mor/db/migrate.py` (`("migrations", "migrations_fake")`).
  - Add a test calling `postgresql.migration_refusals` on both folders
    against `mor_test_migrations`.
  - Remove `src/mor/db/migrate.py` from `UNREADABLE`.
- Run full checks (`agent_hook.py checks`).
Done.

### 3. Prove bounded test setup DDL

The shared prover covers the concurrent trigger installer and the scoped
reset in `postgresql_test_kit.reset`.

Done.

### 4. Adopt the shared reset and prove test database setup

Done. Worker, scratch and browser setup use verified identifiers. The
shared reset covers public and fake_vendor under autocommit.

### 5. Principled view proving in `row_order` (`~/Desktop/conventions`)

Done. Labelled cases are in `tests/test_proof.py` (`test_proven_view`,
`test_refused_view`) and `tests/test_postgresql.py` there.

### 6. Prove `test_support` views (`merchant-of-record`)

Tier: standard — builds on step 5's checks; the planted bug and the test
over a migrated database need care, but no design.

- In `tests/row_order/test_row_order.py`:
  - Add a test that scans the installers `tests/conftest.py` uses, as
    `test_the_shared_reset_gives_and_touches_its_rows_in_one_order` scans the
    shared reset: `root` is the folder of `fuzz_check`, the files are
    `replay_postgresql.py` and `run_clock_postgresql.py`, and `builds_views` is
    `{"replay_postgresql.py": ("test_support.table_digest",),
    "run_clock_postgresql.py": ("test_support.moment",)}`. It proves 14
    statements (`test_the_views_the_fuzz_check_builds_are_proven` in the
    conventions' `tests/test_postgresql.py` is the same scan).
  - In `test_the_schema_holds_no_sql_with_another_order`, use the views the
    `migrated_test_database` fixture already installs: run `database_refusals`
    across `("public", "fake_vendor", "test_support")`, and assert that both
    views exist, as an absent view is no refusal.
- Plant a bug in a copy of `fuzz_check/replay_postgresql.py` (drop
  `ORDER BY whole_row::text` from `string_agg`) in a temporary check, build the
  view from it, and confirm `database_refusals` refuses it with `string_agg(…)
  sorts its input with ties, or not`. The scan of the file passes such a copy:
  the query is proven in the database only.
- Update `AGENTS.md` and `docs/README.md`, delete `docs/plan-row-order-complete.md`.
- Run full checks (`agent_hook.py checks`).
- End with `/handoff`.
