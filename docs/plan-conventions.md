# Following the shared conventions

What this project must still change to follow `~/Desktop/conventions/`,
in the order it is done. Counts were taken on `0028715` with the
conventions at `78260d0` (30-Nov-2026). When the last step is done this
file goes; the rules that stay are in `AGENTS.md` and the conventions.

## Where this stands

Steps 1 to 4 are built and pushed; nothing is deployed, there is no server.
**Next: step 5a.** The shared scheduler, `fuzz_check.postgresql_scheduler`,
is built and reports deadlocks; step 5 adopts it.

- Before starting: the last soak (`~/.local/state/mor-soak/logs`); a
  finding in it comes first. The one of 02-Dec-2026, on `7a543da` (after
  4e), passed all 12 targets and all 8 replay targets, in 5 hours 57
  minutes. Closest to their guards: `settlement-flow` 46 of 60 minutes
  (42 the night before), `shipping-price-flow` 34 of 45, `order-flow` 33
  of 45, `duty-flow` 33 of 45, `properties` 32 of 45. It is the last soak
  with other plans in its replay runs.
- The server on 8741 runs on `mor_sandbox`, its log in
  `~/.local/state/mor-server/serve.log`; no worker runs.
- `shipment-flow`'s least reached milestone is `shipment_needs_person`,
  2.7% of 4,696 runs on seed 961803418 (03-Dec-2026); every milestone of
  the pushed-first event is at 3.4% or more, since one run in three
  starts with it.

Why now, before 6b step 3: 6b still adds six steps of tables, messages and
fuzzing, and each would be written under the old rules. Waiting for 6c
gains little: the echo flow is 2,600 lines of source, but 6 of the 37
`uuid.uuid7()` calls.

## How a step is done

- A step is a session of its own, ending with `/handoff`; step 4 is six
  (4a to 4f). It is one commit or a few, self-reviewed, pushed.
- The full checks run before each commit of code
  (`agent_hook.py checks`, about 2.5 minutes here); the Stop hook runs only
  the static ones.
- Tracked files change through Edit or Write. The mechanical conversions
  (ids, placeholders) may be a codemod over many files, the same change in
  each; a change to one file is an Edit, also when a script is at hand (the
  hook misses a path built inside the script). An Edit that adds an
  import comes after the Edit that uses it: the hook's ruff fix removes an
  import nothing uses yet.
- A bug is planted in a copy of the tree outside the repo, with Edit; the
  copy makes a test cluster of its own, to stop afterwards. A long run's
  copy goes on disk (`~/.cache`), not in `/tmp`, where one ran out of space.
- Reach is compared over three seeds or more (`--hypothesis-seed`), old tree
  beside new: one more draw shifts a seed's whole stream, so one seed at 200
  examples moved "payment captured" from 4.9% to 0.8%, and three at 700 gave
  5.4% and 7.3%.
- A run that logs nothing compares equal: a replay comparison first checks
  that there was something to compare.
- A change to the test setup, the cluster or a fuzzer is timed before it is
  kept, the one part alone (a loop over `empty_tables`, first hundreds
  against last): a whole fuzzer run beside other work hides the difference.
  The order fuzzer fails a reach floor at 600 examples under the soak
  profile, the same on both clusters; at the nightly 6,000 it passed
  (30-Nov-2026), so the small budget is the likely cause.
- A change to `deploy/soak.sh` is tried on the commit, beside the real one:
  `XDG_STATE_HOME=<scratch> SOAK_QUICK=1 SOAK_DRY_ALERT=1 deploy/soak.sh`
  (15 minutes), then its worktree removed. One with a planted bug runs in a
  clone, on the commit `git stash create` makes there. The 02:00 timer runs the working
  tree's script on `main`, so the script is not left ahead of `main`.
- A check goes on in the step that converts what it covers, never ahead
  of it. Files the step leaves failing go into that rule's `ignores` (a
  copied candidate: `sgconfig.yml`; a shared rule:
  `[tool.conventions.ignores]`). The list only shrinks.
