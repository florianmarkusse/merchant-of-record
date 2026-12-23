# Replayable fuzzing

Every fuzzing run and every failure it finds can be run again exactly: the
serial fuzzers (layers 1 and 2) and the concurrent flow runs (layer 3),
from `uv run pytest` and from the nightly soak (`design-architecture.md` §10,
`design-test-setup.md` §5). The rules are `~/Desktop/conventions/fuzzing.md`
and `postgresql.md`, Parallel Runs; this is how they are met here.

## Where this stands

The serial part is built, its ids and tokens drawn too (the echo flow's are
not), and so is its check. The scheduler is built
in the conventions, and four runs are on it: two workers on the probe flow
(`tests/concurrent/test_probe_runs.py`), shipments with tracking
(`tests/concurrent/test_shipment_runs.py`), settlement with the bank
(`tests/concurrent/test_settlement_runs.py`) and payments
(`tests/concurrent/test_payment_runs.py`). So are the payment fuzzer's double
submit and the short races beside their flow's tests (`tests/races.py`).
Nothing is deployed; there is no server.

**Next: step 3, the order run.** It waits on nothing, and no decision is
open. Before starting, read the last soak (`~/.local/state/mor-soak/logs`): what
to look for in the first one on the current `main`, `shipment-runs` above all,
is in `plan-conventions.md`, Where this stands. No full soak has
run `settlement-runs` yet: 50 runs took 1.6 s each (23-Dec-2026), so its 500
should take about 14 of its 60 minutes, less than the estimate in
`deploy/soak.toml`. Look at its reach too, which has its floor from 500 runs on.
Nor has one run `payment-runs`: its rarest milestones, "a buyer answered a payment
that was over" and "the psp's news beat the create's answer", were reached by 3%
and 4% of 150 runs (23-Dec-2026). The serial fuzzers check since then that each
attempt moves once (`check_each_attempt_moves_once`): a failure of it in
`payment-flow`, `order-flow` or `settlement-flow` is a finding about the flow.

## Where replay falls short today

- The echo workers of `tests/flow/test_concurrent_workers.py` overlap in an
  order asyncio decides, until the echo flow goes (6c): its fake opens its own
  connections.

## Serial fuzzers

1. `addopts` has `--hypothesis-seed=0`; every profile `print_blob=True`,
   `deadline=None` and `HealthCheck.too_slow` suppressed.
2. The soak (`uv run soak run`, the shared `fuzz_check.soak_runner`)
   draws one seed per run, passes it after the fixed one, and writes it
   into each target's log and alert (`--seed` or `SOAK_SEED` reruns one).
   Each log opens with the seed, the commit, the budget and the Python
   and PostgreSQL server versions.
3. The alert for a failed test carries its errors and their
   `@reproduce_failure` lines, in the log's order, and says when there is
   none or that more did not fit (`uv run soak what-failed <log>`). On a
   state machine the line goes on the class.
4. Nothing is saved to or replayed from `.hypothesis/`: a forced seed turns
   Hypothesis's example database off. A failure comes back by its blob or
   its seed.

Checked with a bug planted in the probe flow and one in `allocate`, in a
soak with `SOAK_QUICK=1 SOAK_DRY_ALERT=1`: seed and blob in the alert,
the same failure and the same blob on a rerun of that seed, and the blob on
the machine's class fails the same way in one run.

### The replay check

The shared `fuzz_check.replay` and `fuzz_check.replay_postgresql`, and the
`replay_targets` in `deploy/soak.toml`: each flow fuzzer but echo's runs
twice on the soak's seed, and the two traces must be equal.

