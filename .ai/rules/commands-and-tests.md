# Commands and tests

```
uv run python -m mor.db.migrate          # apply migrations/ to DATABASE_URL (default mor_dev)
uv run python -m mor.dev_vendors.migrate  # apply migrations_fake/ (schema fake_vendor); refused in prod
uv run python -m mor.messaging.worker    # the worker: runs due deliveries; outside prod watchfiles restarts it on a change under src/
uv run python -m mor.probe               # start a probe, exit 0 once the worker finished it
uv run python -m mor.web.serve           # the web app on SELF_URL (default 127.0.0.1:8741), fakes outside prod; uvicorn reloads it on a change under src/
uv run python -m mor.seed                # test setup: echo accounts per provider and mode, duty vendor accounts and a carrier account per routed carrier at the fake (the booking guards and tracking modes spread over them), a fake PSP account per wiring with a default route, the Sandbox Shop merchant and its key (server must run; load market data first, or it makes no duty or carrier accounts)
uv run python -m mor.markets.load        # show what docs/markets/ would change; --write loads it as a new set
uv run python -m mor.merchants           # create/list merchants; `key mer_…` prints a new API key once; `revoke <key id>`; `kyb mer_… approved` (or pending, suspended); `ship-from mer_… …` sets where its parcels leave from
uv run python -m mor.shipments rule-run  # what a changed tracking rule would change of the shipments there are; `--write --reason "…"` changes them, once every worker runs the new rule
uv run soak run                          # the nightly soak, now; `install` sets up its timer, `test-alert` checks Telegram; --seed <seed> --ref <commit> reruns one
npx tsc                                  # compile ts/ into static/js/ (after `npm install` once)
uv run pytest                            # starts the checkout's cluster, recreates mor_test on it, runs the suite; waits while another run in this checkout has it
uv run python -m tests.cluster           # start that cluster and print its version; `"$(pg_config --bindir)"/pg_ctl stop -D .pgtest` stops it
HYPOTHESIS_PROFILE=soak uv run pytest    # the long property and fuzz run
uv run pytest tests_browser              # the browser smoke suite: its own mor_smoke, server and worker on 8742
uv run python -m tests.messaging.fact_schemas  # record a new fact version's shape (never rewrites an existing one)
```

- The test setup (`docs/design-test-setup.md`) runs on this laptop for now:
  `ENVIRONMENT=test DATABASE_URL=postgresql:///mor_sandbox` for the server,
  worker, seed and probe, on `127.0.0.1:8741`.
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
- A state machine runs through `fuzz_check.replay.run_machine`, calls
  `fuzz_check.replay_postgresql.trace_state_async` after each step and after
  its drain, and is in a replay target of `deploy/soak.toml` (`docs/design-replay.md`).
- Every query of `src/mor`, of the tests a fuzzer runs and of the
  migrations' functions is proven to give its rows in one order, or
  refused: the conventions' `row_order` package, wired in by
  `tests/row_order/test_row_order.py` (what counts as proof in the
  package's `proof.py`). A
  refused query gets an `ORDER BY` that ends in a unique key; SQL the
  check cannot read (built at runtime, an f-string) is refused too. So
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
- The test cluster reports no deadlock of its own: a test that is not on the
  scheduler and deadlocks hangs.
- A fuzzer's clock starts at `tests.run_clock.RUN_START` and
  `check_moments` holds every time the run stores to it; a new column whose
  moment may lie outside the run (a deadline) is listed there.
- A state machine fuzzer lists its milestones and records its reach
  (`tests/flow/reach.py`); the soak fails a milestone reached by fewer than
  1 run in 200. Depth comes from structure (machines split by stage, a deep
  start, per-run fault plans, preconditioned rules), not from
  `hypothesis.target` (`docs/design-architecture.md` §10).
- A new page, or a new state of one, joins `tests/web/page_states.py`: the
  accessibility test reads each, and fails on a page route it did not open.
  A color a stylesheet newly pairs is listed in `pairs_of`
  (`tests/web/test_accessibility.py`), with the contrast it needs.
- Async tests: pytest functions are synchronous and run their async body
  with `asyncio.run`, one event loop per call; no pytest async plugin.
- The ledger refuses `UPDATE` and `DELETE` by trigger but not `TRUNCATE`
  (the suite truncates between tests). The prod database role must not be
  granted `TRUNCATE` on ledger tables: to be done in the deploy slice.
