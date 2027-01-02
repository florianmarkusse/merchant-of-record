# Commands and tests

## Reading code

Reading fills a session before its first edit. For a file over 20,000 characters, run
`ast-grep outline <file>` or `rg -n` for the names first, then read the functions needed; read
one whole only to change most of it. A plan step names the files and functions it touches.

## Commands

```
uv run python -m mor.db.migrate          # apply migrations/ to DATABASE_URL (default mor_dev)
uv run python -m mor.dev_vendors.migrate  # apply migrations_fake/ (schema fake_vendor); refused in prod
uv run python -m mor.messaging.worker    # the worker: runs due deliveries; outside prod watchfiles restarts it on a change under src/
uv run python -m mor.probe               # start a probe, exit 0 once the worker finished it
uv run python -m mor.web.serve           # the web app on SELF_URL (default 127.0.0.1:8741), fakes outside prod; uvicorn reloads it on a change under src/
uv run python -m mor.seed                # test setup: duty vendor accounts and a carrier account per routed carrier at the fake (the booking guards and tracking modes spread over them), a fake PSP account per wiring with a default route, the Sandbox Shop merchant, its products and its key, our example storefront (`http://example.localhost:8741`), our app at the fake shop platform per way it gives tokens, what paying a merchant in VND and USD takes with a fake payout rail each (server must run; load market data first, or it makes no duty or carrier accounts)
uv run python -m mor.markets.load        # show what docs/markets/ would change; --write loads it as a new set
uv run python -m mor.merchants           # create/list merchants; `key mer_…` prints a new API key once; `revoke <key id>`; `kyb mer_… approved` (or pending, suspended; `/staff/merchants` approves too, with the names and address); `ship-from mer_… …` sets where its parcels leave from; `shop-link mer_… <app> <shop>` says whose a shop is before it installs our app
uv run python -m mor.shops               # our app at a real shop platform: `add-shopify <name> <client id> [--mode refresh_token|signed_key]` registers it (secret from SHOPIFY_CLIENT_SECRET; default `refresh_token` for custom apps, `signed_key` makes its signing key); `show <name>` prints its addresses, egress IPs (`EGRESS_IPS`) and public key
uv run python -m mor.shops add-bigcommerce <name>  # register a polling app, then connect-bigcommerce <name> <merchant id> <store hash> with BIGCOMMERCE_ACCESS_TOKEN (also rotates it)
uv run python -m mor.shops add-woocommerce <name>  # the same, then connect-woocommerce <name> <merchant id> <domain> with WOOCOMMERCE_CONSUMER_KEY and WOOCOMMERCE_CONSUMER_SECRET
uv run python -m mor.shops copies <name> <shop domain> ours_alone|once_confirmed|once_taken  # keep our orders in that shop too, with SHOP_WRITE_KEY or the key we hold, and book the label once the merchant confirmed or once the shop took the goods, as the merchant's own page does (only the fake's shops take any yet); `copy <order id>` shows an order's copies, `copy <order id> look|make` asks again for one left open
uv run scripts/shop_gateway.py           # what of the local server a tunnel may show, on 127.0.0.1:8750: a tunnel points here, never at 8741
uv run python -m mor.shipments rule-run  # what a changed tracking rule would change of the shipments there are; `--write --reason "…"` changes them, once every worker runs the new rule
uv run soak run                          # the nightly soak, now; `install` sets up its timer, `test-alert` checks Telegram; --seed <seed> --ref <commit> reruns one
npx tsc                                  # compile ts/ into static/js/ (after `npm install` once)
uv run pytest                            # starts the checkout's cluster and stops it after, recreates mor_test on it, runs the suite; waits while another run in this checkout has it
uv run python -m tests.cluster           # print that cluster's version, starting it for the call if no run has it
HYPOTHESIS_PROFILE=soak uv run pytest    # the long property and fuzz run
uv run pytest tests_browser              # the browser smoke suite: its own mor_smoke, server and worker on 8742
uv run python -m tests.messaging.fact_schemas  # record a new fact version's shape (never rewrites an existing one)
```

- The test setup (`docs/design-test-setup.md`) runs on this laptop for now:
  `ENVIRONMENT=test DATABASE_URL=postgresql:///mor_sandbox uv run --env-file .env.sandbox
  python -m …` for the server, worker, seed, probe and migrations, on `127.0.0.1:8741`.
  The file holds `SECRET_KEYS`; §2 there says how it is made.
- Tests: `tests/conftest.py` takes the run lock and recreates `mor_test` on
  the checkout's cluster once per session with the real migrations, and
  empties every table before each test that asks for `database_url`. Tests
  commit for real, so commit-time triggers (the ledger balance check) run as
  in prod. The row-order check applies the migrations to a throwaway
  `mor_test_migrations`.
- Databases are `builtin` `C.UTF-8`, and the migration runner refuses any
  other. A list a person reads sorted by a name orders by it `COLLATE
  "und-x-icu"`.
- A new property test or fuzzer joins a target in `deploy/soak.toml` in the
  same change, with a budget from a timed run; `tests/test_soak_targets.py`
  fails until it does.
- A state machine runs through `fuzz_check.replay.run_rounds`, or `run_machine`
  when it has no milestones; after each step and after its drain it calls
  `trace_state`; it is in a replay target of `deploy/soak.toml`
  (`docs/design-replay.md`).
- A test runs deliveries through `tests/helpers.py`: `deliver` for one, `due_of`
  to pick, `run_only` and `run_all_but` until nothing of them is due. A delivery
  that fails, fails the test.
- A `read_…` for an id of ours raises when it names nothing. For an id from outside
  (a page, a webhook, a CLI) a `find_…` beside it returns None.
- Every query of `src/mor`, of the tests a fuzzer runs, of the migrations
  and of the migrated test database's functions and views (the
  `test_support` ones too) is proven to give its rows in one order, or
  refused, with no file exempt: the conventions' `row_order` package, wired in by
  `tests/row_order/test_row_order.py` (what counts as proof in the
  package's `proof.py`). A
  refused query gets an `ORDER BY` that ends in a unique key; SQL the
  check cannot read (built at runtime, an f-string) is refused too; a view
  built that way is named in `Code.builds_views` and proven in the
  database. So
  is the order of writes: a lock that may take several rows sorts them
  without ties; an `UPDATE` or `DELETE` of several rows joins them by a
  unique key to a `WITH` query that locks them `FOR UPDATE`, sorted
  (`tests.helpers.carrier_faults_off`); a write of several draws nothing
  from a sequence; and a trigger for each row only checks and raises. A
  change to the prover is made in the conventions, with its case in their
  `tests/test_proof.py`.
- A test's example budget is `tests.budget.examples(hypothesis_profile, n)`,
  the fixture from `tests/conftest.py`: no test reads the environment. A
  thread started in a test fails it (`fuzz_check.thread_audit`).
- A flow with a layer 2 machine that moves money or calls a vendor also
  gets a concurrent run in `tests/concurrent/` and its soak target
  (`docs/design-architecture.md` §10, layer 3), on the shared scheduler:
  `tests/concurrent/run.py` holds what they share. Whatever opens a
  connection takes the kit's `Connect` beside the clock, so that a run can
  hand in its scheduler's.
- Two steps at once in a test of their own go through `tests/races.py`:
  `run_race` (the scheduler) for steps that open connections, `second_waits`
  for steps that take one.
- A run killed halfway can leave a backend paused in a worker's database
  (`mor_test_gw8`, state `T` in `ps`). The next start removes that cluster,
  unless another run holds it: then a single run hangs on `DROP DATABASE`, as it
  resumes only its own database's. `kill -CONT` that backend, once
  its parent is this checkout's cluster (`postmaster.pid` in the folder `SHOW
  data_directory` names).
- The test cluster reports no deadlock of its own: a test that is not on the
  scheduler and deadlocks hangs.
- A fuzzer's clock starts at `tests.run_clock.RUN_START` and
  `check_moments` holds every time the run stores to it; a new column whose
  moment may lie outside the run (a deadline) is listed there.
- A change to a flow a fuzzer covers is checked by the full checks, then by
  that flow's fuzzers on a bigger budget, which find wrong premises its own
  tests do not. For shipments, `HYPOTHESIS_PROFILE=soak` with
  `SOAK_EXAMPLES=130` for `shipment-flow` and 40 for `shipment-runs` (5 to 7
  minutes each on a busy machine); for carrier invoices, 130 for
  `carrier-invoice-flow` and 60 for `carrier-invoice-runs` (about 2 minutes each);
  for refunds, 130 for `refund-flow` and 60 for `refund-runs` (about 3 minutes each);
  for connecting shops, 150 for `connecting-flow` (about 5 minutes); for a shop's
  products and orders, 150 for `catalog-flow`, 60 for `shop-runs` and 100 for
  `confirming-runs` (3 to 5 minutes each);
  for signing in, 300 for `sign-in-flow` (about 2 minutes);
  for merchants' own addresses, 150 for `merchant-host-flow` (about 2 minutes);
  for returns, 130 for `return-flow` and 60 for `return-runs` (3 to 7 minutes each);
  for disputes, 130 for `dispute-flow` and 60 for `dispute-runs` (4 to 6 minutes each);
  for payouts, 130 for `payout-flow` and 100 for `payout-runs` (4 to 6 minutes each).
- Fuzzer runs side by side need a copy of the tree each, with `PYTHONPATH` on
  it, as one checkout's runs wait for each other, and a `--hypothesis-seed`
  each, as `pyproject.toml` pins it to 0 and two runs would draw the same
  examples.
- A new fuzzer check is tried on planted bugs, one per copy of the tree and
  without shrinking, before it is trusted: a passing run says nothing of a
  check whose case hardly ever comes up. One that misses its bug gets a sharper
  check, or a rule or a pinned race that walks to the case
  (`a_polled_label_booked_is_met_again`, `tests/shipments/test_polling.py`).
- A regression test is run on the old code too, and has to fail there on its
  assertion.
- A migration's backfill is tried on the rows a test leaves in the checkout's
  `mor_test`, which lasts only while a process is inside
  `tests.cluster.running()`, so hold one open before that test runs: in one transaction, undo the migration, run its file, compare
  with what the code wrote, roll back.
- `uv run ruff format`, then `agent_hook.py ruff`, `scan` and `project-shape`
  go before the full checks, which stop at the first finding, before pytest.
  Run `python3 ~/Desktop/conventions/hooks/agent_hook.py structural-tests`
  before the full checks for early feedback. The full checks reuse that
  pass on unchanged inputs and run the remaining tests separately.
  The full checks run pytest in parallel (8 minutes on a busy machine, against
  over 15 for a plain `uv run pytest`). They leave out the browser suite, which
  can run beside them, as it has its own database.
- `drain` (`tests/payments/support.py`) fails the test when a delivery fails, unless
  the test is about that (`may_fail=True`). It moves the clock on by 2 minutes, so a
  test reads `setup.clock[0]` again after it. On an account that polls it runs on past the
  30 minutes a buyer has to pay: `drain_all_but_invoices` stays at its moment. The worker's batch shares one
  `now`, so rows it writes tie on their time and an order by it needs more than
  that.
- A function that sends facts is listed in `tests/test_coverage_ledger.py`. A
  fuzzer's query that joins several tables orders by a unique key of each
  (`tests/row_order/test_row_order.py`).
- A state machine fuzzer lists its milestones and records its reach
  (`tests/flow/reach.py`), and runs in rounds (`fuzz_check.rounds`): the soak
  adds rounds until every milestone was reached 100 times or `most_examples`
  have run, and fails any milestone still short. Depth comes from structure (machines split by stage, a deep
  start, per-run fault plans, preconditioned rules), not from
  `hypothesis.target` (`docs/design-architecture.md` §10). Reach is in
  `.hypothesis/reach/`; judge a rare milestone on over 100 runs. A new rule can
  thin one out: compare its reach with `main`'s on the same seeds, over 300 runs
  each (100 s with 8 copies of `shipment-flow` side by side).
- In a concurrent run, a task that waits at `gate` uses up its turns while the others
  stand aside in their transactions; one that waits at `idle` (`tests/concurrent/run.py`)
  goes on only after a commit. A change to `connect()`, the scheduler or the statements
  of an action moves who wins a race, so compare the reach too, not only the time.
- An action or check that reads in several statements, beside others that run, does so in
  one snapshot or under the lock that keeps its rows: else a row goes between two of them
  (`left_now`, `tests/flow/taking_checks.py`).
- A concurrent run that starts at a scene has the two that must meet due at once, and
  each scene is a milestone: a race found only by chance goes unseen for many runs, and
  so does its dropped lock. The start takes last the payment that leaves something due,
  as taking another runs whatever is due.
- The fake PSP cuts no settlement under `SMALLEST_PAYOUT_MINOR`, so a test that refunds
  or disputes much needs other payments beside it (`other_payments` in
  `tests/disputes/support.py`).
- What fuzzers share for refunds, returns and disputes is in `tests/flow/`, an
  `_actions.py` and a `_checks.py` each. A person's form carries the number the page
  showed (`seen`, `number`), stale at times.
- A new page, or a new state of one, joins `tests/web/page_states.py`: the
  accessibility test reads each, and fails on a page route it did not open.
  A color a stylesheet newly pairs is listed in `pairs_of`
  (`tests/web/test_accessibility.py`), with the contrast it needs.
- Async tests: pytest functions are synchronous and run their async body
  with `asyncio.run`, one event loop per call; no pytest async plugin.
- The ledger refuses `UPDATE` and `DELETE` by trigger but not `TRUNCATE`
  (the suite truncates between tests). The prod database role must not be
  granted `TRUNCATE` on ledger tables: to be done in the deploy slice.

## Browser sign-in

- For our local pages, start the seeded test server from this checkout on
  `127.0.0.1:8741` with `mor_sandbox` and the main checkout's `.env.sandbox`
  (see `docs/design-test-setup.md`). Confirm it bound before using it. The
  server must use offline email previews. Run
  `uv run python -m scripts.local_sign_in staff` or replace `staff` with
  `merchant` for Sandbox Shop. The command creates synthetic people and
  signs in through Playwright. It prints the path to the saved storage state
  in `$CONVENTIONS_SESSION_DISK`.
- To continue in Playwright MCP, open a tab in a new isolated context, then
  use `browser_run_code_unsafe` with this function and the printed state path.
  Keep the state file in the session folder and pass its path without reading
  its cookies into chat.
  ```js
  async (page) => {
    await page.context().setStorageState("/absolute/path/to/state.json")
    await page.goto("http://127.0.0.1:8741/staff/merchants")
  }
  ```
  For the merchant state, navigate to `http://127.0.0.1:8741/merchant`.
