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

Step 1 is done and on the conventions' `main`.

**Next: step 2.** It waits on nothing. It adds rules to
`~/Desktop/conventions`, so it runs in a session started there, which also
puts D2 to the user. Steps 2 to 5c
come before 6b step 3, so that 6b is written under the rules; the rest runs
beside the slices. Two decisions are open: D2 blocks step 11, D4 step 16.

The last soak (22-Dec-2026, on `16e20e9`) passed every target and every
replay target. Closest to its guard: `settlement-flow`, 48 of 60 minutes;
steps 4 and 5b add work to flows, so they time it again.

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
- The echo flow (`src/mor/echo/`, `src/mor/fakes/echo.py`, its tests) goes
  into every such list and is not converted: 6c removes it, and its entries
  with it. It has to pass the suite throughout.
- Every check is tried by planting what it must catch, in a copy of the
  tree outside the repo. The copy makes a test cluster of its own, to stop
  afterwards; a long run's copy goes on disk (`~/.cache`), not in `/tmp`.
- The ledger shows five findings a rule, in an order that changes from run to
  run, so compare counts and not the lines shown. The rest come from `ast-grep scan
  --config ~/Desktop/conventions/ast-grep/candidates/sgconfig.yml src tests
  tests_browser scripts`, which leaves out no entry point and no `ignores`.
- Reach is compared over three seeds or more (`--hypothesis-seed`), old tree
  beside new: one more draw shifts a seed's whole stream.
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

D2. How does an undecodable inbox row fail? `UndecodableInbox` carries only
text. The shared rule allows a raise to one net around an independent item if
it is a typed record with a closed set of kinds. Recommendation: keep the
raise, which also rolls back, and give it a kind (a `StrEnum`) and the inbox
id. The alternative, returning the failure, needs each of the 9 places to
decode before its first write. No other project has this case; the shared
`messaging_kit.postgresql.open_delivery` raises on a fact it cannot decode, but
with text alone, which the same rule refuses. Open.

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
Tier: standard — two ast-grep candidates with labelled examples.
Repo: `~/Desktop/conventions`

- `subprocess-through-asyncio`: no `subprocess.run`, `Popen` or `check_*` in
  `src/`. `markets/load.py:39` and `:45` run git inside `async _main`. No
  other project has one in `src/`.
- `isoformat-only-in-dates` (`metadata: tightens: strftime-only-in-dates`):
  8 sites here, 15 in profile-manager, none in the other three.

Not checkable, and why: whether a "no fuzzer needed" reason is true (step 4),
whether an exception's fields say enough (step 11), and an outside call made
through a helper while a transaction is open (step 5b; the scheduler shows
it as a turn taken while a lock is held).

Put D2 to the user in the same session: the shared `messaging_kit` has the
same question (`open_delivery` raises a `ValueError` with text alone, in
`postgresql.py` and `postgresql_sync.py`), so one answer serves both. The fix
there changes a shared package: put it in `docs/backlog.md`, not in this step.

A session there cannot edit this repo. Its commit message carries D2's answer;
step 3's session reads it, writes it under Decisions and marks this step done.

Done when: both candidates are on `main` there, the audit passes and D2 is
answered or left open by the user.

### 3. Rules that pass, or nearly
Tier: light — at most 7 sites a rule, each with a shared helper to call.