- **The trace** holds what Hypothesis prints at its debug verbosity (the
  draws, each step with its arguments, the invariants' names), so no rule
  writes a line of its own; its engine's summary of each example is left out,
  since that prints hashes and addresses. After each step and after the drain
  comes a line per table with rows: its count and a digest of its rows,
  sorted as text. A difference names the table, and the alert the last steps.
- **What differs between the runs**: `PYTHONHASHSEED`. Row order is not the
  check's job: the row-order check (`tests/row_order/`) proves the order of
  every query's rows and of every write's, so the runs plan their queries
  alike. Two runs with the same plans do not find a missing `ORDER BY` (with
  `find_candidates` planted without its own, 20 examples of the order fuzzer
  matched); that check refuses it.
- **Two runs that traced nothing compare equal**, so a target whose first
  trace is empty is broken. `tests/test_soak_targets.py` fails for a
  machine that is in no replay target or does not trace its state.
- Also planted and found: a random id, a wall-clock value in a text column, a
  set iterated unsorted.
- Not caught: module state, and what both runs share (tool versions).

## Parallel runs

The shared `fuzz_check.postgresql_scheduler`: one statement or fake call at
a time, in a drawn order. The conventions describe tasks, gate,
step, pause, pick and deadlocks. What is particular here:

- **Where the gate sits.** On the connection, not the cursor. A cursor
  subclass sees statements but not `COMMIT`, `ROLLBACK` or a transaction's
  `BEGIN`, which psycopg sends past it, and a commit is what wakes the
  tasks waiting on a lock. Every one of them goes through
  `AsyncConnection.wait` (probed on our psycopg, 30-Nov-2026: a cursor
  subclass saw the `execute` only, `wait` saw it, the commit and both ends
  of `transaction()`). So a test-only subclass overrides `wait`.
- **How a run gets it.** Whatever opens a connection takes the kit's
  `Connect` beside the clock: both `make_app`s, each handler and each fake.
  An entry point passes the plain one, a run the scheduler's
  (`tests/concurrent/run.py`, `new_run`), which for the fakes also sets their
  `search_path`. Echo's fake opens its own until it goes (6c), so no
  scheduled run may call it.
- **Tasks.** Up to eight workers, the driver and the monitor. A web request
  or a fake runs inside the task that called it (in-process HTTP), with its
  own connection; a task whose own two connections block each other is a
  deadlock and reported as one, which is why a fake commits before it pushes
  a webhook. A crashed worker's connection is closed and waited for inside
  its turn (`helpers.crash`).
- **Idle.** A worker with nothing to run, and the driver waiting for quiet,
  look again only after a commit that made a delivery or a move of the clock,
  as a worker that a NOTIFY wakes. When no task has anything to do, the one
  that waited longest looks.
- **Pick.** A task goes on for a drawn number of turns, then another is
  drawn. One that gives way inside a transaction, or at the turn between a
  vendor's answer and our code reading it, stands aside for a drawn number of
  steps, so that others commit between its read and its write. Each run draws
  its pace first (workers, and the longest of each: `Pace`), so runs differ in
  kind. The monitor's snapshot is of one moment, so nothing goes in between.
- **Draws.** The shipment run draws its seed and nothing else. The wiring, the
  driver's actions and what each picks, the turns and the ids come from it, each
  task's ids from a stream of its own, so a switch does not change another
  task's. A failure names the seed, `_one_run(seed)` is that run again, and an
  `@example(seed=...)` pins it. Nothing shrinks. The probe run is short and
  draws each turn, so there a failure shrinks.
- **The test cluster** reports no deadlock itself
  (`scheduler_reports_deadlocks`, `tests/cluster.py`): one in a test off the
  scheduler hangs instead of failing. A second run, the browser suite and
  `python -m tests.cluster` leave another run's paused backend paused (tried
  22-Dec-2026), but `DROP DATABASE` waits for every backend of the cluster: the
  browser suite stands still until the pause ends, and for one a crashed run
  left, until the next `uv run pytest` resumes it.

**Checks.** `test_a_shipment_run_replays_the_same_steps_twice` runs two
seeds twice each. Planted in a copy of the tree (23-Dec-2026):

- The effect's advisory lock dropped: found in the first two runs.
- `carrier_event_unmatched` routed to nothing: found by 12 of 411 seeds, so
  the soak's 500 runs find it and the 20 of `uv run pytest` about every second
  time. It needs the decoder to stand between its read and its commit while the
  booking commits and is matched. Eight of those seeds were run twice more, on
  another database: the same steps and the same failure each time. The race
  itself is pinned in `tests/shipments/test_carrier_inbox.py`.
- 300 runs of the code as it is found nothing.
- The session's lock dropped: the payment fuzzer finds it on seeds 1 to 6 at 30
  examples each, but not on seed 0, the one `uv run pytest` uses. There
  `test_a_double_pay_makes_one_attempt` finds it.

