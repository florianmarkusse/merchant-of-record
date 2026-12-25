# Plan: merchant-of-record conformance

What this project must still change to follow `~/Desktop/conventions/`, in
the order it is done. Counts are from the ledger (`python3
~/Desktop/conventions/hooks/ledger.py`), with the conventions at `699d652`
(25-Dec-2026).

## Where this stands

The full checks pass. Serial replay, the test cluster, the transaction
helper, one clock, one random source, ids from both, the replay check and
the row-order check are built. Nothing is deployed; there is no server.

Steps 1 to 17 are done. All HTML is on `html-builder`. The ledger shows no
live finding but those of `css-size-token` (99), and nothing unexplained. The
row-order check exempts no file.

**Next here: step 18**, the last one: type sizes and spacing on a scale.
It waits on nothing: D6 gives the scale, and no decision is open.

The last soak that ran in full (24-Dec-2026, on `2acd1f8`) passed every target and every
replay target (logs: `~/.local/state/soak/mor/logs`). Every target that counts
its runs ran its full number, with each milestone over its floor. It was the first with
`settlement-runs` (21 of 60 minutes), `payment-runs` (13 of 40) and `order-runs`
(13 of 60), with `shipment-runs` drawing its seed alone (17 of 40), and with
steps 9a, 10 and 12b. Closest to its guard: `order-flow`, 36 of 45 minutes, as
the night before; at the next rise it needs fewer examples or a longer guard.
`settlement-flow` took 42 of 60. The rarest milestones: `payment_needs_person` in
`payment-flow` (1.3% of runs, 1.6% the night before), "a buyer answered a payment
that was over" in `payment-runs` (2.4%) and "an extra label's event kept
unmatched" in `shipment-runs` (3.2%, 0.8% before). `payment_captured` in
`payment-flow` fell from 8.1% to 5.3%, as expected of its double submit.

**Still to check:** the first nightly soak on `53601c0` or later. That of
25-Dec-2026 lost every target after `echo-flow` to its hang guard; the cause is
fixed and the guards are raised. The next is also the first to run the shipment
fuzzers with a person's corrections and rule runs: `shipment-flow`,
`shipment-runs` and `properties` pass within their guards. Their rarest
milestones before it, on 538 runs of `shipment-flow`: "polled until the return
window closed" and "polled until returned" (1.5% each); on 60 of
`shipment-runs`: "an event counted again" (2%).

To correct in a conventions session: their `docs/plan-fuzzing.md` twice says echo
waits for `docs/plan-shipments.md`, 6c. The echo flow is retired and that plan is
now `design-shipments.md`, so nothing there waits on it.

## End state

Every shared and candidate rule runs here. `ignores`, `function-ignores`,
inline suppressions, the module-state `KEPT` list and the vulture whitelist
hold only the entries under Kept exemptions. This plan is deleted and its
lasting rules are in `AGENTS.md`.

## How a step is done

- A step is a session of its own, ending with `/handoff`.
- How a change to a stylesheet, a check or a fuzzer is tried is in
  `.ai/rules/commands-and-tests.md`, Trying a change.
- `agent_hook.py` called by hand names its command (`checks`, `ruff`): without
  one it waits for a hook's JSON on stdin and never ends. Piped into `tail`, its
  exit code is lost: `set -o pipefail`, or read its last line.
- The commit hook takes the whole tree or nothing: two changes that need two
  commits are made one after the other.

## Kept exemptions

