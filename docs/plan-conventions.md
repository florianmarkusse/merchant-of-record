# Following the shared conventions

What this project must still change to follow `~/Desktop/conventions/`,
in the order it is done. Counts were taken on `0028715` with the
conventions at `78260d0` (30-Nov-2026). When the last step is done this
file goes; the rules that stay are in `AGENTS.md` and the conventions.

## Where this stands

Steps 1 to 3 are built and pushed; nothing is deployed, there is no
server. **Next: step 4a**, after a look at the last soak.

- Waits on the user, blocking nothing: dropping `mor_dev_libc` and `mor_sandbox_libc`; and
  whether `recruitment` gets the two test cluster rules of `postgresql.md`
  (its `tests/pg_cluster.py` has a long `deadlock_timeout` without a
  scheduler, and resumes paused backends before any lock).
- Before starting: the last soak
  (`~/.local/state/mor-soak/logs`). The first full one on the test cluster,
  over the concurrent runs (`shipment-runs`), with the 45 minute guard of
  `properties` and over step 3, starts 01-Dec-2026 01:00 UTC. The one
  before it (30-Nov-2026) found nothing, but its `properties` was cut off
  by the 30 minute guard. A finding in it comes first,
  and a target near its guard means the cluster is slower on a full budget
  than measured (step 2). A quick one, 50 examples a target, passed on
  `cf37cda`.
- The server on 8741 runs on `mor_sandbox`, its log in
  `~/.local/state/mor-server/serve.log`; no worker runs.
- `shipment-flow` reaches "matched by both sides" in 0.45% of runs at worst,
  under its floor of 0.5% (28-Nov-2026), so it can fail by chance.

Why now, before 6b step 3: 6b still adds six steps of tables, messages and
fuzzing, and each would be written under the old rules. Waiting for 6c
gains little: the echo flow is 2,600 lines of source, but 6 of the 37
`uuid.uuid7()` calls.

## How a step is done

- A step is a session of its own, ending with `/handoff`; step 4 is four
  (4a to 4d). It is one commit or a few, self-reviewed, pushed.
- The full checks run before each commit of code
  (`claude_hook.py checks`, about 2.5 minutes here); the Stop hook runs only
  the static ones.
- Tracked files change through Edit or Write. The mechanical conversions
  (ids, placeholders) may be a codemod over many files. An Edit that adds an
  import comes after the Edit that uses it: the hook's ruff fix removes an
  import nothing uses yet.
- A bug is planted in a copy of the tree outside the repo, with Edit; the
  copy makes a test cluster of its own, to stop afterwards.
- A change to the test setup, the cluster or a fuzzer is timed before it is
  kept, the one part alone (a loop over `empty_tables`, first hundreds
  against last): a whole fuzzer run beside other work hides the difference.
  The order fuzzer fails a reach floor at 600 examples under the soak
  profile, the same on both clusters; at the nightly 6,000 it passed
  (30-Nov-2026), so the small budget is the likely cause.
- A change to `deploy/soak.sh` is tried on the commit, beside the real one:
  `XDG_STATE_HOME=<scratch> SOAK_QUICK=1 SOAK_DRY_ALERT=1 deploy/soak.sh`
  (6 minutes), then its worktree removed. The 02:00 timer runs the working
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

- **`strategies.randoms()`** (`fuzzing.md`, One Random Source). The
  default spends a draw on every value, and an action makes many ids. To
  propose only if step 4's measurement shows a cost: `use_true_random=True`
  is one drawn seed, and replays. Waits on it: 4c's choice.
- **The worked example** (`postgresql.md`) is this project's
  `plan-architecture.md` §1 and §4, which follow the rules on locks but
  not yet those on order (step 4).
- **How the helper begins** (the candidate's message says `postgresql.md`
  gives it, which it does not). To propose there: step 3's autocommit
  connections, read-only outside `transaction`, and `tx.force_rollback`
  for a refusal after a write. Nothing waits on it.
- **The candidate `only-transaction-begins-or-commits`** matches any string
  starting with "Commit", such as a table heading; ours became "Git
  commit". To propose: match only strings that are the whole statement.
  Nothing waits on it.

## 1. Serial replay, and the checks that pass already (built)

