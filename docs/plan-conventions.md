# Plan: merchant-of-record conformance

What this project must still change to follow `~/Desktop/conventions/`, in
the order it is done. Counts are from the ledger (`python3
~/Desktop/conventions/hooks/ledger.py`) and a search of the code, on
`e8f6fec` with the conventions at `f1447aa` (22-Dec-2026). "6c" is always
the echo flow's removal (`plan-shipments.md`, Steps), so no step here has that
number.

## Where this stands

The full checks pass. Serial replay, the test cluster, the transaction
helper, one clock, one random source, ids from both, the replay check and
the row-order check are built. Nothing is deployed; there is no server.

Steps 1 to 16 are done and on `main`. All HTML is on `html-builder`.

**Next here: step 17**, which waits on 6c and `plan-row-order-complete.md`. No
decision is open. The work goes on in those and the other plans, in the order of
`README.md`.

The last soak (23-Dec-2026, on `3f4e19b`) passed every target and every
replay target (logs: `~/.local/state/mor-soak/logs`), and every milestone is
over its floor. Closest to its guard: `order-flow`, 36 of 45 minutes, up from
33 on 20-Dec-2026; at the next rise it needs fewer examples or a longer guard.
`settlement-flow` took 43 of 60.

That soak ran `shipment-runs` with every turn drawn. No soak has run it with
the seed as its only draw (`41a10b2`). In the first that does (the timer runs
one on `main` each night at 02:00 CET) it should take about 17 of its 40
minutes; look at its reach of "an extra label's event kept unmatched", the
rarest there (0.8% of 500 runs before, floor 0.5%).

No soak has run `payment-flow` with its double submit on the scheduler either.
Over three seeds of 150 examples (23-Dec-2026) it took 5% longer, and
`payment_captured` was reached by 6% of runs, 10% before; look at that and at
`payment_needs_person`.

Nor has a soak run on step 9a: there the budgets come through
`tests.budget.examples` (tried with 3 and 5 examples under the `replay` and
`soak` profiles), and waits for a lock or a crashed backend look again without
a pause. In the first that does, check that each target ran its full number of
examples and that no guard came closer.

Nor have `settlement-runs`, `payment-runs` and `order-runs` run in one, nor any
flow run with its turns drawn anew at a transaction's end (`design-replay.md`,
Parallel runs). Look at their time against their guards (`deploy/soak.toml`) and
at the rarest milestones: "a buyer answered a payment that was over" (3% of 60
runs) and `payment_needs_person` in `order-runs` (3% of 150). A failure of
`check_each_attempt_moves_once` in `payment-flow`, `order-flow` or
`settlement-flow` is a finding about the flow.

No soak has run on step 10 either: there the payment fuzzer draws a scripted
fault as one record instead of two arguments. Compare its reach with the soak
before.

Nor on step 12b, where the fuzzers' checks read their rows through the typed
helpers. A read that took the first of several rows now raises on a second
(`expected at most 1 row`): in `payment-flow` the fake's open payment for one
reference, which should never be two. Such a failure is a finding about the
flow, not about the read.

Also open, in a plan of its own: the last views of the row-order proof
(`plan-row-order-complete.md`, steps 5 and 6).

## End state

Every shared and candidate rule runs here. `ignores`, `function-ignores`,
inline suppressions, the module-state `KEPT` list and the vulture whitelist
hold only the entries under Kept exemptions. This plan is deleted and its
lasting rules are in `AGENTS.md`.

## How a step is done

- A step is a session of its own, ending with `/handoff`.
- A check goes on in the step that converts what it covers. Files the step
  leaves failing go into that rule's `ignores`, which then only shrinks.
- `agent_hook.py` called by hand names its command (`checks`, `ruff`): without
  one it waits for a hook's JSON on stdin and never ends. Piped into `tail`, its
  exit code is lost: `set -o pipefail`, or read its last line.
- The full checks pass for the tree they ran on: edit nothing, docs included,
  until they end. `agent_hook.py project-shape` takes seconds and goes first. It
  names one graduated candidate a run, so repeat it until it is quiet; the opt-in
  of a graduated rule is removed, since the rule then runs everywhere.
