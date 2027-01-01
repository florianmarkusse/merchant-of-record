# Plan: soak milestone reach and fuzzer speed

The nightly soaks of `29-Dec-2026` through `01-Jan-2027` show two targets failing
`too seldom` (`return-runs` every night; `shop-runs` after 8h 04m and 21 rounds), and
several more barely clearing 100 hits while burning 7–36 extra rounds (`shipment-runs`
7h 57m, `catalog-flow` 6h 46m, `payout-flow` 5h 49m, `payout-runs` 4h 49m, `refund-flow`
3h 01m, `confirming-runs` 2h 44m).

These steps fix the failing and high-risk milestone reach structurally ("start deep",
balanced scenes and races) without dropping any states or checks, update
`deploy/soak.toml` budgets from timed runs, and then eliminate measured per-run
performance overhead (zero reduction in coverage or replay determinism).

## Where this stands

Steps 1 (`return-runs`), 2 (`shop-runs`) and 3 (`shipment-runs`, `catalog-flow`,
`confirming-runs`) are done. **Next: step 4** (`payout-flow`, `payout-runs`,
`refund-flow`).

Reach after step 3, on 252–304 runs against the soak of `01-Jan-2027`:
`"a label cancelled by a person"` 3.5% to 7.9%, and `"waits though its merchant wants
its label at once"` 2.0% to 4.6% (`catalog-flow`) and 4.2% to 6.7% (`confirming-runs`).
The rarest now set these budgets: about 4.5% in `shipment-runs` (`most_examples` stays
3500), 2.8% in `catalog-flow` (stays 6000), 5.5% in `confirming-runs` (3000, was 4500).

A reach baseline for step 4 is the night's own logs (`~/.local/state/soak/mor/logs/`),
beside `fuzz-trial` runs on 6 seeds, which is enough to see a rare milestone move.

## Steps

### 1. Fix `return-runs` reach and budget

Tier: heavy — concurrent fuzzer scenes, race balance, and soak budget.

- In `tests/concurrent/test_return_runs.py`:
  - Rebalance `"it is scanned as it closes"` so `SHIPMENT_EVENT_APPLY` and
    `RETURN_CLOSE` both win regularly (instead of close beating scan 7:1 because
    `RETURN_CLOSE` is older in `outbox_delivery`).
  - Shuffle `_FIRST[scene]` between the two people (`rng.shuffle(left)`) so
    `"its refund without one won"` and `"its label won"` split evenly instead of
    `person 1` winning 2.5:1.
  - Increase `keeps` in `WITHOUT_PARCEL` scenes from 1/3 to 1/2 so
    `"a return whose goods the buyer keeps"` is well above 10%.
  - Check `"opened again while the carrier answered"` and `"one form made the return,
    and the other found it"` on 200+ seeds and tighten their setup if still under ~6%.
- Update `return-runs` (`most_examples` and `guard_minutes`) in `deploy/soak.toml` from
  a timed run so the rarest milestone expects ~150 hits.
- Verify replay (`assert_replays`) and full checks.

Done.

### 2. Fix `shop-runs` reach and budget

Tier: heavy — concurrent fuzzer reach and soak budget.

- In `tests/concurrent/test_shop_runs.py`:
  - Fix `"opened while it was removed"` (2.8% on `01-Jan`, 83/3000 after 8h 04m):
    let `_opens_our_app` / the `leaving=True` start attempt to open a shop that is
    being or was just removed rather than skipping whenever `shop not in state.installed`.
- Measure reach on 200+ seeds to confirm no other milestone is thinned and update
  `shop-runs` in `deploy/soak.toml` from a timed run.
- Verify replay and full checks.

Done.

### 3. Tighten `shipment-runs`, `catalog-flow`, and `confirming-runs`

Tier: heavy — concurrent and serial fuzzers, reach verification on 200–300 runs.

- `tests/concurrent/test_shipment_runs.py`: raise `"a label cancelled by a person"`
  (3.5%, driving 20 rounds / 7h 57m) by increasing `by_hand` cancellation frequency or
  adding a focused start.
- `tests/flow/test_catalog_flow_fuzz.py` and `tests/concurrent/test_confirming_runs.py`:
  raise `"waits though its merchant wants its label at once"` (2.0% / 4.2%, driving
  8 rounds / 6h 46m and 17 rounds / 2h 44m) so `once_taken` + `had_too_few` +
  confirmation occurs reliably.
- Measure reach on 200+ runs (checking no other milestone is thinned), update
  `deploy/soak.toml` budgets/guards from timed runs, and verify replay and full checks.

Done.

### 4. Tighten `payout-flow`, `payout-runs`, and `refund-flow`

Tier: heavy — concurrent and serial fuzzers, soak budgets, and `SOAK_QUICK=1` check.

- `tests/flow/test_payout_flow_fuzz.py`: raise `"met again: rail_event_apply"` (1.9%,
  7 rounds / 5h 49m).
- `tests/concurrent/test_payout_runs.py`: raise `"released once its return was refunded"`
  (2.9%), `"given up after our bank showed it"` (3.1%), and `"linked before the rule
  matched it"` (2.1–3.9%, 25–36 rounds).
- `tests/flow/test_refund_flow_fuzz.py`: raise `"a refund paid twice"` (1.35%, 4 rounds
  / 3h 01m).
- Update `deploy/soak.toml` budgets/guards from timed runs, verify with
  `SOAK_QUICK=1 SOAK_DRY_ALERT=1 uv run soak run`, and clear the post-28-Dec soak review
  note in `docs/README.md`.

### 5. Eliminate measured MoR-side fuzzer overhead

Tier: heavy — database connection/enum registration and serial flow profiling under
`no-module-state` and replay determinism rules.

- Profile a serial flow fuzzer (`catalog-flow` or `payout-flow`) beside our `shop-runs`
  profile to find all hot spots (`register_enums` was 11% of `shop-runs`, 1,311 calls
  and 52,578 `psycopg.types.enum.register_enum` calls in 3 seeds).
- Implement lossless speedups (e.g. avoiding repeated `pg_type`/`pg_enum` queries and
  dynamic enum loader/dumper class rebuilding on every `connect()` without violating
  `no-module-state`).
- Verify identical replay (`cmp` on replay traces / step hashes where draws are
  unchanged), before/after timings on the same seeds, and full checks.

### 6. Optimize `fuzz_check.postgresql_scheduler`

Repo: conventions

Tier: heavy — shared concurrent fuzzer scheduler used across projects.

- Profile showed `postgresql_scheduler.run` is ~50% of `shop-runs` runtime:
  - Prune `gone` sessions from `schedule["sessions"]` (currently scanned on every turn:
    6.06M `connection.closed` calls in 3 seeds).
  - Reduce unnecessary `read_backends` (`pg_stat_activity`) roundtrips in `watch()`
    (currently 164k queries = 29% of runtime in 3 seeds) when an unblocked query finishes
    immediately on the event loop.
- Verify exact replay determinism, planted-bug detection (in a copy of a consuming
  project), before/after timings, and conventions audit + checks.
