# Replayable fuzzing

Every fuzzing run and every failure it finds can be run again exactly: the
serial fuzzers (layers 1 and 2) and the concurrent flow runs (layer 3),
from `uv run pytest` and from the nightly soak (`plan-architecture.md` §10,
`plan-test-setup.md` §5). The rules are `~/Desktop/conventions/fuzzing.md`
and `postgresql.md`, Parallel Runs; this is how they are met here.

Status (30-Nov-2026): designed, not built. `plan-conventions.md` orders it:
the serial part is its step 1, the scheduler its step 5, after the test
cluster, the transaction helper and the ids it needs.

## Where replay falls short today

Serial fuzzers:

- No fixed seed, and the soak neither draws one nor logs it; `print_blob`
  is off. A soak log shows the failing steps and nothing to rerun them.
- A soak failure stays in the soak's checkout, so the repo's next
  `uv run pytest` never replays it, although §10 says it does.
- `uuid.uuid7()` and `secrets` give other values on every run
  (`plan-conventions.md`, step 4).

Concurrent runs (`tests/concurrent/`):

- `CONCURRENT_SEED` replays the driver's actions, not the timing. Nothing
  shrinks.
- The stretched writes (`run.py`: `random()` and `pg_sleep` in a trigger)
  make narrow windows likelier, but no more reproducible.

## Serial fuzzers

1. `addopts` gets `--hypothesis-seed=0`; both profiles `print_blob=True`,
   `deadline=None` and `HealthCheck.too_slow` suppressed.
2. The soak draws one seed per run, passes it after the fixed one, and
   writes it into every log and alert (`SOAK_SEED` reruns one; after
   fruggals `deploy/soak.sh`). Each log opens with the seed, the commit and
   the Python and PostgreSQL server versions.
3. The soak saves into the repo's example database: `conftest.py` takes the
   directory from a variable that `deploy/soak.sh` sets, default the
   checkout's own. Hypothesis keys a saved example by a digest of the test
   function's source, so the next `uv run pytest` replays it while that
   test is unchanged; after that the blob is the replay.
4. The alert carries the `@reproduce_failure` line, or says there is none.
5. §10's "derandomized budget" is corrected with it.

Check: plant a bug a fuzzer finds, run its target through `soak.sh` with
`SOAK_QUICK=1 SOAK_DRY_ALERT=1`, see seed and blob in the alert, rerun the
target on that seed to the same failure, and see a plain `uv run pytest`
of that test fail on its first example.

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
- **How a run gets it.** `mor.db.connect` looks up
  `psycopg.AsyncConnection` when it connects, so the run puts the gated
  class there for its length: the library replaced, none of our code
  patched or changed.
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
- **The test cluster** (`plan-conventions.md`, step 2) has the long
  `deadlock_timeout`, and its setup resumes what a crashed run left paused.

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
`README.md` says.
