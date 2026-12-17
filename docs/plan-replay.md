# Replayable fuzzing

Every fuzzing run and every failure it finds can be run again exactly: the
serial fuzzers (layers 1 and 2) and the concurrent flow runs (layer 3),
from `uv run pytest` and from the nightly soak (`plan-architecture.md` §10,
`plan-test-setup.md` §5). The rules are `~/Desktop/conventions/fuzzing.md`
and `postgresql.md`, Parallel Runs; this is how they are met here.

Status (01-Dec-2026): the serial part is built, its ids and tokens drawn
too (the echo flow's are not), and so is its check. The scheduler is
designed: step 5 of `plan-conventions.md`.

## Where replay falls short today

Serial fuzzers:

- The payment fuzzer's double submit overlaps two connections, whose order
  is the timing's (`plan-conventions.md`, step 5).

Concurrent runs (`tests/concurrent/`):

- `CONCURRENT_SEED` replays the driver's actions, not the timing. Nothing
  shrinks.
- The stretched writes (`run.py`: `random()` and `pg_sleep` in a trigger)
  make narrow windows likelier, but no more reproducible.

## Serial fuzzers

1. `addopts` has `--hypothesis-seed=0`; every profile `print_blob=True`,
   `deadline=None` and `HealthCheck.too_slow` suppressed.
2. The soak draws one seed per run, passes it after the fixed one, and
   writes it into every log and alert (`SOAK_SEED` reruns one). Each log
   opens with the seed, the commit, the budget and the Python and
   PostgreSQL server versions.
3. The alert carries every error and its `@reproduce_failure` line, in the
   log's order, or says there is none or that more did not fit
   (`soak.sh what-failed`, `tests/test_soak_alert.py`). On a state machine
   the line goes on the class.
4. Nothing is saved to or replayed from `.hypothesis/`: a forced seed turns
   Hypothesis's example database off. A failure comes back by its blob or
   its seed.

Checked with a bug planted in the probe flow and one in `allocate`, through
`soak.sh` with `SOAK_QUICK=1 SOAK_DRY_ALERT=1`: seed and blob in the alert,
the same failure and the same blob on a rerun of that seed, and the blob on
the machine's class fails the same way in one run.

### The replay check

`tests/replay.py`, and `REPLAY_TARGETS` in `deploy/soak.sh`: each flow fuzzer
but echo's runs twice on the soak's seed, and the two traces must be equal.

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
- **Two runs that wrote nothing compare equal**, so a target without a table
  line in its trace is broken. `tests/test_soak_targets.py` fails for a
  machine that is in no replay target or does not trace its state.
- Also planted and found: a random id, a wall-clock value in a text column, a
  set iterated unsorted.
- Not caught: module state, and what both runs share (tool versions).

## Parallel runs

`tests/scheduler.py`: one statement or fake call at a time, in an order
Hypothesis draws. The conventions describe tasks, gate, step, pause, pick
and deadlocks. What is particular here:

- **Where the gate sits.** On the connection, not the cursor. A cursor
  subclass sees statements but not `COMMIT`, `ROLLBACK` or a transaction's
  `BEGIN`, which psycopg sends past it, and a commit is what wakes the
  tasks waiting on a lock. Every one of them goes through
  `AsyncConnection.wait` (probed on our psycopg, 30-Nov-2026: a cursor
  subclass saw the `execute` only, `wait` saw it, the commit and both ends
  of `transaction()`). So a test-only subclass overrides `wait`.
- **How a run gets it.** `postgresql_kit.connection.connect` looks up
  its module's `AsyncConnection` (psycopg's) when it connects, so the
  run puts the gated class there for its length: the library replaced,
  none of our code patched or changed.
- **Tasks.** The eight workers, the driver and the monitor are the tasks.
  A web request or a fake runs inside the task that called it (in-process
  HTTP), with its own connection; a task whose own two connections block
  each other is a deadlock and reported as one. A crashed worker's
  connection is closed and waited for inside its turn (`helpers.crash`).
- **Idle.** `_worker`'s 5 ms, `until_quiet`'s 20 ms and `pause` become
  gated turns that do nothing.
- **Draws.** The driver's actions and the picks are Hypothesis draws, so a
  run is a Hypothesis test: saved example, blob and shrinking as for the
  serial ones. Each task has an `rng` of its own from one drawn seed, so a
  switch does not change another task's ids. `CONCURRENT_SEED`, the run's
  `random` and the stretched writes go.
- **The monitor** still checks in one `REPEATABLE READ` snapshot.
- **The test cluster** gets its long `deadlock_timeout` back, and resumes
  what a crashed run left paused only under the run lock
  (`plan-conventions.md`, step 5).

The schedulers of news-check and profile-manager give the structure
(tasks, pick, step list). They are SQLite's, so the pause (`SIGSTOP`,
`pg_blocking_pids`) has no code to start from; it is built and checked
first, alone, with two tasks and one lock.

**Checks.** The planted bugs: `carrier_event_unmatched` routed to nothing,
and the effect's advisory lock dropped, each found within the normal
budget and replayed twice with the same steps. Two locks in opposite order
comes with the settlement run and must be the scheduler's finding. A step
that differs on replay fails as "did not replay". Then 80 clean runs, the
reach table as now, and the soak budget measured again.

## Costs

- About 400 lines of test code.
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

## After it

The settlement-with-bank run on the scheduler, then payment and order, as
`README.md` says. Each is a session of its own.

- Settlement with the bank. Tier: heavy — a concurrent run with a planted
  bug (two locks in opposite order) the scheduler must find, and the
  first run after the shipment's.
- Payment, then order, each with its soak target. Tier: standard — the
  settlement run's pattern; escalate if a run finds a bug the pattern
  did not expect.