Replay as `plan-replay.md`, Serial fuzzers. Besides it: managed Python
only (`pyproject.toml`); sequences restarted by `empty_tables`
(`tests/helpers.py`, held by `tests/test_helpers.py`); no profile timed
(`tests/test_hypothesis_profiles.py`); the schema test
(`tests/db/test_schema.py`); and the candidates `no-module-state` and
`no-select-star`, copied into `ast-grep/`. Each was tried by planting what
it must catch.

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
  (`wrong_locale`). `mor_dev` and `mor_sandbox` are converted;
  `mor_dev_libc` and `mor_sandbox_libc` are the old ones, dropped by the
  user once satisfied.
- Text order: the lists of PSP and bank accounts (staff pages, sandbox)
  order by name `COLLATE "und-x-icu"`.
- `deadlock_timeout` is PostgreSQL's default and paused backends are resumed
  before the run lock, both until step 5.

## 3. The transaction helper (built)

`src/mor/db/connect.py`: `connect` always opens autocommit, and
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
- Three rules hold it: the candidate `only-transaction-begins-or-commits`,
  copied; `connections-are-autocommit` (psycopg's own `transaction()`, or
  a connection left at its default); and `transaction-only-in-callers`,
  which lists the callers. Only `src/mor/fakes/echo.py` is ignored; the
  echo tests open their connections with `connect`, so they are converted.
- Each was tried by planting what it must catch.

## 4. Order, clock, randomness, ids

**4a. Numbers for "newest".** A uuid7's order is the order of each process's
clock, and two made from one `now` sort by chance. What decides by it
today, and what decides instead:

| Where | Instead |
|---|---|
| newest payment attempt (`checkout/flow.py`, `session_attempts`) | `payment_attempt.number`, unique per session, assigned under the session's lock |
| market load in force (`markets/store.py`) | `market_load.number`, unique, under the load's lock |
| SKU code in force (`merchants/classifications.py`) | `sku_classification.number`, unique per merchant and SKU; the writer takes the merchant's row `FOR NO KEY UPDATE` (today it locks nothing) |
| ship-from in force (`merchants/ship_from.py`) | `merchant_ship_from.number`, unique per merchant, the same lock |
| PSP route tie-break (`psp/accounts.py`) | `psp_route.number`, unique, under a transaction advisory lock |
| an attempt's settlement lines (`settlement/store.py`) | `settled_at, vendor_line_id`: the vendor's own facts, the same whichever arrived first. Storing takes no lock, so a number could not be right |
| newest finished carrier price (`carriers/prices.py`) | `number`, unique per question, assigned where the lookup is made |

`FOR NO KEY UPDATE`, not `FOR UPDATE`: both make a second writer wait, but
`FOR UPDATE` also blocks every insert that references the merchant (a
session, an order), checked on PostgreSQL 18 (30-Nov-2026). `set_kyb_state`
uses `FOR UPDATE` and changes with it; a pay step's `FOR SHARE` still waits
for it.

The settlement order was tried (30-Nov-2026): the settlement tests and the
normal budget of the order and settlement fuzzers pass with it, and the
order reversed fails
`test_a_payment_settled_twice_keeps_its_first_line_whichever_runs_first`.
All lines of one file share their `settled_at`, so the line id often
decides. The fake's ids sort in the order they were made; a real vendor's
may not, and then "first" between two lines of one moment is only the same
line every time. `plan-payments.md` §7 ("in the order the PSP sent them")
is reworded with it.

A migration numbers the existing rows by their id order. Lists shown to
staff order by `created_at, id`. Where the order only says which row is
read first (`bank/matching.py`), the step checks that nothing decides by
it. The two sandbox queries with ties get one.