- The echo flow (`src/mor/echo/`, `src/mor/fakes/echo.py`, its tests) goes
  into every such list and is not converted: 6c removes it, and its
  entries with it. It has to pass the suite throughout.
- Every check is tried by planting what it must catch.

## Rules to review

Found hard to follow or not to fit (conventions, Agent Workflow). Each
holds as written until decided.

- **The worked example** (`postgresql.md`) is this project's
  `plan-architecture.md` §1 and §4, which follow the rules on locks but
  not yet those on order (step 4).

## 1. Serial replay, and the checks that pass already (built)

Replay as `plan-replay.md`, Serial fuzzers. Besides it: managed Python
only (`pyproject.toml`); sequences restarted by `empty_tables`
(`tests/helpers.py`, held by `tests/test_helpers.py`); no profile timed
(`tests/test_hypothesis_profiles.py`); the schema test
(`tests/db/test_schema.py`); and the shared `no-module-state` and
`no-select-star`. Each was tried by
planting what it must catch.

## 2. The test cluster (built)

As `postgresql.md`, Test Cluster and Locale: `tests/cluster.py`. The soak's
checkout has its own, and `mor_test` is the one name; the browser suite's
`mor_smoke` is on it too. Each was tried by planting what it must catch.

- **One run at a time.** Two runs in one checkout would empty each other's
  tables, so a run holds a session advisory lock on the cluster's
  `postgres` database, and a second one waits, saying so. The browser suite
  has a lock of its own, for `mor_smoke`.
- With `autovacuum=off` each emptying leaves dead rows in `pg_class` (114 MB
  after 2,400, each emptying 55 ms at first and 77 ms then), so
  `empty_tables` vacuums it, which keeps it at 55 ms (30-Nov-2026). The
  order fuzzer takes the same steps on either cluster, 600 examples in
  159 s (164 s on the system one).
- The migration runner refuses a database that is not `builtin` `C.UTF-8`
  (`wrong_locale`). `mor_dev` and `mor_sandbox` are converted.
- Text order: the lists of PSP and bank accounts (staff pages, sandbox)
  order by name `COLLATE "und-x-icu"`.
- `deadlock_timeout` is PostgreSQL's default and paused backends are resumed
  before the run lock, both until step 5.

## 3. The transaction helper (built)

The shared `postgresql_kit.connection`: `connect` always opens autocommit
(`src/mor/db/connect.py` adds our enums and numerics), and
`transaction(conn)` is the only code that begins, commits or rolls back,
so it is the one place that marks a step's boundaries for the scheduler.

- **Read-only outside `transaction`.** The session's
  `default_transaction_read_only` is on and `transaction` begins `READ
  WRITE`, so PostgreSQL refuses a write outside it, and a row lock, which
  would be gone as soon as it was taken. A forgotten `transaction` then
  fails at its first write, where autocommit would have committed each
  statement alone. Session advisory locks and `LISTEN` work outside it.
- **A transaction inside another is refused**: psycopg would make it a
  savepoint, whose end commits nothing.
- **A refusal after a write** sets `tx.force_rollback = True`. Not `raise
  psycopg.Rollback()`: pyright takes a raise in the block to leave the
  function, so after the block it has dropped the refused case and leaves
  the code for it unchecked (checked 01-Dec-2026). A test fails for each
  of the five that are left out. A refusal before the first write just
  returns.
- Reads outside a transaction see each statement's own snapshot, as inside
  one (`READ COMMITTED`).
- Three rules hold it: the shared `only-transaction-begins-or-commits`;
  the shared `postgresql-connections-are-autocommit` (psycopg's own
  `transaction()`, or a connection left at its default); and the shared
  `transaction-only-in-callers`, whose callers `pyproject.toml` lists
  (`transaction-callers`). Only `src/mor/fakes/echo.py` is ignored; the
  echo tests open their connections with `connect`, so they are converted.
- Each was tried by planting what it must catch.

## 4. Order, clock, randomness, ids

**4a. Numbers for "newest" (built).** A uuid7's order is the order of each
process's clock, and two made from one `now` sort by chance, so nothing
decides by it. What decides (migration `0038`):

