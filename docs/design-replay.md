# Replayable fuzzing

Every fuzzing run and every failure it finds can be run again exactly: the
serial fuzzers (layers 1 and 2) and the concurrent flow runs (layer 3),
from `uv run pytest` and from the nightly soak (`design-architecture.md` §10,
`design-test-setup.md` §5). The rules are `~/Desktop/conventions/fuzzing.md`
and `postgresql.md`, Parallel Runs; this is how they are met here.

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

The shared `fuzz_check.replay` and `postgresql_test_kit.digest`, and the
`replay_targets` in `deploy/soak.toml`: each flow fuzzer runs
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
  `search_path`.
- **Tasks.** The shared `fuzz_check.parallel_run`, with the roles in
  `tests/concurrent/run.py`: a driver that leads, three, five or eight workers and
  the monitor, which looks once more when the run is over. A web request
  or a fake runs inside the task that called it (in-process HTTP), with its
  own connection; a task whose own two connections block each other is a
  deadlock and reported as one, which is why a fake commits before it pushes
  a webhook. A crashed worker's connection is closed and waited for inside
  its turn (`helpers.crash`).
- **Idle.** A worker with nothing to run, and the driver waiting for quiet,
  look again only after a commit that made a delivery or a move of the clock,
  as a worker that a NOTIFY wakes. When no task has anything to do, the one
  that waited longest looks.
- **Pick.** The shared `fuzz_check.turns`. What this project gives it is in
  `tests/concurrent/run.py`: the paces each run draws from (`PACES`), the idle
  gate, a vendor's answer as the gate at which a task stands aside, and the
  monitor as an observer. `turns.tell_news` says that an idle task may find
  something.
- **Draws.** The shipment run draws its seed and nothing else. The wiring, the
  driver's actions and what each picks, the turns and the ids come from it, each
  task's ids from a stream of its own, so a switch does not change another
  task's. A failure names the seed, `_one_run(seed)` is that run again, and
  `pinned` of `run_seeds` keeps it. Nothing shrinks. The probe run is short and
  draws each turn, so there a failure shrinks; it draws each example by itself
  (`fuzz_check.independent`).
- **The test cluster** reports no deadlock itself
  (`scheduler_reports_deadlocks`, `tests/cluster.py`): one in a test off the
  scheduler hangs instead of failing. A second run, the browser suite and
  `python -m tests.cluster` leave another run's paused backend paused (tried
  22-Dec-2026), but `DROP DATABASE` waits for every backend of the cluster: the
  browser suite stands still until the pause ends. One a crashed run left goes
  with its cluster at the next start, unless another run holds the cluster: then
  until the next `uv run pytest` resumes it.

**Checks.** `test_a_shipment_run_replays_the_same_steps_twice` runs two
seeds twice each. Planted in a copy of the tree (23-Dec-2026):

- The effect's advisory lock dropped: found in the first two runs.
- `carrier_event_unmatched` routed to nothing: found by 12 of 411 seeds, so the
  soak's 500 runs find it and the 10 of `uv run pytest` seldom. It needs the
  decoder to stand between its read and its commit while the booking commits and
  is matched. Eight of those seeds were run twice more, on another database: the
  same steps and the same failure each time. The race itself is pinned in
  `tests/shipments/test_carrier_inbox.py`.
- 300 runs of the code as it is found nothing.
- The session's lock dropped: the payment fuzzer finds it on seeds 1 to 6 at 30
  examples each, but not on seed 0, the one `uv run pytest` uses. There
  `test_a_double_pay_makes_one_attempt` finds it.

The counts of the shipment, settlement and payment runs, above and below, are
from before the turns were drawn anew at a transaction's end. Old and new pick on
the same seeds (23-Dec-2026):

- `carrier_event_unmatched` routed to nothing: 13 of 400, now 23.
- The bank account's lock dropped: 14 of 40, now 24.
- The payment session's lock dropped: 27 of 40, now 29.
- The payment attempt's lock dropped: 21 of 40, now 14.
- 60 runs of each as the code is found nothing.

Two locks taken in opposite order, with the shared pick (24-Dec-2026):

- An attempt and its session: a deadlock in 50 of 1,000 seeds.
- A settlement line and its attempt: 136 of 3,000.
- An order and the invoice series: 399 of 400.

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

