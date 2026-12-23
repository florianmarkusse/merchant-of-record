# Plan: merchant-of-record conformance

What this project must still change to follow `~/Desktop/conventions/`, in
the order it is done. Counts are from the ledger (`python3
~/Desktop/conventions/hooks/ledger.py`) and a search of the code, on
`e8f6fec` with the conventions at `f1447aa` (22-Dec-2026). "6c" is always
the echo flow's removal (`plan-shipments.md` §1), so no step here has that
number.

## Where this stands

The full checks pass. Serial replay, the test cluster, the transaction
helper, one clock, one random source, ids from both, the replay check and
the row-order check are built. Nothing is deployed; there is no server.

Steps 1 to 6a are done and on `main`. The buyer, order and invoice pages are on
`html-builder`; the staff pages, the sandbox, the fakes and the markets script
are still on `htpy`.

**Next: step 6b.** It waits on nothing. What 6b step 3 needed from this plan is
done; the rest runs beside the slices. One decision is open: D4 blocks step 16.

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
`payment_needs_person`. Neither soak blocks step 6b.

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
- The echo flow (`src/mor/echo/`, `src/mor/fakes/echo.py`, its tests) goes
  into every such list and is not converted: 6c removes it, and its entries
  with it. It has to pass the suite throughout.
- Every check is tried by planting what it must catch, in a copy of the
  tree outside the repo. The copy makes a test cluster of its own, to stop
  afterwards; a long run's copy goes on disk (`~/.cache`), not in `/tmp`. For
  the typed checks copy `.pytest_cache/d/typed-checks` too: warm, their run
  takes half a minute.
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
| `msgspec-structs-are-frozen-and-closed`: the fakes and the `fake_client.py` files | Wire records whose schema is the vendor's, which may add a field at any time. All 55 are frozen; only `forbid_unknown_fields` is missing (read) |
| `routes-in-route-table`: `src/mor/fakes/*.py` | Each fake is a vendor's own server, joined to the app only outside prod (`main.py`) |
| `locked-row-made-by-its-lock`: three `lock_*` functions and `record_payment` | They are the functions the rule names; `record_payment` returns the row it was handed locked (read) |
| `nets`: `messaging/worker.py::run_one` | The worker's one net: it records the failure on its own delivery |
| `allowed-imports`: `tests/cluster.py` | pytest exports no public type for its capture manager |
| `inline-suppression`: `test_money_refuses_a_float_amount` | The test hands in the wrong type on purpose; the runtime check is what it tests |
| `typed-ids`: `ids.py`, `public_ids.py`, `messaging/store.py`, `messaging/facts.py` | The module that makes the ids, the parser before a kind is known, and messages about an aggregate of any kind (`AGENTS.md`). The 15 echo ids in `facts.py` go with 6c |
| `typed-ids`: the fakes and `fake_client.py` | They speak the vendor's plain strings (`AGENTS.md`) |
| `KEPT`: `mor.db.numeric.WholeNumericLoader` | psycopg's loader API requires a subclass |
| `allowed_blobs`, `allowed_floats`, the run clock's `ahead` and `given` lists | Each carries its reason, or names a deadline or a researched date |

Everything else on a list is debt, and a step below removes it, or it goes
with 6c.

## Decisions

D1. Decided: the fakes are dev stand-ins and stay in `src/`, as recruitment's
do (its `AGENTS.md`), named as `vendors.md` says. They serve the dev server
and the test setup as well as the tests. `src/mor/fakes/` becomes
`src/mor/dev_vendors/`, each `fake_client.py` becomes `dev_client.py`, and
`make_app` still refuses them in prod.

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

D4. What are the nine design documents called? `plan-steps-name-tier`
wants `## Steps` in every `docs/plan-*.md`, and nine of ours describe a design
and have no steps to do. Recommendation: rename them `docs/design-*.md`, with
the 199 references in `src` and 73 in `tests` by codemod. Applied migrations
are not edited; `docs/README.md` already explains their old names. Against it:
no other project has a `design-*.md`. Fruggals and recruitment delete a plan
once it is built, its lasting rules moved, and give the rest `## Steps`; ours
still guide slices being built. Open.

D5. Decided: pyright checks `scripts/markets.py`, as profile-manager checks its
`scripts` and fruggals its `dev` tools. `openpyxl` joins the `dev` group, with
stubs in `typings/` for the calls made, as fruggals has for its untyped
libraries. `scripts` joins pyright's `include`, and the `assert_never`
exemption goes.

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
`plan-replay.md`, Parallel runs. Both `make_app`s, every handler, every fake
and `tests.helpers.wire` take the `Connect`; the fakes' plain one is
`mor.fakes.connection.connect`. The fake PSP commits before it pushes a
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
Tier: light — 6a's pattern, about 680 uses of `htpy`, by the codemod.