| Where | By |
|---|---|
| newest payment attempt (`checkout/flow.py`, `session_attempts`) | `payment_attempt.number`, unique per session, under the session's lock |
| market load in force (`markets/store.py`) | `market_load.number`, unique, under the load's advisory lock |
| SKU code in force (`merchants/classifications.py`) | `sku_classification.number`, unique per merchant and SKU, under `lock_merchant` |
| ship-from in force (`merchants/ship_from.py`) | `merchant_ship_from.number`, unique per merchant, the same lock |
| PSP route tie-break (`psp/accounts.py`) | `psp_route.number`, unique, under a transaction advisory lock |
| an attempt's settlement lines (`settlement/store.py`) | `settled_at, vendor_line_id`, the vendor's own facts (`plan-payments.md` §7) |
| newest finished carrier price (`carriers/prices.py`) | `shipping_price_lookup.number`, unique per question |

- `lock_merchant` is `FOR NO KEY UPDATE`, not `FOR UPDATE`: both make a
  second writer and a pay step's `FOR SHARE` wait, but `FOR UPDATE` also
  blocks every insert that references the merchant (a session, an order).
- A carrier price takes its number without a lock, in the insert: at most
  one lookup per question is open, and `ON CONFLICT DO NOTHING` names no
  index, so a number another asker took meanwhile refuses the insert and
  that asker's lookup is the answer.
