# Replayable fuzzing

Every fuzzing run and every failure it finds can be run again exactly:
the serial fuzzers (layers 1 and 2) and the concurrent flow runs (layer
3), from `uv run pytest` and from the nightly soak
(`plan-architecture.md` §10, `plan-test-setup.md` §5).

Status (29-Nov-2026): designed, not built. The serial part is small; the
scheduled concurrent run is new test infrastructure. Recommended: build
both, serial first. `README.md` orders it with the rest.

## Where replay falls short today

Serial fuzzers (Hypothesis):

- A soak failure stays in the soak's checkout
  (`~/.local/state/mor-soak/checkout/.hypothesis/examples`), so the
  repo's next `uv run pytest` never replays it, although §10 says it
  does.
- `print_blob` is off, so a soak log shows the failing steps but no
  `@reproduce_failure(...)` line to paste into the test.
- A `FlakyStrategyDefinition` cannot be replayed by definition. The
  `fuzzed-code-varies-by-draws` rule prevents it and the soak reports it
  as a failure; nothing to add.

Concurrent runs (`tests/concurrent/`):

- `CONCURRENT_SEED` replays the driver's actions, not the timing:
  PostgreSQL and the OS decide which connection runs when, so two runs of
  one seed took different paths. Nothing shrinks.
- The stretched writes (`run.py`, `pg_sleep` in a trigger) make narrow
  windows likelier but no more reproducible.

## Serial fuzzers

1. `print_blob=True` in both profiles (`tests/conftest.py`): every
   failure prints its `@reproduce_failure` line.
2. The soak saves into the repo's example database: `conftest.py` takes
   the database directory from an environment variable that
   `deploy/soak.sh` sets to `<repo>/.hypothesis/examples`, default the
   checkout's own. Hypothesis keys a saved example by a digest of the
   test function's source (`function_digest`), so the next plain
   `uv run pytest` replays it while the test is unchanged since the
   soaked commit. When it has changed, the blob is the replay.
3. The soak's alert carries the `@reproduce_failure` line (or says the
   log has none), beside the failing test and the log's path.

Check: plant a bug a fuzzer finds, run its target through `soak.sh` with
`SOAK_QUICK=1 SOAK_DRY_ALERT=1`, see the line in the alert, then see a
plain `uv run pytest` of that test fail on its first example.

## Concurrent runs: a scheduled interleaving

The interleaving becomes a choice the test makes, one statement at a
time, so it can be recorded, replayed and shrunk.

**A database proxy in the test process.** It speaks PostgreSQL's wire
protocol on a Unix socket, and the run's URL points at it. Every
connection of the run goes through it: workers, monitor, driver, our
webhook routes and the fakes. All of them take the URL from the run, so
no product code changes.

**One request at a time.** A request is a client's messages up to `Sync`
(extended protocol) or one `Query` (simple). The proxy sends one request
to PostgreSQL and waits for its `ReadyForQuery`. When several
connections have a request waiting, a draw picks which goes next.

**Lock waits are real.** A granted request that does not answer is
checked with `pg_blocking_pids` on a side connection straight to
PostgreSQL (not through the proxy). If it is blocked on a lock, it stays
in flight and the scheduler picks another. After each completion, every
blocked request is settled (answered or still blocked) before the next
draw. Every in-flight request blocked and nothing else waiting is a
deadlock: the run fails at once, with its schedule.

**Draws only when the process is idle.** The scheduler draws only once
every task waits on the proxy or on the run's clock:

- Nothing in a run sleeps on the wall clock. Checked: in-process HTTP
  (httpx2's ASGI transport) runs inside the calling task; nothing in
  `src` creates tasks or uses `BaseHTTPMiddleware`; `LISTEN` is only in
  `run_worker`, which runs do not use; `datetime.now` is only in the
  CLIs, `serve.py` and `fakes/echo.py`; `wire()` already replaces the
  fakes' hang. The harness's own idle sleeps (`_worker`'s 5 ms,
  `until_quiet`'s 20 ms, `pause`) become waits on the scheduler.
- An idle check that reads the event loop's ready queue (`loop._ready`)
  and drains readable client sockets first. CPython-internal: used only
  in this harness, with a comment saying so.

**Hypothesis draws both.** The driver's actions and the scheduler's picks
are Hypothesis draws, so a concurrent run is a Hypothesis test like the
serial fuzzers and gets their replay: the saved example, the
`@reproduce_failure` line, and shrinking to the shortest failing
interleaving. The `random` seed, `CONCURRENT_SEED` and the stretched
writes go. Ids stay deterministic: uuid7 is monotonic within the process.

**A replay that drifts fails loudly.** The schedule records, per draw,
which connection's request went; a replay where that connection has a
different statement waiting (by its text) fails with the mismatch rather
than running on silently.

**Checks.** The same planted bugs as now (`plan-architecture.md` §10):
`carrier_event_unmatched` routed to nothing (found in about 25 runs with
stretching) and the effect's advisory lock dropped (found in the first
run), each found and replayed from its saved example and its blob; plant 3 (two locks in the opposite order) with the
settlement run, now reported as a deadlock by the scheduler rather than
by PostgreSQL's detector. Then 80 clean runs, the reach table as now,
and the soak budget measured again.

## Costs and what it gives up

- About 300–400 lines of test code: the proxy, the scheduler, and changes
  to `tests/concurrent/run.py`.
- Each run is slower, since statements no longer run in parallel. One
  statement at a time with real lock waits still yields every interleaving
  READ COMMITTED can produce, so nothing real is lost.
- The risk is the idle check: if it misjudges, a replay goes another way.
  The drift check above turns that into a failure, not a silent pass.

Rejected: keep today's runs and add "rerun this seed until it fails
again". Cheap, but not a replay, and nothing shrinks.

## Order of work

1. Serial fixes, with their check.
2. Proxy and scheduler in `tests/concurrent/`, the shipment run moved
   onto it, the planted bugs and clean runs above.
3. Then the settlement-with-bank run on it (plant 3), then payment and
   order, as `README.md` says.