`staff_layout.py` and the eight staff pages it frames go in one change: the
two libraries escape each other's markup, so a frame and its content convert
together. Then `sandbox.py`, a page of its own. Split there if a session
cannot hold both.

- `scripts/htpy_codemod.py` does the elements; its docstring says what is
  done by hand before and after. It has been tried on every file left and
  each result compiles.
- The locals to rename first are named after an element: `table`, `form`,
  `label`, `option`, `legend`, `span`, `title`, `script`, `body`.
- Render every state of the pages from made-up records before and after, and
  compare the two parsed, not as text: `html-builder` writes `<br />` and
  `<path />`, and leaves quotes in text alone, where `htpy` writes `<br>`,
  `<path></path>` and `&#39;` (`test_staff_markets.py` asserts one `&#39;`).
- A `True` or `False` among the children is dropped by `htpy` and printed by
  `html-builder`; none was found, and pyright does not refuse one.

Done when: none of them imports `htpy`, and of `html-response-takes-html-markup`'s
`ignores` only `fakes/psp.py` is left.

### 6d. HTML: the fakes
Tier: light — 6a's pattern, about 60 uses in `fakes/psp.py` and `fakes/carrier.py`.

Six of `psp.py`'s nine findings are plain sentences sent as HTML; the rule's
message says what they become. The carrier's label and invoice go to WeasyPrint:
compare the PDFs' bytes, which are the same from run to run.

Done when: no file under `src/` imports `htpy`, and
`html-response-takes-html-markup` has no `ignores`.

### 6e. HTML: the markets script
Tier: heavy — a shared package gets an element, then 6a's pattern, 450 uses.

`scripts/markets.py` writes one self-contained file, so its CSS is inline, and
`html-builder` has no `style`. Decided: add it there, in a borrowed worktree of
the conventions (`planning.md`, Borrowing the Conventions). Still to design: a
browser reads CSS unescaped, so the element cannot escape it, and has to say
what it does with text that would close the tag. news-check's two report pages
build theirs with `Html(...)` for want of one. The projects that vendor
`html-builder` need its new wheel.

The script's own dependencies (its PEP 723 header) name `htpy` too. With this
last import, `htpy` leaves `pyproject.toml`, `scripts/htpy_codemod.py` goes, and
the conventions' allowed list drops `htpy`.

Done when: no file imports `htpy` and `docs/markets.html` looks the same.

### 7. The fakes are dev stand-ins
Tier: standard — the renames of D1, and their `ignores` with them.

As D1. `web/webhooks.py:24` imports its signature header from echo's fake
client, in code prod runs; that goes with 6c. The fake carrier renders its
PDFs inline (D3), which clears 2 of the 3 `no-thread-start` sites.