For the settlement run (planted 23-Dec-2026, each finding from the scheduler or
a raise in a worker):

- Two locks in opposite order. A line locked before its attempt: a deadlock in
  3 of 140 seeds, so the soak finds it and `uv run pytest` seldom does. A payout
  locked before its bank account: a deadlock in 3 of 40. Five of those seeds
  were run twice: the same steps and the same deadlock each time.
- The bank account's lock dropped: a second match of one payout, in 14 of 40.
- The attempt's lock dropped from `settlement_line_book`: not found in 140
  seeds. Whether the locks on its lines make up for it is not known.
- 210 runs of the code as it is found nothing.

For the payment run (planted 23-Dec-2026, 40 seeds each):

- The attempt's lock dropped (`lock_attempt`): 21. A cancel that trusts the state
  it read before the lock: 14. Both only since `check_each_attempt_moves_once`:
  before it neither was found, as the order's unique key hides a second capture.
- The session's lock dropped (`lock_session`): 27, and none before a buyer pressed
  in two tabs at once, as the driver alone is never two requests.
- An earlier attempt's end not told from the newest's (`end_payment`): 23. The
  effect's advisory lock dropped: all 40. Both before those two changes.
- An attempt and its session locked in opposite orders: a deadlock in 2.
- Two seeds of each but the third line's were run twice: the same steps and the
  same failure each time.
- 190 runs of the code as it is found nothing.

## Costs

- A run is slower: statements no longer overlap. One at a time with real
  lock waits still gives every interleaving of whole statements; what it
  gives up is two statements inside the server at once, such as a race
  within one unique index, which is PostgreSQL's to get right.
- The risk is the quiet check. If it misjudges, a replay takes another
  step, and that fails as a divergence.

Rejected: a proxy speaking PostgreSQL's wire protocol, which needs no
gated class but a protocol implementation and a look into the event loop's
ready queue to know when the process is idle; and rerunning a seed until
it fails again, which neither replays nor shrinks.

## Steps

What is left: the flow runs that are not on the scheduler yet, in the order of
`README.md`.

### 1. Settlement with the bank
Tier: heavy — a concurrent run with a planted bug the scheduler must find.

Built in `tests/concurrent/test_settlement_runs.py`.

Done.

### 2. Payment
Tier: standard — the settlement run's pattern; escalate if a run finds a bug
the pattern did not expect.

Built in `tests/concurrent/test_payment_runs.py`.

Done.

### 3. Order
Tier: standard — as step 2.

With a soak target of its own. The payment run already takes payments up to the
invoice, with the same consumers crashed and met again, so first say what this run
adds: start as the serial machine does (`tests/flow/test_order_flow_fuzz.py`),
every payment approved, and make many orders and invoices due at once, over one
invoice series. Its drained check (each session completed with one order and one
invoice, or its attempt with a person) is that machine's own. Locks to plant
against: the invoice series' and the order's (`lock_order`).

What the settlement and payment runs taught:

- The actions drivers share are in `tests/concurrent/actions.py`.
- First print what each driver action sees. A flow whose work is one chain of
  calls stands aside at each answer, and a driver that never waits is through
  its actions before anything happened: it waits for news (`idle`) in between.
- A race of two deliveries needs both due at once. `run_all_but` holds back
  their consumers at the start; without it the line and attempt plant was not
  found in 160 seeds.
- A model kept by the driver is behind the database until the request is
  answered, as closing a connection is a turn: the monitor allows for what is
  being sent.
- Plant a dropped lock before trusting a green run. If it is not found, ask first
  whether a rule would see the damage (a unique key or `ON CONFLICT` may hide it),
  then whether two tasks ever want that lock at once.
- Two requests of people at once are tasks of their own, spawned through
  `scheduler.tasks` (`_press_in_two_tabs`).
- What must happen while a vendor's answer is on its way waits with `idle`, and the
  run counts that answer as news (`_told`): looking every turn missed it.
- A sweep of seeds beside each other: `pytest -n` with at most six workers on one
  cluster, whose 100 connections ten used up; a planted bug in a copy of the tree,
  which has a cluster of its own.