- Use the owner's Chrome for real shop platform admins so the owner can
  handle their passwords and passkeys. At the start of the step, open every
  site it needs and ask once for all missing sign-ins and a visible Chrome
  window. The local fake shop admins can be opened in Playwright.

## Trying a change

What a change to one of these takes, beyond the full checks:

- The full checks pass for the tree they ran on: edit nothing, docs included,
  until they end.
- A check is tried by planting what it must catch, in a copy of the tree
  outside the repo, which makes a test cluster of its own; a
  long run's copy goes in `~/.cache`, not in `/tmp`. Some file names have spaces
  (`git ls-files -z -co --exclude-standard | xargs -0 cp --parents -t <copy>`).
  Check that the run is in the copy. Copy `.pytest_cache/d/typed-checks` too:
  warm, the typed checks take half a minute. An ast-grep rule needs only the
  files, `pyproject.toml`, `ast-grep/` and `sgconfig.yml`, and `agent_hook.py
  scan src tests` run in the copy.
- The typed checks run by hand in seconds: call `typed_checks.scan.findings` as
  `tests/test_typed_checks.py` does, on `tests.cluster.url(TEST_DB)`, inside
  `tests.cluster.running()`, on a database migrated in the same block: the
  cluster's data goes when its last user leaves. The test itself shows only its first finding.
  pyright does not see an id widened to `str`, so run them after a new `NewType`.