Switch on: `no-fake-in-src` (5, echo's in `ignores`).
Done when: full checks pass and the browser suite passes.

### 8. One JSON writer, one PostgreSQL connect
Tier: standard — the shared rules name both ways; no design is left.

- `one-json-writer`: 12 sites without echo's 8. Our own two
  (`buyer.get_status`, `order_pages.order_status_route`) and the fakes' ten
  answer with a `Struct` through `msgspec.json.encode`.
- `one-postgresql-connect`: 13 sites, all tests. One helper in
  `tests/cluster.py` opens the raw connections, as recruitment's does.
  `connect-modules = ["src/mor/db/connect.py", "tests/cluster.py"]`.

Switch on: both, echo in `ignores`. Done when: full checks pass.

### 9a. Threads, sleeps, the environment, reads before writes
Tier: standard — four rules, each a local fix over a few sites.

- `no-thread-start` (1 after step 7) and `thread-audit-loaded` (1): as D3.
  `invoice_pdf_route` awaits `asyncio.create_subprocess_exec` on a module that
  reads the invoice's HTML from stdin and writes the PDF to stdout. The URL
  fetcher that allows no protocol stays, with a test that it still holds in
  the child, and a child that fails raises. `plan-payments.md` §6 names the
  thread and changes with it.
  `thread_audit_allowed` names `mypy` (`typed_checks/scan.py`).
- `sleep-only-at-entry-points` (6): `fakes/hang.py` takes its sleeper from
  `serve.py`. The other five pause between two looks at a condition another
  process brings about: `tests/races.py`, `test_wake.py` (2), `helpers.crash`
  and the browser suite's start.
- `environment-only-at-entry-points` (21, all tests): `tests/conftest.py`
  reads the environment once; the fuzzers' `finish` calls, `cluster.py` and
  the concurrent runs take it as an argument.
- `reads-inside-transaction` (12): the read moves inside, and the refusal
  with it. In `web/buyer.py:254` and `web/api.py:123`, `:284` the write checks
  again under its lock, or the row never goes away; moving them costs nothing.

Switch on: all five. Done when: full checks pass with them on.

### 9b. No wildcard over a closed set
Tier: standard — 21 sites, but naming each case can show one nobody handled.

17 in `src` besides echo's one: `messaging/consumers.py` has 8, each over 60
fact types. There, narrow with `expect` as its neighbours do, or give the
consumer's facts a union of their own. 3 are in `scripts/markets.py` (D5).

Switch on: `no-wildcard-over-closed-set`, echo in `ignores`.
Done when: full checks pass with it on.

### 10. Structured tuples
Tier: light — 81 sites to records, by module; a codemod for the repeats.

45 in `src`, 20 in the tests without echo's 6, 16 in `scripts/markets.py`.
Several name a thing the design lacks a name for: `(Series, int)` from
`_take_number`, `transit: tuple[int, int]`, `not_offered`'s pairs.

Switch on: `no-structured-tuple`, echo in `ignores`.
Done when: full checks pass with it on.

### 11. Typed inbox failures
Tier: standard — D2 settles the shape; 7 places besides echo's 2.

As D2: payments 3, shipments 3, bank 1. A test per kind shows the delivery
fails with it, and that nothing was written.

Done when: no `UndecodableInbox` is raised with text alone.

### 12a. Named placeholders
Tier: light — a codemod over 63 sites, the same change in each.

44 in `src`, 19 in the tests. Removes: every `named-placeholders` entry but
echo's. Done when: full checks pass.

### 12b. Rows through one place
Tier: light — a codemod over 82 sites, all in tests.

A plain cursor's rows go through `postgresql_kit.rows`. Removes: every
`rows-through-one-place` entry but echo's. Done when: full checks pass.

### 13. Codes and ids with a type
Tier: standard — new `NewType`s in `mor.ids`, then what pyright shows.

- From the `typed-ids` list, 29 sites: `ApiKeyId` and an actor id
  (`audit.py`, `merchants/`), the public ids in `api_wire.py` and
  `buyer_html.py`, the sandbox's PSP and bank account forms, the seller's
  tax number, and the tests' plain ids.
  `psp/port.py:263` is a `PspLineId` already declared.
- Never listed, since no check knows them: the duty vendor's name
  (`duties/`, `quote/build.py`, `tax/`), a rate card's code and zone
  (`markets/`), an invoice series (`invoices/`), a goods category.
- A field of a fact changes only with that fact's next version
  (`messaging.md`): `PspEventReceivedV1.currency`, `QuoteRefusedV1.code`.
- A local ast-grep rule refuses `str` for the names above. The shared
  `typed-codes` knows only dialling codes, and these names are ours.

Removes: every `typed-ids` entry but the kept ones and echo's.
Done when: the local rule is on and full checks pass.

### 14. `scripts/markets.py` under the same checks
Tier: standard — 3,800 lines meet strict pyright for the first time.

As D5. The script already takes `conventions-core` by path in its own header.
Removes: the `no-assert-never-fallback` entry and `not_importable`
in `tests/test_module_state.py`.
Done when: pyright's `include` has `scripts` and full checks pass.

### 15. Module containers and CSS
Tier: standard — the accessibility test is new; the rest is mechanical.

- The 37 names in `KEPT` (`tests/test_module_state.py`) become `Final` with a
  read-only type, `MappingProxyType` for a dict. Echo's goes with 6c.
- The accessibility test of `web.md` (contrast, one `h1`, heading order, ids,
  names on controls); there is none.
- 48 `margin` lines in `static/css` become `gap`, save alignment.

Done when: `KEPT` is empty but for echo's, and the test runs on every page.

### 16. Plans that are plans
Tier: light — renames by codemod, and three plans' steps in the shared form.

As D4: nine `plan-*.md` become `design-*.md`. The three with open steps,
`plan-shipments.md` §1, `plan-replay.md` (After it) and
`plan-logistics-next.md`, get a `## Steps` section, so `handoff.py next`
finds their next step.

Switch on: `plan-steps-name-tier` (12). Done when: full checks pass.

### 17. Close out
Tier: standard — reading every list once more against Kept exemptions.

After 6c and `plan-row-order-complete.md`. Run `/audit`'s ledger; every
candidate is on and only kept exemptions are left, each with its reason
beside it in `pyproject.toml`. Report which candidates every project passes
and can graduate. Move what lasts to `AGENTS.md` and delete this plan.

Done when: the ledger shows nothing live and nothing unexplained.