| Entry | Reason (checked against) |
|---|---|
| `msgspec-structs-are-frozen-and-closed`: the fakes and their client files (`dev_client.py`) | Wire records whose schema is the vendor's, which may add a field at any time. All 65 are frozen; only `forbid_unknown_fields` is missing (read) |
| `routes-in-route-table`: `src/mor/dev_vendors/*.py` | Each fake is a vendor's own server, joined to the app only outside prod (`main.py`) |
| `locked-row-made-by-its-lock`: three `lock_*` functions and `record_payment` | They are the functions the rule names; `record_payment` returns the row it was handed locked (read) |
| `nets`: `messaging/worker.py::run_one` | The worker's one net: it records the failure on its own delivery |
| `allowed-imports`: `tests/cluster.py` | pytest exports no public type for its capture manager |
| `inline-suppression`: `test_money_refuses_a_float_amount` | The test hands in the wrong type on purpose; the runtime check is what it tests |
| `typed-ids`: `ids.py`, `public_ids.py`, `messaging/store.py` | The module that makes the ids, the parser before a kind is known, and messages about an aggregate of any kind (`AGENTS.md`). |
| `typed-ids`: the fakes and their client files | They speak the vendor's plain strings (`AGENTS.md`) |
| `KEPT`: `mor.db.numeric.WholeNumericLoader` | psycopg's loader API requires a subclass |
| `allowed_blobs`, `allowed_floats`, the run clock's `ahead` and `given` lists | Each carries its reason, or names a deadline or a researched date |

Nothing else is on a list. Each entry in `pyproject.toml` has its reason beside it.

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

D6. Decided: the stylesheets use one scale, the same for
`buyer.css`, `staff.css` and `invoice.css`, written in each file's `:root` as the
colors are, since a page links one stylesheet.

- Spacing, in rem: `--space-1` to `--space-12` are 0.125, 0.25, 0.375, 0.5, 0.625,
  0.75, 1, 1.25, 1.5, 2, 3 and 4. Every literal goes to a step near it, `px` in
  `buyer.css` included. The largest move is the indent of a part in the staff
  build-up, 1.7rem to 1.5rem (3.2 px); the rest move by 2.4 px or less.
- Type, in rem: `--text-s` 0.8, `--text-m` 0.875, `--text-l` 1, `--text-xl` 1.125,
  `--text-2xl` 1.25, `--text-3xl` 1.5. The staff pages' six sizes between 0.78
  and 0.9rem become the first two; no text moves by more than 1.2 px.
- Fixed facts keep their value under a name: the body text (`--text-body`: 16px,
  15px, 11pt) and the invoice's page margin (`--page-margin`: 18mm 16mm).
  WeasyPrint resolves `var()` from `:root` inside `@page` (tried on 25-Dec-2026).

Not a step for every value there is, which would move nothing but is no
scale: `web.md` asks that a new value become a step, not a one-off.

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

On: `fromisoformat-only-in-dates`, `isoformat-only-in-dates`, `no-any-annotation`, `one-database-connect`, `one-json-reader`,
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
PostgreSQL says the second waits (`second_waits`, `until_blocked`). On: `waits-through-tasks`; no file is left under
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

As D1. On: `no-fake-in-src`. The fake carrier renders its PDFs inline (D3).

Done.

### 8. One JSON writer, one PostgreSQL connect

On: `one-json-writer`, `one-postgresql-connect`. The first
cannot see a dict handed to `msgspec.json.encode`; for the fakes, the type of
`json_answer` refuses it. The two status routes answer through
`mor.web.status_wire`. Tests connect with `tests.cluster.connect_sync`, or
async with ours or the kit's `connect`.

Done.

### 9a. Threads, sleeps, the environment, reads before writes

On: `no-thread-start`, `thread-audit-loaded`, `sleep-only-at-entry-points`,
`environment-only-at-entry-points`,
`reads-inside-transaction`. The invoice PDF renders in a child process (D3).
Both conftests and `tests/cluster.py` are entry points, as in fruggals and
recruitment: the cluster module runs on its own, and its database names are
constants. A fuzzer takes its budget from `tests.budget.examples`. A test that
waits for another process looks again at once, with a count that only ends a
test that hangs. A handler that decides under a transaction reads the
request's body before it opens one.

Done.

### 9b. No wildcard over a closed set

On: `no-wildcard-over-closed-set`, which reads `src`.
A consumer that gets several facts narrows with `isinstance` and raises
`WrongFact`, then matches them all. The check cannot see a closed set typed
`str`.

