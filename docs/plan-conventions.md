# Following the shared conventions

What this project must still change to follow `~/Desktop/conventions/`,
in the order it is done. Counts were taken on `0028715` with the
conventions at `78260d0` (30-Nov-2026). When the last step is done this
file goes; the rules that stay are in `AGENTS.md` and the conventions.

## Where this stands

Step 1 is built, but for the saved examples, which wait on a rule (Rules
to review, the fixed seed). **Next: step 2.**

- Waits on the user: the fixed seed's rule; and before step 2 stops the
  server on 8741 and converts `mor_dev` and `mor_sandbox` (asked then).
- Before starting: the last soak
  (`~/.local/state/mor-soak/logs`). The first one over the concurrent runs
  (`shipment-runs`) and the 45 minute guard of `properties` starts
  01-Dec-2026 01:00 UTC. A finding in it comes first. `shipment-flow`
  reaches "matched by both sides" in 0.45% of runs at worst, under its
  floor of 0.5% (28-Nov-2026), so it can fail by chance.

Why now, before 6b step 3: 6b still adds six steps of tables, messages and
fuzzing, and each would be written under the old rules. Waiting for 6c
gains little: the echo flow is 2,600 lines of source, but 6 of the 37
`uuid.uuid7()` calls.

## How a step is done

- A step is a session of its own, ending with `/handoff`; step 4 is four
  (4a to 4d). It is one commit or a few, self-reviewed, pushed.
- The full checks run before each commit of code
  (`claude_hook.py checks`, about 5 minutes here); the Stop hook runs only
  the static ones. Nothing else runs pytest in this checkout meanwhile,
  until step 2's lock.
- Tracked files change through Edit or Write. The mechanical conversions
  (ids, placeholders) may be a codemod over many files.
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
- **The fixed seed turns the example database off** (`fuzzing.md`, "Every
  run is repeatable"). The rule takes `--hypothesis-seed=0` and not
  `derandomize`, because that one "also turns off the `.hypothesis/`
  replays". So does the seed: Hypothesis sets its database key to `None`
  when a seed is forced (`core.py`, 6.170.17; tried 30-Nov-2026: a failing
  machine under the option saves nothing, and a failure saved without it
  is not replayed under it). `uv run pytest` and the soak each force one,
  so neither saves or replays, in every project that has the option.
  Proposed: keep the seed and drop the claim. "The fixed seed finds the
  same failure again on the same commit; a soak's failure is replayed by
  its blob or its seed, then pinned as an `@example`. A forced seed turns
  the example database off, so nothing is replayed from `.hypothesis/`."
  The other way is Hypothesis's `@seed` on every property and machine,
  with the value from a variable: it keeps the database (tried: it saves,
  and replays first), but needs a decorator on each test and a check that
  none is missing. Waits on it: the soak saving into the repo's example
  database (`plan-replay.md`, Serial fuzzers), which the proposal drops.
- **`RESTART IDENTITY` is not every sequence** (`fuzzing.md` and
  `postgresql.md`): it restarts only those a column owns. The fakes'
  `fake_id` is a plain `CREATE SEQUENCE`, so `empty_tables` restarts the
  unowned ones too. Proposed: add "and restart the sequences no column
  owns".
- **The worked example** (`postgresql.md`) is this project's
  `plan-architecture.md` §1 and §4, which follow the rules on locks but
  not yet those on order (step 4).

## 1. Serial replay, and the checks that pass already (built)

Replay as `plan-replay.md`, Serial fuzzers. Besides it: managed Python
only (`pyproject.toml`); sequences restarted by `empty_tables`
(`tests/helpers.py`, held by `tests/test_helpers.py`); no profile timed
(`tests/test_hypothesis_profiles.py`); the schema test
(`tests/db/test_schema.py`); and the candidates `no-module-state` and
`no-select-star`, copied into `ast-grep/`. Each was tried by planting what
it must catch.

## 2. The test cluster

As `postgresql.md`, Test Cluster and Locale. Every database here is libc
`en_US.UTF-8` on the system cluster.

- `.pgtest/` per checkout, set up by `tests/conftest.py`. The soak's
  checkout gets its own, so `MOR_TEST_DATABASE` and `mor_soak` go, and
  `mor_test` is the one name. The browser suite's `mor_smoke` moves onto
  it too.
- **One run at a time.** A cluster per checkout does not stop two runs in
  one checkout, which empty each other's tables. On 30-Nov-2026 one run
  had 52 failures and 20 errors of that shape, with code that passed
  before and after; the other run was not caught. So a run takes a session
  advisory lock on the cluster's `postgres` database before it recreates
  `mor_test`, and a second one waits, saying so. A run that dies frees it.
- The migration runner refuses a database that is not `builtin`
  `C.UTF-8` (`MigrationRefused`). There is no prod database to wait for.
- `mor_dev` and `mor_sandbox` are dumped, created anew and restored.
  Rehearsed for `mor_sandbox` into a temporary database (30-Nov-2026): all
  114 tables restored with the same row counts, in seconds. This
  stops the server on 8741, and **is asked first**. Without it the next
  `mor.db.migrate` on them refuses.
- Text order: staff lists sorted by a name get `COLLATE "und-x-icu"`.

## 3. The transaction helper

`only-transaction-begins-or-commits` finds 105 places in `src` (24 in the
whole tree are echo's) and 222 with the tests.

- `mor.db.connect.connect` always opens autocommit; `transaction(conn)`
  (an async context manager on psycopg's) is the only code that begins or
  commits. The worker already works so.
- A returned failure after a write rolls back with `raise
  psycopg.Rollback()` inside the block, and the response is built after
  it. The handlers read in the audit already roll back wherever they
  return a failure after a write (`web/api.py`, `web/buyer.py`).
- Reads outside a transaction see each statement's own snapshot, as under
  `READ COMMITTED` today.
- Our rule `commit-only-in-callers` is replaced. "Persistence functions
  never commit" then means they never open `transaction` either; its
  successor keeps the list of callers.
- Before the scheduler: it is the one place that marks a step's
  boundaries.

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
