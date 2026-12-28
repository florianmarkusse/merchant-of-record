Read-only review. Nothing was run, edited or created in the repo. All savings are my estimates, net of the shared code, imports and call sites.

## A. Findings

**A1. The fuzz test, replay test and result record of 11 concurrent runs: about -345, high**
- Sites are the last ~40 lines of every `tests/concurrent/test_*_runs.py` except probe. `one_round` is at carrier_invoice:485, confirming:485, dispute:837, order:466, payment:792, payout:836, refund:613, return:903, settlement:625, shipment:1224, shop:1000. The replay tests follow each.
- The 11 `XRun(steps, reached)` records are the same record (e.g. dispute:236, shop:313). So is `REPLAYED = (0, 1)`.
- Differences:
  - the module's own `_one_run` and `MILESTONES`
  - the reach name
  - 20 or 15 examples
  - one pinned `@example` each in return:911 (7844) and shipment:1234 (176226)
- Proposal: `Ended(steps, reached)`, `run_seeds(name, milestones, one_run, *, examples, reach_dir, pinned=())` and `assert_replays(one_run)`. The only callback is `one_run(seed)`.
- **Trap:** `fuzz_check/soak.py::_tests` finds property tests by a `@given` inside a `test_*.py`. If `@given` moves to a helper, a new run missing from `soak.toml` passes unseen. So put `run_seeds` in `fuzz_check.parallel_run` and have `soak.py` count its callers, as it does for `run_machine` (about 3 lines, included).
- `assert_fuzzers_check_moments` still works, because it marks files by `run_concurrently`.
- Draws are unchanged: the seed is the only draw. With `--hypothesis-seed` set, Hypothesis uses no example database key, so sharing one inner function mixes nothing.
- `docs/design-replay.md:106` names the shipment replay test.

**A2. Setup, failure note and close in 11 `_one_run`s: about -160, high**
- Sites, from `await empty_tables` to `try`: carrier_invoice:409, confirming:432, dispute:739, order:390, payment:727, payout:764, refund:520, return:806, settlement:538, shipment:1124, shop:932. Each also has its `except`/`finally`.
- Proposal in `tests/concurrent/run.py`: `@asynccontextmanager started(seed, *, people=False, answered=answered) -> AsyncGenerator[Live]`, where `Live(run, wired)` is a frozen record.
- Differences:
  - `people` is false in order, payment, settlement and shipment.
  - `answered` is `_told` in payment. In return it is a closure that also needs `opened`, so the parameter takes the `Run`.
  - Five files also catch `httpx2.HTTPError`; the shared version should.
  - Three add `seed N: scene`; noting the seed for all is enough, since it fixes the scene.
- The picks between setup and `try` only move after it, in the same order.

**A3. Delivering and "run all that is due but/only…": about -190, high for the copies, medium for the total**
- *Exact copies of `payment_checks.catch_up` (:874):* duty_lookup:371, quote:556, shipment:1016, shipping_price:466. Each becomes a one-line body (-36).
- *One loop with an include or exclude filter:*
  - `refund_actions.run_only` (~:108)
  - `return_actions.run_all_but`:375
  - shipment `_catch_up_but_shipping` (~:1002)
  - settlement `_fetch_only` (~:692)
  - `payments/support.drain_all_but` (:388)
  - `shipments/test_carrier_inbox._run_only` (~:271)
  - `refunds/test_refund_settlement._run_only` (~:183)
  - three loops in `settlement/test_settlement.py` (:432, :481, :554)
- *`run_one` then `assert not isinstance(result, Failed)`:* about 50 pairs, 10-12 lines each where formatted long (dispute:946, payout:805, refund:672, return:1033, test_settlement:372/502, test_booking:391/415).
- Proposal in `tests/helpers.py`, which already calls `run_one`:
  - `deliver(worker, http, candidate, now, rng) -> None`
  - `run_only(worker, http, among, now, rng)`
  - `run_all_but(worker, http, withheld, now, rng)`
- Differences to settle:
  - The limit is 50 or 100. This can change delivery order, and so ids, only when more than 50 are due.
  - Some loops stop silently after N rounds, others raise. Raising is stricter and needs a test run.
- Leave `concurrent/actions.run_all_but` (:197): it asserts `Ran`, which is stronger. Leave the sites that assert `Skipped` or `Ran`, and settlement's "once each" `_run_only`.

