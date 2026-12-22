# Complete row-order verification (zero `UNREADABLE`)

Eliminate every `UNREADABLE` entry in `tests/row_order/test_row_order.py` so
every non-echo SQL statement in `src/mor`, `migrations/`, `migrations_fake/`
and the fuzzer harness is parsed by `pglast` and proven by `row_order`. The
echo flow stays in `IGNORED` until slice 6c removes it.

Status as of 03-Dec-2026. When step 6 is done, this plan file goes and the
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

**Next, prove the test_support views in steps 5–6.**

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
2. **Dynamic DDL `EXECUTE` (`tests/helpers.py`, `tests/concurrent/run.py`):**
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
   `array_agg`, no untied `LIMIT`, `DISTINCT ON`, or `ARRAY(...)`), while its
   outer `ORDER BY` is proven at each caller's `SELECT`. `proof.py` proves a
   view's `SELECT` as an unordered relation, `postgresql.database_refusals`
   reads `pg_get_viewdef(c.oid)` and proves every view in the checked
   schemas, and `Code.builds_views` (symmetric with `runs_migrations`) maps
   `EXECUTE 'CREATE VIEW <schema>.<name> AS ' || ...` to the view that
   `database_refusals` verifies against the live test database.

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

Tier: heavy — the shared prover again: a view's rules (an unordered
relation) are a new case, not step 3's pattern.

- In `row_order/proof.py`, add `view_refusals(sql, schema, *, search_path)`
  that proves a view's `SELECT` as an unordered relation (every internal
  order-sensitive construct — `string_agg`/`array_agg`, `LIMIT`,
  `DISTINCT ON`, `ARRAY(...)`, subqueries — is proven; top-level `ORDER BY`
  is not required because callers' queries on the view are proven separately).
- In `row_order/postgresql.py`, update `database_refusals` to read
  `pg_get_viewdef(c.oid)` for every view in `schemas` and prove it with
  `view_refusals` (counting proven views in `Outcome.proven`).
- In `row_order/code.py` and `row_order/functions.py`, add
  `Code.builds_views: Mapping[str, tuple[str, ...]]` (mirroring
  `runs_migrations`): accepts `EXECUTE 'CREATE VIEW <schema>.<name> AS ' || ...`
  only when `<schema>.<name>` is declared for that file, and fails if a
  declared view is never built in the file.
- Add unit tests in `~/Desktop/conventions/tests/` (valid view, view with
  unordered `string_agg` refused, view with untied `LIMIT` refused,
  `builds_views` mismatch refused).
- Run `~/Desktop/conventions/hooks/audit.py`.
- End with `/handoff`.

### 6. Prove `test_support` views (`merchant-of-record`)

Tier: standard — builds on step 5's checks; the planted bug and the test
over a migrated database need care, but no design.

- In `tests/row_order/test_row_order.py`:
  - Scan the installers used by `tests/conftest.py`:
    `fuzz_check/replay_postgresql.py` builds `test_support.table_digest`,
    and `tests/run_clock.py` calls `fuzz_check/run_clock_postgresql.py`
    to build `test_support.moment`. Match their actual forms before
    selecting any `builds_views` declarations.
  - In `test_the_schema_holds_no_sql_with_another_order`, use
    the views already installed by the `migrated_test_database` fixture and run `database_refusals` across
    `("public", "fake_vendor", "test_support")`, asserting both views exist
    and are proven.
- Plant a bug in a copy of `fuzz_check/replay_postgresql.py` (drop `ORDER BY whole_row::text` from
  `string_agg`) in a temporary check and confirm `test_row_order.py` catches
  it.
- Update `AGENTS.md` and `docs/README.md`, delete `docs/plan-row-order-complete.md`.
- Run full checks (`agent_hook.py checks`).
- End with `/handoff`.