- The echo flow (`src/mor/echo/`, `src/mor/dev_vendors/echo.py`, its tests) goes
  into every such list and is not converted: 6c removes it, and its entries
  with it. It has to pass the suite throughout.
- `git mv` takes an `ignores` entry with it, a file's or a folder's glob. A
  rename changes line lengths and import order: `uv run ruff check --fix`, then
  `uv run ruff format`.
- An entry in `entry-points` exempts the file from every rule
  of that list (clock, random, sleep, environment, tasks), so a test file joins
  it only if it is where a process starts.
- Every check is tried by planting what it must catch, in a copy of the
  tree outside the repo. The copy makes a test cluster of its own, to stop
  afterwards; a long run's copy goes on disk (`~/.cache`), not in `/tmp`. Some
  file names have spaces (`git ls-files -z -co --exclude-standard | xargs -0 cp
  --parents -t <copy>`); check that the run is in the copy, since a test that
  passes in the checkout says nothing about the plant. For
  the typed checks copy `.pytest_cache/d/typed-checks` too: warm, their run
  takes half a minute. For an ast-grep rule the copied files are enough, with no
  cluster and no `git init`: `agent_hook.py scan src tests` run in the copy
  applies this project's `ignores` and lists (seconds). It needs `pyproject.toml`,
  `ast-grep/` and `sgconfig.yml` beside them.
- The typed checks run by hand in seconds, without the suite: call
  `typed_checks.scan.findings` as `tests/test_typed_checks.py` does, on
  `tests.cluster.url(TEST_DB)`, once a test run has migrated that database. The
  test itself shows only its first finding.
- A codemod works out every file before it writes one, refuses a site it cannot
  convert, and is checked by a second script that compares each call with
  `git show HEAD:<file>`.
- A new `NewType` is given to literals by a codemod that reads the places from
  `pyright --outputjson`. pyright does not see an id widened to `str`: run the
  typed checks by hand before the suite. What else changed shows when both
  versions of a file are compared with `ast`, annotations and type calls taken
  out.
- Aliases and longer names push SQL lines past 88 characters, which
  `ruff format` does not split: `ruff check` lists them.
- `no-domain-name-local` refuses `for payment in …` but does not see the variable
  of a comprehension: name that one by its role too.
- The full checks do not run `tests_browser`: a step that touches it runs
  `uv run pytest tests_browser` too (12 seconds).
- `scripts/markets.py` has no tests. A change to it is checked against the old
  one: `build` before and after on one UTC day, the page compared with `cmp` and
  the workbook cell by cell, then `check` of both on CSVs with a planted error
  of each kind the change touches. The old one (`git show <commit>:scripts/markets.py`)
  runs beside the new in a scratch folder's `scripts/`, with a copy of
  `docs/markets/` next to it: both read the tables from their own parent folder.
- A change to a stylesheet or to markup is looked at in every state of
  `tests/web/page_states.py`: write their HTML to a scratch folder, take
  screenshots with Playwright at 390 and 1200 pixels, light and dark, with the
  old and the new stylesheet. The invoice is also rendered as a PDF, with 1 and
  100 lines. The tests see none of this: they found no grey error and no table
  wider than its page.
- The commit hook takes the whole tree or nothing: two changes that need two
  commits are made one after the other.
- `uv run` rewrites `uv.lock` when the conventions raise their own minimums, and
  the hook refuses to restore it. Read its diff and commit it with the step.
- The ledger shows five findings a rule, in an order that changes from run to
  run, so compare counts and not the lines shown. The rest come from `ast-grep scan
  --config ~/Desktop/conventions/ast-grep/candidates/sgconfig.yml src tests
  tests_browser scripts`, which leaves out no entry point and no `ignores`.
- A planted bug a Hypothesis run finds takes up to five minutes a seed, spent
  shrinking it: in the copy, leave `Phase.shrink` out of the test's phases, and a
  find ends in seconds. A run cut off by a time limit says nothing.
- Reach is compared over three seeds or more (`--hypothesis-seed`), old tree
  beside new: one more draw shifts a seed's whole stream.