**A4. Tail of 11 flow machines: about -85 here, high**
- Everything from `TALLY.clear()` to the end of the test in carrier_invoice, catalog, connecting, dispute, order, payment, payout, refund, return, settlement and shipment `_flow_fuzz.py`. Only the machine and the name differ.
- Proposal: `fuzz_check.replay.run_rounds(name, machine, milestones, tally, machine_settings, *, examples, reach_dir)`.
- It must live in `fuzz_check`: `soak.py` fails a file with a machine that has no `run_machine` call, so it must accept `run_rounds` too.
- Keep `settings(deadline=None)`. Passing `None` falls back to the machine's own `TestCase.settings`, which I did not compare.

**A5. Delete `tests/test_replay.py`: -80, high**
- It tests the package, not our code. `conventions/tests/test_postgresql_test_kit.py:61` and `:119` cover table names and counts, equal digests after a no-op update, a changed value, and the async path.
- Lost: a check that `make_digest_view_async` in our conftest includes `public`. The soak's `state_problems` fails a trace with no state at all.

**A6. Test factories: about -85, high**

| Copy | Use instead |
|---|---|
| `payments/test_orders_and_invoices.py:341` `_other_merchant_key` | `payments/support.stranger_auth` (:420), identical |
| `settlement/test_settlement.py:81` `_pay` | `bank/support.pay_again` (:85), identical |
| `dev_vendors/test_carrier_invoices_fake.py:32` and `test_carrier_fake.py:64` `_party` | one `party(country, line1="1 Test Street")` beside `carrier_invoices/support.py:86` |
| `carriers/test_shipping_price_lookups.py:134`, `duties/test_duty_lookups.py:118` `_facts` and `_Fact` | one `fact_types(url, aggregate_id)` |
| `refunds/support.script_refund_fault` (~:134) and six inline posts in `payments/test_payment_flow.py` (:399, 432, 464, 605, 630, 666) | `payments/psp_calls.script` (~:56), which also checks the status |

**A7. Fault counts and "faults off": about -65, high**
- PSP count: dispute:989, payment:476, refund:708, settlement:781, plus concurrent payment:443 and settlement:267.
- Carrier count: return:1171, shipment:1035, quote:551, shipping_price:446, plus concurrent shipment:550.
- Shop count: catalog:1706, connecting:819.
- Shop faults-off SQL three times: catalog:~1713, connecting:~856, concurrent shop:~565. The callers' extra lines stay with them.
- Proposal: `psp_faults_waiting(conn)`, `carrier_faults_waiting(conn)`, `shop_faults_waiting(conn)` and `shop_faults_off(conn)`, beside the existing `psp_faults_off` and `carrier_faults_off`. One function per table: the row-order check refuses SQL built at runtime.

**A8. Due and handled deliveries by consumer: about -45, medium**
- Due: connecting:796, dispute:959, payout:818, refund:685, catalog:1699, return `_steps_due` (~:1179), settlement:~748, carrier_invoice:~497.
- Handled: dispute:966, payout:825, refund:692, settlement:~755, carrier_invoice:~505.
- Proposal: `due_of(conn, now, among)` and `handled_of(conn, among)`. Same order, so same draws.

**A9. Advisory-lock invariant: about -36, high**
- duty_lookup:320, quote:467, shipping_price:407 and probe:245 with :~269 repeat `payment_checks.check_no_advisory_lock_is_held` (:575). Call it.

**A10. `try/finally` with two `aclose()`: about -33 after A2, high**
- `async with wired.http, wired.control:` is already used in `shops/support.py:~113` and `carrier_invoices/support.py:57`.
- Remaining sites: the four `_drain_and_check` (dispute:706, payout:675, refund:491, return:722), `payments/support.py:274`, test_merchant_api:628, test_shipping_price_lookups:96, test_quote_flow:169, test_seed:165/215, test_csp:35.
- The client must be unused before the `with`. I checked the four drains and `payments/support.py`, not the others.

**A11. "The PSP sends its events again": about -25, high**
- concurrent order:187, payment:417, settlement:257 are identical; order_flow:261/321, payment_flow:363/503 and settlement_flow:465/844 are inline.
- Proposal: `psp_sends_again(control, *, everything)`.

**A12. End of `_reached` in the 11 runs: about -22, high**
- Proposal: `run_reached(run) -> set[str]` for "paused at a lock" and "a worker died at its call".
- Shop calls the second "a worker crashed", so rename that milestone. Carrier invoice and confirming omit it, and `& MILESTONES` drops it there.

**A13. Tracing the state: about -20, medium**
- `if replay.tracing(): write_table_digests(…)` appears twice in each of 15 machines. Proposal: `trace_state(conn)`. Keep the guard inside, or every step computes digests.

## B. Uncertain