For the order run (planted 23-Dec-2026, 40 seeds each):

- The invoice series' lock dropped: 12, two invoices with one number. With the old
  pick 7 of 60, as one worker often issued every invoice alone.
- The order's lock dropped (`lock_order`): 8, two invoices for one order. Only a
  fact met beside the worker that runs it finds this: an order has one
  `invoice_issue` delivery.
- The order and the series locked in opposite orders by two consumers: a deadlock
  in 33.
- The session's lock dropped: not found. The order's unique key hides it here; the
  payment run finds it.
- 190 runs of the code as it is found nothing.

For payouts (planted 27-Dec-2026, one copy each beside unchanged ones, up to 100
examples; "found" is within the first run of one seed):

- Found by the serial machine: a reserve that is never booked; what is held paid as if it
  were released; an order offered to a second run; debts not taken off;
  a transfer sent again without a key; money promised to another payout counted as there;
  a transfer given up that stays booked as sent; one waiting for a person counted as
  ended; a return of money taken for stale news; the bank's news of what was given up not
  passed on; the chain of months ended.
- Found by the concurrent run: the balance read in two statements (an order of 50.00
  released whole beside its refund), with 1 of 3 seeds of 130 runs, and every time by the
  pinned `tests/payouts/test_run_beside_refund.py`; `rail_account.uses` not raised; the merchant's, the
  payout's and the bank account's lock dropped; the merchant and the payout locked in
  opposite orders, a deadlock found with the second seed and not in 100 runs of the first.
- `rail_movement_named` not sent: missed by both until `check_no_match_is_forgotten`, as
  the next entry ran the match again. The concurrent run then finds it in 12 s; the serial
  machine, where the id seldom comes second, does not in 90 examples.
- The unchanged code gave two findings in about 2,000 examples: a rail's money that comes
  back unseen, which a person now finds (`design-payouts.md` §10), and the fake bank's charge taking the whole
  of a credit, so that no entry was left.
- The next month scheduled twice: not found, and harmless, as the second fact finds the
  month already run.

**How many runs the full checks need** (36 races planted, 60 seeds each, 02-Jan-2027):
a concurrent run has 10 examples in `uv run pytest`, and its soak budget at night.

- 13 races showed in at least 30% of runs, so 10 examples find each with 97%. 16 showed
  in 2 to 28%. 7 never showed, and whether another lock covers them is not known.
- 10 examples find 24 of the 36 on average, 20 found 27, and 5 would find 20.
- So a race that shows in under 30% of runs gets a test of its own (`tests/races.py`).
  Each of those 16 has one: a dropped lock through `second_waits`, two locks in the
  other order through `waits_holding_nothing`, as the test cluster reports no deadlock.
- Count by distinct seeds through `_one_run`. Hypothesis draws seed 0 first whatever its
  own seed, so the first failure of a run says little.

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

## Writing a concurrent run

What the four flow runs taught:

- The actions drivers share are in `tests/concurrent/actions.py`.
- First print what each driver action sees. A flow whose work is one chain of
  calls stands aside at each answer, and a driver that never waits is through
  its actions before anything happened: it waits for news (`idle`) in between.
  An action that needs something due looks again at news
  (`a_due_fact_is_met_twice`).
- A race of two deliveries needs both due at once. `run_all_but` holds back
  their consumers at the start; without it the line and attempt plant was not
  found in 160 seeds.
- A model kept by the driver is behind the database until the request is
  answered, as closing a connection is a turn: the monitor allows for what is
  being sent.
- Plant a dropped lock before trusting a green run. If it is not found, ask first
  whether a rule would see the damage (a unique key or `ON CONFLICT` may hide it),
  then whether two tasks ever want that lock at once, then whether one worker
  does all the work.
- Two requests of people at once are tasks of their own, spawned through
  `scheduler.tasks` (`_press_in_two_tabs`).
- What must happen while a vendor's answer is on its way waits with `idle`, and the
  run tells the pick of that answer as news (`_told`): looking every turn missed it.
- A sweep of seeds beside each other: `pytest -n` with at most six workers on one
  cluster, whose 100 connections ten used up; a planted bug in a copy of the tree,
  which has a cluster of its own (leave `.env` out of the copy).
- A change to `PACES`, or to what is news, is measured on the planted bugs of every
  run, old and new on the same seeds.