- A fuzzer that misses a planted bug is first asked whether its runs reach the
  state the bug needs: a double match needs two payouts open at once, which
  the start of the run has to make.
- How often a fuzzer finds a planted bug is measured through the test itself,
  counting distinct seeds: Hypothesis repeats some. A long run whose finds are
  rare is checked for that first: its seed is its only draw (`fuzzing.md`,
  Pick).
- Runs side by side in one checkout share its cluster's 100 connections, and a
  run of eight workers takes over ten. Each gets a database of its own with
  `PYTEST_XDIST_WORKER=<name>`.
- A change to the test setup, the cluster or a fuzzer is timed before it is
  kept, the one part alone.
- A change to `deploy/soak.toml` is tried on the commit, beside the real one:
  `XDG_STATE_HOME=<scratch> SOAK_QUICK=1 SOAK_DRY_ALERT=1 uv run soak run
  --ref <commit>` (15 minutes), then its worktree removed.

## Kept exemptions

| Entry | Reason (checked against) |
|---|---|
| `msgspec-structs-are-frozen-and-closed`: the fakes and their client files (`dev_client.py`, echo's `fake_client.py`) | Wire records whose schema is the vendor's, which may add a field at any time. All 73 are frozen; only `forbid_unknown_fields` is missing (read) |
| `routes-in-route-table`: `src/mor/dev_vendors/*.py` | Each fake is a vendor's own server, joined to the app only outside prod (`main.py`) |
| `locked-row-made-by-its-lock`: three `lock_*` functions and `record_payment` | They are the functions the rule names; `record_payment` returns the row it was handed locked (read) |
| `nets`: `messaging/worker.py::run_one` | The worker's one net: it records the failure on its own delivery |
| `allowed-imports`: `tests/cluster.py` | pytest exports no public type for its capture manager |
| `inline-suppression`: `test_money_refuses_a_float_amount` | The test hands in the wrong type on purpose; the runtime check is what it tests |
| `typed-ids`: `ids.py`, `public_ids.py`, `messaging/store.py`, `messaging/facts.py` | The module that makes the ids, the parser before a kind is known, and messages about an aggregate of any kind (`AGENTS.md`). The 15 echo ids in `facts.py` go with 6c |
| `typed-ids`: the fakes and their client files | They speak the vendor's plain strings (`AGENTS.md`) |
| `KEPT`: `mor.db.numeric.WholeNumericLoader` | psycopg's loader API requires a subclass |
| `allowed_blobs`, `allowed_floats`, the run clock's `ahead` and `given` lists | Each carries its reason, or names a deadline or a researched date |

Everything else on a list is debt, and a step below removes it, or it goes
with 6c.

## Decisions

D1. Decided: the fakes are dev stand-ins and stay in `src/`, as recruitment's
do (its `AGENTS.md`), named as `vendors.md` says: `src/mor/dev_vendors/`, and a
`dev_client.py` per port. They serve the dev server and the test setup as well
as the tests, and `make_app` refuses them in prod.

D2. Decided: an undecodable inbox row is a raise, typed. It reaches the
worker's one net, which rolls back, and `UndecodableInbox` carries a kind (a
`StrEnum`) and the inbox id. The shared `messaging_kit` takes the same answer
for `open_delivery` (the conventions' `docs/backlog.md`).

D3. Decided: no thread. The invoice PDF renders in a child process, as
recruitment converts an upload (`src/recruitment/documents.py`, `_converted`),
so `no-thread-start` runs here without an exemption, as in the other projects.
Inline it would stop every other request for 16 ms at 5 lines and 159 ms at
100, the most a session may have. A child takes about 260 ms at 5 lines, 195
of them to import WeasyPrint (plain tables, 22-Dec-2026). The fake carrier's
small labels (13 ms) render inline.

D4. Decided: a document that describes a design and has no steps to do is
`docs/design-*.md`; `docs/plan-*.md` is only what has `## Steps`. Fruggals and
recruitment have no `design-*.md`: they delete a plan once it is built, its
lasting rules moved. Ours still guide slices being built.

D5. Decided: pyright checks `scripts/markets.py`, as profile-manager checks its
`scripts` and fruggals its `dev` tools. The script runs in the project's own
environment, without a PEP 723 header, so the `openpyxl` that runs is the one in
the `dev` group that the stubs in `typings/` stand for.

## Steps

### 1. The ledger reports what the checks report
Repo: `~/Desktop/conventions`

`hooks/ledger.py` skips the composed SQL the prover accepts, as the shared
scan does, and gives each typed check its own findings and `ignores`: 0 live
shared findings here, 0 under `dataclass-projections`, 21 under
`no-wildcard-over-closed-set`.

Done.

### 2. Checks for what no tool caught
Repo: `~/Desktop/conventions`

The candidates `subprocess-through-asyncio` and `isoformat-only-in-dates`.
Not checkable, and why: whether a "no fuzzer needed" reason is true (step 4),
whether an exception's fields say enough (step 11), and an outside call made
through a helper while a transaction is open (step 5b; the scheduler shows
it as a turn taken while a lock is held).

Done.

### 3. Rules that pass, or nearly

On: `fromisoformat-only-in-dates`, `isoformat-only-in-dates` (echo's fake in
`ignores`), `no-any-annotation`, `one-database-connect`, `one-json-reader`,
`rows-converted-in-persistence`, `subprocess-through-asyncio`, `typed-codes`.
Days and moments are written by `conventions_core.dates`, a prod dependency;
`mor.dates` keeps what reads a vendor's moment.

Done.

### 4. A person's bank link is fuzzed

`test_settlement_flow_fuzz.py` links credits to payouts as the staff page
offers them: right or wrong, twice, one credit to two payouts, two credits to
one payout, and after the rule's own match. `record_entry` is a flow call in
`tests/test_coverage_ledger.py`, and each staff write says why it needs no
fuzzer.

Done.

### 5a. One run on the shared scheduler

`tests/concurrent/test_probe_runs.py`: two workers drain the probe flow on
`fuzz_check.postgresql_scheduler`, on `tests/cluster.py`'s database, and a run
replays the same steps twice. `mor.db.connect.connect` takes the scheduler's
`open_connection`.

Done.

### 5b. The shipment run on the scheduler

`tests/concurrent/run.py` holds what the flow runs share and
`test_shipment_runs.py` is on it; how it works, and what was planted, is in
`design-replay.md`, Parallel runs. Both `make_app`s, every handler, every fake
and `tests.helpers.wire` take the `Connect`; the fakes' plain one is
`mor.dev_vendors.connection.connect`. The fake PSP commits before it pushes a
webhook. The cluster runs with `scheduler_reports_deadlocks`.

Done.

### 5c. The other races

`tests/races.py` holds the two forms. Steps that open connections of their own
go onto the scheduler (`run_race`): the invoice workers, requests with one
idempotency key, the double press on the page, and the payment fuzzer's double
submit, each turn drawn. Steps that take a connection hold the first open until
PostgreSQL says the second waits (`second_waits`, `until_blocked`). The echo
workers run on plain `Tasks` until 6c, since echo's fake opens its own
connections. On: `waits-through-tasks`; no file is left under
`one-task-at-a-time`.

Done.

### 6a. HTML through `html-builder`: the pattern
Done.

### 6b. HTML: the staff pages
Done.

### 6d. HTML: the fakes
Done.

### 6e. HTML: the markets script
Done.

### 7. The fakes are dev stand-ins

As D1. On: `no-fake-in-src`, echo's client in `ignores`. `web/webhooks.py`
imports its signature header from that client, in code prod runs; that goes with
6c. The fake carrier renders its PDFs inline (D3).

Done.

### 8. One JSON writer, one PostgreSQL connect

On: `one-json-writer`, `one-postgresql-connect`, echo in `ignores`. The first
cannot see a dict handed to `msgspec.json.encode`; for the fakes, the type of
`json_answer` refuses it. The two status routes answer through
`mor.web.status_wire`. Tests connect with `tests.cluster.connect_sync`, or
async with ours or the kit's `connect`.

Done.

### 9a. Threads, sleeps, the environment, reads before writes

On: `no-thread-start`, `thread-audit-loaded`, `sleep-only-at-entry-points`,
`environment-only-at-entry-points` (echo's fuzzer in `ignores`),
`reads-inside-transaction`. The invoice PDF renders in a child process (D3).
Both conftests and `tests/cluster.py` are entry points, as in fruggals and
recruitment: the cluster module runs on its own, and its database names are
constants. A fuzzer takes its budget from `tests.budget.examples`. A test that
waits for another process looks again at once, with a count that only ends a
test that hangs. A handler that decides under a transaction reads the
request's body before it opens one.

Done.

### 9b. No wildcard over a closed set

On: `no-wildcard-over-closed-set` (echo's flow in `ignores`), which reads `src`.
A consumer that gets several facts narrows with `isinstance` and raises
`WrongFact`, then matches them all. The check cannot see a closed set typed
`str`.

Done.

### 10. Structured tuples

On: `no-structured-tuple`, echo's two test files in `ignores`. The check reads
annotations only: a tuple whose type is inferred (`key = (a, b)`) passes. A
numeric tuple keeps its shape under a `type` alias (`_Rank`, `Place`). A fuzzer
draws a record with `strategies.builds` where it drew `strategies.tuples`.

Done.

### 11. Typed inbox failures

As D2, in `mor.vendor_inbox`: `UndecodableInbox` holds an `UndecodableKind`, the
inbox row's id under its own type, and the decoder's words. A kind names the
inbox and what its bytes should have held; echo's two go with 6c. Each port's
tests show, through `tests/undecodable.py`, that the delivery fails with the kind
and that nothing was written; for the carrier's match, that an event already
sent on rolls back.

Done.

### 12a. Named placeholders

On: `named-placeholders`, echo's five files in `ignores`. An insert names each
placeholder after its column, any other statement after the value passed. The
`%s` in `tests/payments/test_payment_properties.py` and
`tests/settlement/test_settlement_properties.py` fills in a JSON body, not SQL.

Done.

### 12b. Rows through one place

On: `rows-through-one-place`, echo's three files in `ignores`. A list of one
column is `fetch_all` with a record of one field. The fact types a run sent
come from `tests.flow.reach.facts_sent`.

Done.

### 13. Codes and ids with a type

On: the local rule `typed-domain-codes` (`ast-grep/rules/`), which refuses `str`
for the names it lists, and only for those: a new code adds its name there. It
does not see a code under another name (`code`, `card`) or a dict keyed by one;
pyright and the typed checks follow those from the slots that are typed. The
merchant's category is a `str` until it is found among ours (`LineIn`). In
`typed-ids`, only the kept entries and echo's are left. Two fact fields keep
`str` until that fact's next version (`messaging.md`):
`PspEventReceivedV1.currency` and `QuoteRefusedV1.code`.

Done.

### 14. `scripts/markets.py` under the same checks

As D5. pyright's `include` has `scripts`, so no `assert_never` fallback is left,
and the module-state check imports the script (`not_importable` is empty). The
exchange rates are read by `load` and carried in `Data`, not kept by the module.

Done.

### 15. Module containers and CSS

`KEPT` holds only echo's name. A module dict is `Final =
MappingProxyType[K, V]({...})`; an object a module kept is made where it is used.

`tests/web/test_accessibility.py` reads every page state of
`tests/web/page_states.py` and holds the colors of each stylesheet to WCAG AA.
The fakes' own pages are left out, as vendors' pages, and so is the markets
page, which the script writes. Margins only align; the invoice spaces by
padding, since a PDF breaks pages only in block flow.

Done.

### 16. Plans that are plans

As D4. On: `plan-steps-name-tier`. A step a person does, not a session, stands
outside `## Steps` (`plan-logistics-next.md`), since it has no tier.

Done.

### 17. Close out
Tier: standard — reading every list once more against Kept exemptions.

After 6c and `plan-row-order-complete.md`. Run `/audit`'s ledger; every
candidate is on and only kept exemptions are left, each with its reason
beside it in `pyproject.toml`. Report which candidates every project passes
and can graduate (a graduated one leaves the list in `pyproject.toml`).
Move what lasts to `AGENTS.md` and delete this plan.

Done when: the ledger shows nothing live and nothing unexplained.