**4b. Clock.** `[tool.conventions] entry-points` lists `web/serve.py`,
`messaging/worker.py`, `seed.py`, the migrate runners, `markets/load.py`
and the `__main__.py` files, which switches both shared rules on (what
4c converts waits in `one-random-source`'s ignores). Outside echo the 10
reads in `src` are all in those. The three in tests and the `now()` in `tests/ledger/test_store.py` go; `no-clock-in-sql` is copied.
The fuzzers' clocks start in 2043, and an invariant checks that every
stored timestamp lies within the run.

**4c. Randomness and ids.** The entry point makes `rng` beside `now`, per
step (a request, a worker's turn), never one kept in a module, and passes
it down. In prod it is `random.SystemRandom()`. The draws to convert outside
echo: `merchants/store.py` (API keys), `orders/flow.py` (the buyer's
token), `seed.py`. Tests pass `random.Random(<literal>)`; a machine draws
one with `strategies.randoms()`. Its default, which the rule names, spends
a draw on every value, and an action makes many ids; with
`use_true_random=True` it is one drawn seed. Both are measured first: the
default is used unless it is slower or reaches less, and then the rule is
brought up (Rules to review).

Ids: `new_uuid7(now, rng)` in `mor.ids`, 48 bits of milliseconds, 74
bits of `rng`. Bearer links keep at least what `plan-quote.md` counts on.
31 calls outside echo; `no-uuid7-from-the-wall-clock` is copied. `AGENTS.md`
("Ids are uuid7", `typed-ids`) and the docstrings that rely on id order
change with it. The fake PSP sorts by our reference because it was in
creation order (`fakes/psp.py`); it gets its own `seq`.

**4d. Replay check.** As `fuzzing.md`: each flow fuzzer twice on one seed in
two processes with different `PYTHONHASHSEED`, traces compared, as soak
targets of their own. From news-check `tests/replay.py`; the dump digest
is new, for PostgreSQL. PostgreSQL cannot reverse unordered rows, so a
missing `ORDER BY` shows only by chance: the four multi-row queries
without one were read by hand, and none decides by order.

## 5. The scheduler

`plan-replay.md`, Parallel runs, and the shipment run moved onto it. Then
`one-task-at-a-time` is copied; its `ignores` are the scheduler's tests and
what is still to convert. 15 findings in 9 files, all tests, among them
`tests/concurrent/run.py` and the payment fuzzer's double submit. Each
goes onto the scheduler or is pinned as a two-connection test.

The fake PSP pushes its webhook inside its own transaction
(`fakes/psp.py`, `_record_event` and `handle_redeliver`), an outside call
under a row lock, which `transaction` is not for; the fake carrier commits
first. Under the scheduler the webhook's statements would gate while the
fake's lock is held, so it is changed here, before the fakes are gated.

Two changes in `tests/cluster.py` belong to this step (`postgresql.md`, Test
Cluster):

- **Put `-c deadlock_timeout=1d` back** in `_start`, in the change that makes
  the scheduler report deadlocks. A running cluster keeps its old options, so
  stop it in every checkout (`pg_ctl stop -D .pgtest`). Tests that overlap
  connections outside the scheduler then have no deadlock detector.
- **Resume paused backends under the run lock.** `ensure_cluster` does it
  before the lock today, which would wake a live scheduler's. It moves to the
  holder of `SUITE_LOCK`, before `mor_test` is dropped; `ensure_cluster` keeps
  it only before stopping an older major version. Planted: a second run, the
  browser suite and `python -m tests.cluster`, each started while a run has a
  backend paused, leave it paused.

**Before prod, every flow that moves money or calls a vendor has its
parallel run** (Deterministic by design): uvicorn handles requests beside
each other and beside the worker, so a webhook, a buyer's post and a
worker's step overlap with one worker too. Nothing is deployed; the deploy
slice checks it.

## 6. After that, beside the slices

6b step 3 starts here. Alongside:

- **Errors as values.** `UndecodableInbox` is raised in 9 places (payments
  3, shipments 3, echo 2, bank 1) for what a vendor can cause; the worker
  stores its `repr` and retries. It becomes a returned outcome with a
  closed set of kinds. The raise is also what rolls back today, so each
  place decodes before its first write. Every consumer that returns a
  failure is read for a write before it; the handlers were, 30-Nov-2026.
- **Named placeholders.** 337 (305 in `src`). Mechanical; files leave the
  list as they are touched, and the rest in one go at the end.
- **Module containers** typed `Final` with a read-only type, about 25 in
  `src`.
- **Dates.** Two `<time>` attributes in `buyer_html.py` use `isoformat()`
  for `format_instant`.
- **Accessibility and CSS.** The test for what a machine can check; 48
  margin lines in `static/css`; the literal colours in `invoice.css`.
- **Transitional comments** say what must be true on prod. All are
  echo's, so this is 6c.
- `getattr` in `markets/changes.py`: still to decide (`README.md`).