- 0 findings: `no-any-annotation`, `one-database-connect`,
  `rows-converted-in-persistence`. The last needs `schema=` in
  `tests/test_typed_checks.py`, from
  `schema_check.postgresql.closed_columns_async` on the migrated database
  (recruitment's test is the example). It was measured on the `public`
  schema, so plant a closed column read as `str` to see it work here.
- `typed-codes` (3): a `DialCode` in `mor.ids` for `checkout/addresses.py`
  and `merchants/ship_from.py`.
- `one-json-reader` (1): `tests/api/test_merchant_api.py:177`.
- `fromisoformat-only-in-dates` (7) and `isoformat-only-in-dates` (8, of
  which 1 is echo's): `mor.dates` repeats `conventions_core.dates`
  (`format_moment` is `nato_minute`, `format_day` `nato_date`,
  `format_instant` `rfc3339_seconds`). Call the shared ones, and
  `parse_iso_day` and `iso_day` for days. `parse_instant` stays: it refuses
  a time without an offset, which the shared one reads as UTC.
  `conventions-core` becomes a prod dependency.
- `subprocess-through-asyncio` (2): `git_version` awaits
  `asyncio.create_subprocess_exec`.
- The `noqa: DTZ001` in `tests/ledger/test_entry.py` goes:
  `NOW.replace(tzinfo=None)` is the same naive input.

Switch on: the eight rules above. Removes: that `inline-suppression` entry.
Done when: full checks pass with them on.

### 4. A person's bank link is fuzzed
Tier: heavy — a money flow, and a new action in a fuzzer near its guard.

`staff_bank.link_entry` is excused from fuzzing as "staff/merchant CRUD
action", but `bank.matching.link` books a journal entry (`_book_match` calls
`record_entry`). Only `tests/bank/test_bank.py` covers it.

- `test_settlement_flow_fuzz.py` gains the action: a person links a drawn
  unmatched credit to a drawn unmatched payout, also twice, and beside the
  rule's own match. The model says which pairs may be linked; after the
  drain, no entry or payout is matched twice and suspense adds up.
- `FLOW_CALLS` in `tests/test_coverage_ledger.py` gains `record_entry`, so
  every function that books is fuzzed or says why not.
- Give the other five `STAFF_CRUD` entries a reason each: what they write
  and which constraint makes a second one harmless.

Done when: a planted double match is found within the nightly budget, and
`settlement-flow` is timed again.

### 5a. One run on the shared scheduler
Tier: standard — it uses a built package.

Two of our tasks run on `fuzz_check.postgresql_scheduler`, on
`tests/cluster.py`'s database (`plan-replay.md`, Parallel runs).

Done when: the run replays the same steps twice.

### 5b. The shipment run on the scheduler
Tier: heavy — the deadlock detector, a fake that holds a lock, fuzzer checks.

- First, the fake PSP: `_record_event` and `handle_redeliver` in
  `fakes/psp.py` push the webhook inside their transaction, an outside call
  under a row lock. It commits first, as the fake carrier does.
- `tests/concurrent/run.py` moves onto the scheduler: eight workers, a driver
  and a monitor reading one `REPEATABLE READ` snapshot. A web request or a
  fake runs inside the task that called it, on its own connection. A crashed
  worker's connection is closed, and its backend waited for, inside its turn.
  An idle wait is a gated turn that does nothing. `CONCURRENT_SEED` and the
  stretched writes go.
- `ensure_cluster` sets `scheduler_reports_deadlocks=True`. A running cluster
  keeps its old options: stop it once in each checkout
  (`pg_ctl stop -D .pgtest`). `pg-test-advisory-lock` wants a test that
  imports the scheduler first.
- Planted once it can pause a backend: a second run, the browser suite and
  `python -m tests.cluster`, each started meanwhile, leave it paused.

Removes: `one-random-source` for the two concurrent files.
Done when: the bugs planted in `plan-replay.md`, Checks, are found and
replayed, and the soak budget is measured again.

### 5c. The other races
Tier: standard — 5b's pattern; escalate if one needs the scheduler changed.

11 places in 8 test files besides `run.py` (`one-task-at-a-time`), the
payment fuzzer's double submit among them. Each goes onto the scheduler or
becomes a two-connection test that waits on `pg_blocking_pids`, as
`tests/db/test_newest.py` does. The fixed sleeps in `test_wake.py` and
`test_quote_concurrency.py` become waits on a condition here too.

Switch on: `waits-through-tasks` (1, `tests/concurrent/run.py:47`).
Removes: every `one-task-at-a-time` entry the scheduler does not need.
Done when: full checks pass with it on.

### 6a. HTML through `html-builder`: the pattern
Tier: heavy — a shared package, and the first step of a conversion.

About 1,060 `htpy` calls in 15 files under `src/`, and 473 in
`scripts/markets.py`. See what `htpy` gives these pages that `html-builder`
lacks; a gap is closed in `html-builder`. Take it as an editable path while
nothing is deployed, and convert `web/qr.py` and `web/staff_layout.py`.

Switch on: `html-response-takes-html-markup` (26), the files left in
`ignores`.
Done when: both files are converted and the browser suite passes.

### 6b. HTML: the staff pages
Tier: light — 6a's pattern, about 740 calls; a codemod where shapes repeat.

`staff_*.py` and `sandbox.py`. Split again if a session cannot hold them.

Done when: none of them imports `htpy`.

### 6d. HTML: buyer pages, invoice, fakes, the markets script
Tier: light — 6a's pattern, about 295 calls, and 473 in the script.

With the last import, `htpy` leaves `pyproject.toml`, and the conventions'
allowed list once no other project uses it.

Done when: no file imports `htpy` and the invoice PDF looks the same.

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
- `sleep-only-at-entry-points` (11): `fakes/hang.py` takes its sleeper from
  `serve.py`; the tests wait on a condition. What 5b and 5c left is here.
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

As D5. Removes: the `no-assert-never-fallback` entry and `not_importable`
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