- `scripts/markets.py` has no tests. It is checked against the old one (`git show
  <commit>:scripts/markets.py`, in a scratch folder's `scripts/` with a copy of
  `docs/markets/` beside it): `build` of both on one UTC day, the page compared
  with `cmp` and the workbook cell by cell, then `check` of both on CSVs with a
  planted error of each kind the change touches.
- For a stylesheet or markup change, look at every state of each affected route:
  `uv run python -m scripts.screenshots '/c/{session_id}' --output "$TMPDIR/checkout" --against HEAD`.
  Omit `--against` for current styles only. Add a state name after the route
  (for example `'card form'`) to capture just that state. Use the route pattern
  as written in the route table. Playwright captures the synthetic, server-rendered
  pages at 390 and 1200 pixels in light and dark modes, with JavaScript disabled.
  For `'/o/{token}/invoice'` the command also writes PDFs with 1 and 100 item lines
  under the same output directory. Both versions use the current HTML.
- `deploy/soak.toml` is tried on the commit, beside the real soak:
  `XDG_STATE_HOME=<scratch> SOAK_QUICK=1 SOAK_DRY_ALERT=1 uv run soak run
  --ref <commit>` (15 minutes), then its worktree removed.
- For one fuzzer use `uv run fuzz-trial TEST --seed N --examples N` from the
  project root. Give the file and test name (`tests/…py::test_…`). Repeat
  `--seed` for more pairs. Each copy runs the replay profile without shrinking.
  `--plant FILE OLD NEW` changes one exact match in a separate copy. Only a
  passing control and an assertion in the planted test count as caught. A
  timeout (`--timeout` in seconds, default 600) says nothing.
  `--against main` compares each milestone on the same seeds, before and after,
  in each clean run's `comparison.txt`. The command prints the folder that
  holds the logs until the session ends.
- A fuzzer that misses a planted bug is first asked whether its runs reach the
  state the bug needs: a double match needs two payouts open at once, which
  the start of the run has to make. How often it finds one is counted in distinct
  seeds, through the test itself, as Hypothesis repeats some.
- A change to the test setup, the cluster or a fuzzer is timed before it is
  kept, the one part alone.
- That a change leaves the fuzzers' draws alone is shown on a copy of the tree from
  before and one from after, each with its own cluster and `PYTHONPATH`: for a state
  machine the trace (`HYPOTHESIS_PROFILE=replay SOAK_EXAMPLES=60 REPLAY_TRACE=<file>`, a
  fixed `PYTHONHASHSEED`), with `cmp`; for a concurrent run a hash of the steps of
  `_one_run` on a few seeds. Those steps hold the SQL text, so a reworded query can
  change the hash and not the draws.