- **A shared base machine**, about -350 (rough). All 14 machines I listed repeat `__init__`'s first lines, `run`, the closing half of `teardown`, and the trace and moments invariants.
  - The rule in the way is "no inheritance"; `fuzzing.md` allows it only because the library needs it. I do not propose it.
  - What the user may want to know: news-check already has `tests/sweep_machine.py:44 SweepMachine`, and `fuzz_check.run_clock` supports it (`inherited_marks`). `self.now` versus `self.clock[0]` would have to be unified first.
- **Replay test per concurrent run.** Keep, through A1. `conventions/tests/test_parallel_run.py:83` and `test_postgresql_scheduler.py:1120` prove only the scheduler. The soak's replay targets cover only the serial machines. These 11 are the only proof that each driver and its fakes replay. Unknown: what their four extra runs each cost in time.
- **`test_probe_runs.py:146`** (28 lines) replays a pick script, much as `test_postgresql_scheduler.py:1087` does. Lost if deleted: that replay on our own worker.
- **`test_concurrent_workers.py`, invoices without a gap** (~55 lines). `test_order_runs.py` checks `check_invoice_numbers` every moment and has the milestone "a step waited for the invoice series". Lost: 24 orders against 6 workers on every run. `design-architecture.md:834` names this file as built.
- **`_release` of carrier events** (shipments test_tracking:35, test_polling:158, test_corrections:66, web/test_tracking_pages:70): about -18. They pass `**extra: object`, which the house rules discourage. A typed version needs `all`, `step`, `push` and `dated_ahead`.

## C. Shared packages

- `replay.run_rounds` (A4): the same `one_round` plus `rounds.run` shape appears 6 times in fruggals-3 (`test_lifecycle_fuzz.py:2590`, `:2826`), 9 in news-check-4 (`test_register_fuzz.py:736`) and 4 in recruitment-2 (`test_campaign_worker.py:983`). Strongest candidate.
- `parallel_run.run_seeds` (A1): only this project draws a bare seed today. The reason to put it there is the `soak.py` check.
- `trace_state` (A13): fruggals-3 repeats it (`test_consent_fuzz.py:137/333`, `test_lifecycle_fuzz.py:1128/2424`). I saw no dependency from `postgresql_test_kit` on `fuzz_check`, so its home needs a decision.

## D. Left alone

- `visit` in dispute:810, payout:809, return:876: same text, but needs the state, `_visits`, `VISITS`, both bounds and the shared `left` list.
- `_drive`, `_act`, `_visit`: a three-line loop around different cases; the shared actions are already in `actions.py`.
- `_drain_and_check` and `_check_drained`: the checks are the content.
- `_every_moment`: different checks per flow.
- Hypothesis rules `run_a_delivery`, `clock_moves`, `crash_…`: must be methods. After A3 they are short, and `_draw` / `_draw_candidate` would save about 15 lines.
- `_handled` in duty and shipping price: differs in consumer and aggregate type.
- The two lookup machines as a whole: alike in outline, but the models and SQL differ.
- `make_app`: mostly the app's own function imported by tests, not copies.
- `_with_setup` in checkout, carriers and duties: each builds a different world.

**Likely bugs**
- Unchecked responses: the six fault posts in `test_payment_flow.py`, and the redeliver posts in `test_order_flow_fuzz.py:320` and `test_payment_flow_fuzz.py:502`. A refused post would go unnoticed.
- `scheduler.Finding` is a `BaseException`, so the `except` in all 11 `_one_run`s misses it and a deadlock gets no `last_steps` note. `tests/races.py` does catch it. Fix in A2.

## E. Totals

- **Read in full:** `concurrent/run.py`, `actions.py`, `helpers.py`, `races.py`, `budget.py`, `run_clock.py`, `reach.py`, `run_rng.py`, `conftest.py`, `test_replay.py`, `test_run_clock.py`, `test_concurrent_workers.py`, `payments`, `bank` and `refunds` support, almost all of `test_refund_flow_fuzz.py`; `fuzz_check` `rounds`, `replay`, `parallel_run`, `soak`.
- **Read in part:** every concurrent run (setup, tail, `_reached`; drivers of six), the named methods of every flow machine, the other support files, `payment_checks.py`, parts of `*_actions.py`, `fuzzing.md` (roughly the first half) and `design-replay.md` (excerpts).
- **Not read:** most rules and models in the flow machines, most `*_checks.py`, `cluster.py`, and the top-level tests not named here. Other projects only through targeted `rg`.
- **High-confidence sum:** about 1,125 lines (A1-A7, A9-A12), of which A3's 190 is the softest. A8 and A13 add about 65. B is not counted.
- **Order I suggest:** A5, A6, A9 (no design needed), then A3 and A7, then A1, A2 and A12 together, then A4 with its `soak.py` change.