- Lists shown to staff order by `created_at` (or the row's own moment),
  then `id`. The sandbox queries have no ties left.
- `bank/matching.py` reads its rows by id, which only says which is read
  first: `pairs` pairs a credit and a payout only when each is the other's
  one candidate, in any order.
- `tests/db/test_newest.py` gives the later row an id that sorts first, and
  runs two writers at once; each was tried by planting the old order, no
  lock, `FOR UPDATE` or the old conflict target.

**4b. Clock (built).** `[tool.conventions] entry-points` in
`pyproject.toml` lists the server, the worker, the seed, the migrate runners
and the command lines, which switches both shared rules on; what 4c converts
waits in `one-random-source`'s ignores. SQL is held by the shared
`no-clock-in-sql`.

The fuzzers' clocks start in 2043, and `check_moments`
(`tests/run_clock.py`) checks that every stored moment lies within the run,
as `plan-architecture.md` §10.

- 18-Nov-2043 is a Wednesday, as 18-Nov-2026 is. 200 soak examples of the
  payment, order, settlement and shipment fuzzers reach exactly the same
  milestones on either clock (01-Dec-2026).
- `tests/payments/support.py` starts there too, so the tests it sets up for
  do.
- A moment after the run's clock is allowed only in the listed columns. The
  carrier fake's events are among them: it dates them two hours apart from
  the label on, whenever a test releases them. They and the one fact that
  carries them are held to the start only, which a wall clock still fails,
  until 6b step 3 (`plan-shipments.md` §7). Facts are checked per message
  type, so every other one is held to the run's clock too.
- The view has no `ORDER BY`: one took each check from 0.2 to 5 ms.
- The fakes' handlers read the clock they are given more than once per
  request (`fakes/psp.py`); a run's clock stands still meanwhile.
- Each was tried by planting: a wall clock read in Python and in SQL in four
  fuzzers' flows and the concurrent runs.

**4c. Randomness and ids (built).** The entry point makes `rng` beside `now`, per step (a request, a
worker's turn), and passes it down: `random.SystemRandom()` in prod. Ids
are `new_uuid7(now, rng)` (`mor.ids`), API keys, the buyer's token and the
seed's secrets come from `rng` too. The shared
`no-uuid7-from-the-wall-clock` holds it; the echo files are in its
`ignores` until 6c.

- `append_fact` makes the message's id, so nearly every function with a
  `now` that writes has an `rng` after it. `run_steps` hands it to every
  `prepare` and `complete`, also the ones that make no id, so they have one
  shape.
- `make_app` takes `make_rng` beside `clock`; `wire` passes both on.
- A test has one source (the `rng` fixture, or its setup's): two sources
  with one seed and one moment make the same id.
- A machine draws its source in its `initialize` rule
  (`tests/flow/run_rng.py`), so what it sets up from ids moved there from
  `__init__`, and a run that ended before it drains nothing.
- The concurrent runs' ids have a source apart from the driver's: how many
  are made depends on the timing, and the driver's actions do not.
- The fake PSP's payments sort by their own id, which the fakes' sequence
  numbers. The shipment fuzzers draw in the outbox's order.
- Still in `one-random-source`'s ignores: echo's fake, and the concurrent
  runs' seed until step 5. The echo flow keeps `uuid7()`; its facts' ids
  are drawn.
- Each was tried by planting: a wall-clock id, an id that loses bits or
  its moment, the old order in the fake, a late rebuild in the quote flow.

**4d. Replay check (built).** As `plan-replay.md`, The replay check. The echo
flow is left out: its `uuid7()` ids differ by design.

- `find_candidates` breaks the tie of one fact's consumers by the consumer,
  in the enum's order.
- The payment fuzzer's double submit overlaps two connections that share one
  `rng`, so it may differ by timing until step 5. It has not: 164 of them,
  three seeds, every core loaded, replayed (01-Dec-2026).
- All eight fuzzers replay, 50 examples each on seed 0, and the tie-break and
  each kind of leak was tried by planting it.

**4e. The row-order check (built, now the conventions' `row_order`).** Row order is proven, not tested: a run shows
only the queries it executes, in the orders it tries. A test on the migrated
schema reads every SQL statement and refuses one it cannot prove (`fuzzing.md`,
Checks). A query passes as one of two:

- **at most one row**: the columns its `WHERE` and joins fix cover a unique
  key of every table in its `FROM`, or it aggregates without `GROUP BY`;
- **sorted without ties**: the `ORDER BY` columns, with those fixed, cover a
  unique key of every table; for `GROUP BY` and `DISTINCT`, the `ORDER BY`
  names every group or output column.

How:

- **Parser:** `pglast`, PostgreSQL's own (a dev dependency, GPL-3, never
  shipped). Unique keys come from `pg_index`. A NULL in a key column ties, so
  a nullable key counts only where it is `NULLS NOT DISTINCT` or the query's
  conditions leave no NULL in the column (an equality, `IS NOT NULL`); a
  partial one only where those conditions include its predicate. A
  nondeterministic collation does not count. `proof.py` works on functional
  dependencies; what it does not know gives none, so it is refused.
- **What it reads:** the SQL as executed. Literals joined by `+` are checked
  joined, and a `LiteralString` parameter where the function is called; an
  `execute` whose SQL it cannot read fails.
- **Scope:** `src/mor`, the fakes, and the SQL of the tests a fuzzer runs
  (what imports Hypothesis, the concurrent runs, and every test module these
  import), 354 and 141 statements (01-Dec-2026). Also the 11 migrated
  functions, all PL/pgSQL; there is no view, and a test says so.
- **Inside a query** the same holds for an aggregate whose result depends on
  order (`array_agg`, `string_agg`), `ARRAY(…)`, a subquery's `LIMIT` and
  `DISTINCT ON`. A window function is refused, there being none. `…
  RETURNING` of several rows has no order of its own: it is read through a
  CTE that sorts. An `UPDATE … FROM` whose row may join several is refused.
- **Rows that tie and return the same** need no order, which lets an
  existence check (`SELECT 1`) pass, unless a lock takes some of them.
- **Ignores:** `IGNORED` in `test_row_order.py`, the echo flow only. Four test
  helpers run SQL built at runtime; `UNREADABLE`
  lists them, and exempts only that SQL.

Judged on:

- the labelled queries of `test_proof.py`, proven and refused;
- the 148 sorted `SELECT`s of the code: each is refused without its
  `ORDER BY`, and without its last column;
- 24,000 random queries (joins of every kind, nested queries, nullable and
  partial keys, `DISTINCT ON`, `LIMIT`), each run on the same rows stored in
  other orders, under other plans (01-Dec-2026, a scratch script). The
  11,670 proven gave one result each; of those refused 4,756 gave several.
  It found a prover that ignores key conditions (23 in 1,600) and, barely,
  one that keeps a left join's facts for its NULL rows (1 in 1,600).

Of what it refused, two could show: the ledger check named any of several
unbalanced currencies (migration 0039), and staff's vendor answers tied at
their `LIMIT`. The rest was order unused, or a key the schema does not state
(`find_candidates`, whose added `message_id` costs nothing measurable at
30,000 due rows: 12 to 13 ms either way).

**4f. Write order, the replay check without other plans, and the prover in
the conventions (built).** A proof of results leaves the order in which one statement
touches several rows, which decides lock order, trigger order and sequence
numbers. The same check holds it, on the same statements:

- **A row lock that may take several rows** sorts them without ties, also
  inside a `WITH` query or a subquery, and also where the rows that tie
  return the same: the order decides which lock waits.
- **An `UPDATE` or `DELETE` of several rows** locks them first, in the same
  statement: it joins them by a unique key of its table (not partial, no
  column NULL) to a `WITH` query that reads that table alone and locks it
  `FOR UPDATE` (no `SKIP LOCKED`), whose own check sorts it.
  PostgreSQL does not fold a `WITH` query that locks into the statement:
  under a hash join and a nested loop alike it locked in its own order
  before the write reached each row (PostgreSQL 18.7, 02-Dec-2026). A lock
  taken by an earlier statement of the transaction is not seen, since the
  check reads one statement at a time: such a write is refused, and
  rewritten in that form. The proof's docstring says so.
- **An `UPDATE`, `DELETE` or `INSERT … SELECT` of several rows** draws
  nothing from a sequence: no `nextval` or `setval`, no `SET … = DEFAULT` of
  a column a sequence fills, and no such column left out of an insert.
  `VALUES` of several rows inserts them in its own order.
- **A trigger for each row** (`functions.py`) only checks and raises: it
  writes nothing, locks nothing and calls nothing volatile (`nextval`,
  `pg_notify`), itself or through a function of ours. One per statement sees
  every row at once.

What it refused: the nine `DELETE`s and the one `UPDATE` of several rows,
all in tests (the fuzzers turning their fakes' faults off, and one test of an
append-only trigger), none in `src`. All 27 locks and all 60 triggers for each
row passed (they raise, or check the ledger); the one that notifies fires per
statement. Judged on the labelled
cases of `test_proof.py`, each refused case printed with its reason.

With only echo's files ignored, `use_other_plans` and `REPLAY_OTHER_PLANS`
are gone; the replay runs differ by `PYTHONHASHSEED` only (`plan-replay.md`,
The replay check).

**The prover lives in the conventions** (`row_order/`, a package of its
own, the first Python code a project imports from them), so every project,
on PostgreSQL or SQLite, proves the same rules with the same code. The
conventions' `fuzzing.md`, The Row-Order Check, says how a project wires it
in; here:

- **The dependency:** `row-order[postgresql]` in the dev group, by absolute
  uv path, editable (`pyproject.toml`, `[tool.uv.sources]`): uv expands no
  `~`, and the soak's worktree lies outside `~/Desktop`. It brings `pglast`.
- **What stays here:** `tests/row_order/test_row_order.py`, which hands the
  package the files (`src`, and the tests a fuzzer runs), `IGNORED`,
  `UNREADABLE`, the fakes' search path and the migrated test database, all
  as data. The labelled cases (`test_proof.py`, `test_source.py`) run in the
  conventions' own tests.
- **Measured on the move** (02-Dec-2026): the same 212 files and 487
  statements proven, 11 functions and 60 triggers for each row read, none
  refused; planted, an unsorted `SELECT`, an `UPDATE` of several rows not
  locked first, an f-string and a trigger that inserts were each refused.

What the package adds for SQLite, held by its own tests on a real database:
its schema from the pragmas (a rowid table's `INTEGER PRIMARY KEY` names the
rowid; another primary key of one may hold NULLs; a key under a collation
other than `BINARY`, or on an expression, does not count, and a `COLLATE`
in a table is refused); write order (no lock rules, an `INSERT … SELECT` of
several rows into a rowid table sorted without ties); triggers, each
statement a `SELECT`; `?`, `:name` placeholders, and `PRAGMA` and
transaction statements passed unread. news-check and profile-manager
convert in sessions of their own, which is when their
`reverse_unordered_selects` goes. Of their `src` (02-Dec-2026), pglast
parses news-check's 44 statements (17 more are built at runtime) and 78 of
profile-manager's 79 (not a `CREATE TABLE … STRICT`); the proof itself is
not tried there.

## 5. The scheduler

`plan-replay.md`, Parallel runs, and the shipment run moved onto it. The
shared `one-task-at-a-time` holds what is left: its `ignores` in
`pyproject.toml` list 16 findings in 10 files, all tests, among them
`tests/concurrent/run.py` and the payment fuzzer's double submit. Each
goes onto the scheduler or is pinned as a two-connection test, and leaves
the list; the scheduler's own tests stay on it.

The scheduler itself is built once, in the conventions, as
`fuzz_check.postgresql_scheduler` (its docstring has the rules it keeps;
`fuzzing.md`, Replayable Parallel Runs; `postgresql.md`, Parallel Runs). This
project needs from it:

- Eight workers, a driver and a monitor that reads one `REPEATABLE READ`
  snapshot.
- A web request or a fake runs inside the task that called it, on its own
  connection: one task holds several, and a task whose own two connections
  block each other is a deadlock, reported as one.
- A worker that crashes: its connection is closed, and its backend waited
  for, inside its turn.
- An idle wait is a gated turn that does nothing.

`fuzz-check[postgresql]` is a dependency by editable path already. Step 5
is three sessions, each ending with `/handoff`:

- **5a: adopt the shared scheduler.** One run of two of our tasks on it, on
  `tests/cluster.py`'s database. Tier: standard — it uses a built package.
- **5b: the shipment run onto it.** The fake PSP's webhook change, the
  `tests/cluster.py` change below, and `tests/concurrent/run.py`
  moved onto the scheduler with its planted bugs found and replayed.
  Tier: heavy — the deadlock detector and the lock-held fake touch
  concurrency again, and the run's checks are fuzzer work.
- **5c: the other ignores.** Each remaining `one-task-at-a-time` finding
  goes onto the scheduler or becomes a two-connection test, 16 findings
  in 10 files. Tier: standard — 5b's pattern, a test or two at a time;
  escalate if one of them needs the scheduler changed.

The fake PSP pushes its webhook inside its own transaction
(`fakes/psp.py`, `_record_event` and `handle_redeliver`), an outside call
under a row lock, which `transaction` is not for; the fake carrier commits
first. Under the scheduler the webhook's statements would gate while the
fake's lock is held, so it is changed here, before the fakes are gated.

One change in `tests/cluster.py` belongs to this step (`postgresql.md`, Test
Cluster):

- **Put `-c deadlock_timeout=1d` back** in `_start`, in the change that makes
  the scheduler report deadlocks. A running cluster keeps its old options, so
  stop it in every checkout (`pg_ctl stop -D .pgtest`). Tests that overlap
  connections outside the scheduler then have no deadlock detector.

The `pg-test-advisory-lock` check refuses the setting until a test imports
`fuzz_check.postgresql_scheduler`. `fruggals`' 7a3 moves what the three
`tests/cluster.py` modules share (starting the cluster with its options, the
run lock) into `postgresql_kit`; recovery of paused backends stays each
project's. Whichever of the two comes second builds on the first; they are
not worked on at the same time.

Paused backends are already resumed under the run lock (`only_run`). Planted
once the scheduler pauses one: a second run, the browser suite and
`python -m tests.cluster`, each started while a run has a backend paused,
leave it paused.

**Before prod, every flow that moves money or calls a vendor has its
parallel run** (Deterministic by design): uvicorn handles requests beside
each other and beside the worker, so a webhook, a buyer's post and a
worker's step overlap with one worker too. Nothing is deployed; the deploy
slice checks it.

## 6. After that, beside the slices

6b step 3 starts here. Alongside, each item a session of its own or
more, in no fixed order; each names its tier:

- **Errors as values.** Tier: standard — a design the item already
  gives, over 9 places each needing its decode moved before its first
  write. `UndecodableInbox` is raised in 9 places (payments
  3, shipments 3, echo 2, bank 1) for what a vendor can cause; the worker
  stores its `repr` and retries. It becomes a returned outcome with a
  closed set of kinds. The raise is also what rolls back today, so each
  place decodes before its first write. Every consumer that returns a
  failure is read for a write before it; the handlers were, 30-Nov-2026.
- **Named placeholders.** 337 (305 in `src`). Mechanical; files leave the
  list as they are touched, and the rest in one go at the end. Tier:
  light — a codemod over 337 sites, past the 40-site line, the same
  change in each.
- **Module containers** typed `Final` with a read-only type, about 25 in
  `src`. Tier: light — the same change in each of about 25 places.
- **Dates.** Two `<time>` attributes in `buyer_html.py` use `isoformat()`
  for `format_instant`. Tier: light — two edits; do it in the session
  that next touches the file.
- **Accessibility and CSS.** The test for what a machine can check; 48
  margin lines in `static/css`; the literal colours in `invoice.css`.
  Tier: standard — the test is new, the margin and colour changes after
  it are light.
- **Transitional comments** say what must be true on prod. All are
  echo's, so this is 6c.
- **HTML through the shared `html-builder`** (the conventions' web.md),
  not htpy: 16 files import htpy, about 1,060 calls (counted
  10-Dec-2026), the staff and buyer pages, the invoice, the QR code and
  the fakes' pages in `src/mor/web/` and `src/mor/fakes/`, plus the
  PEP 723 script `scripts/markets.py`. First see what htpy gives these
  pages that `html-builder` lacks; a gap goes into `html-builder`, not
  around it. It takes a vendored wheel like recruitment's
  (`vendor/`, `[tool.uv.sources]`), then the pages convert a file at a
  time, each session ending with its tests green. With the last import,
  htpy leaves `pyproject.toml` and the conventions' allowed list.
  Two kinds of session. **The first** compares htpy and `html-builder`,
  closes any gap in `html-builder`, vendors the wheel and converts one
  small file to set the pattern. Tier: heavy — a shared package and the
  first step of a conversion. **Each later one** converts the files that
  fit its session (about 1,060 calls in 16 files, so several sessions;
  a codemod where the call shapes repeat). Tier: light — the first
  session's pattern over many sites; a gap found goes back to the first
  kind, as an escalation.

## Steps

Found by the cross-project audit (16-Dec-2026, counts from the ledger,
`python3 hooks/ledger.py` in the conventions). Each is a session of its
own; the first two need a design before any code.

### 7. Fakes out of `src/`
Tier: heavy — open design: where the fakes live and how the entry points reach them.

`fake_client.py` in `bank`, `carriers`, `duties`, `echo` and `psp`, and
`src/mor/fakes/`, sit in `src/` against `testing.md` (test fakes live in
`tests/`) and `vendors.md` (dev stand-ins). The echo flow goes with 6c.

### 8. One JSON writer and one PostgreSQL connect
Tier: heavy — open design: the shared writer and `connect-modules` for this project.

`one-json-writer` (20 sites) and `one-postgresql-connect` (19, with no
`connect-modules` set), plus `one-json-reader` (1).

### 9. Rules switched on over small sets
Tier: standard — each rule is a local fix over a few sites, then its switch.

`fromisoformat-only-in-dates` (7), `no-thread-start` (4),
`thread-audit-loaded` (1, `tests/conftest.py`), `sleep-only-at-entry-points`
(11), `environment-only-at-entry-points` (22), `reads-inside-transaction`
(13), `html-response-takes-html-markup` (26),
`no-wildcard-over-closed-set` (21).

### 10. Structured tuples
Tier: light — a codemod over 90 sites to records, split by module.

`no-structured-tuple` (90 sites): past the 40-site line, so a codemod
script or several sessions.