Done.

### 10. Structured tuples

On: `no-structured-tuple`. The check reads
annotations only: a tuple whose type is inferred (`key = (a, b)`) passes. A
numeric tuple keeps its shape under a `type` alias (`_Rank`, `Place`). A fuzzer
draws a record with `strategies.builds` where it drew `strategies.tuples`.

Done.

### 11. Typed inbox failures

As D2, in `mor.vendor_inbox`: `UndecodableInbox` holds an `UndecodableKind`, the
inbox row's id under its own type, and the decoder's words. A kind names the
inbox and what its bytes should have held. Each port's
tests show, through `tests/undecodable.py`, that the delivery fails with the kind
and that nothing was written; for the carrier's match, that an event already
sent on rolls back.

Done.

### 12a. Named placeholders

On: `named-placeholders`. An insert names each
placeholder after its column, any other statement after the value passed. The
`%s` in `tests/payments/test_payment_properties.py` and
`tests/settlement/test_settlement_properties.py` fills in a JSON body, not SQL.

Done.

### 12b. Rows through one place

On: `rows-through-one-place`. A list of one
column is `fetch_all` with a record of one field. The fact types a run sent
come from `tests.flow.reach.facts_sent`.

Done.

### 13. Codes and ids with a type

On: the local rule `typed-domain-codes` (`ast-grep/rules/`), which refuses `str`
for the names it lists, and only for those: a new code adds its name there. It
does not see a code under another name (`code`, `card`) or a dict keyed by one;
pyright and the typed checks follow those from the slots that are typed. The
merchant's category is a `str` until it is found among ours (`LineIn`). In
`typed-ids`, only the kept entries are left. Two fact fields keep
`str` until that fact's next version (`messaging.md`):
`PspEventReceivedV1.currency` and `QuoteRefusedV1.code`.

Done.

### 14. `scripts/markets.py` under the same checks

As D5. pyright's `include` has `scripts`, so no `assert_never` fallback is left,
and the module-state check imports the script (`not_importable` is empty). The
exchange rates are read by `load` and carried in `Data`, not kept by the module.

Done.

### 15. Module containers and CSS

A module dict is `Final =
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

### 17. Every list read once more

The ledger, the audit of all projects and each list were read against Kept
exemptions, and each entry has its reason in `pyproject.toml`. What lasts of this
plan is in `AGENTS.md` and `.ai/rules/commands-and-tests.md`. Of the candidates, only
`plan-steps-name-tier` passes in every project and can graduate (the
conventions' `docs/backlog.md` has it). The others wait on the conventions repo
itself, `isoformat-only-in-dates` also on news-check, profile-manager and
recruitment, and `css-size-token` on fruggals, news-check, recruitment and step 18.

Done.

### 18. Type sizes and spacing on a scale, and close out
Tier: standard — builds the scale D6 designs, over 99 declarations in three files.

`css-size-token` finds 61 literals in `staff.css`, 25 in `buyer.css` and 13 in
`invoice.css`. Put D6's scale in each `:root` and move them to it. Look at every
page before and after, the invoice also as a PDF with 1 and 100 lines: does a
table of the staff pages still fit at 390 pixels, and does the invoice break its
pages where it did?

The nearest step is never a tie. One value does not take the nearest: the buyer
page's `h2` (1.05rem) goes to `--text-xl`, or it would be the size of the body
text. A tag's 0.05rem goes up to 0.125rem, so look at the pills. The phone rules at
the end of `staff.css` override paddings set above them: convert both. The check
reads only fonts, margins, paddings and gaps, so widths, borders and radii stay.
`python3 ~/Desktop/conventions/hooks/ledger.py` counts what is left (48 seconds).

Switch on: `css-size-token`. Then delete this plan, its lines in `AGENTS.md` and
`docs/README.md`, and take what "Where this stands" still holds (the soak to
check, the line for a conventions session) to where it is acted on.

Done when: the full checks pass with it on, and the ledger shows nothing live.
