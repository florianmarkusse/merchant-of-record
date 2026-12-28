# Simplification survey: carrier_invoices, messaging, probe

Line counts are estimates after imports and shared code. I checked typing claims with the repo's pyright (strict) on scratch files outside the repo. No tests were run.

## A. Findings

### src, high confidence (about -120)

1. **`consumer_kind` lists every consumer a third time: -42.** `messaging/routing.py:461-537`.
   - Replace the 77-line match with an un-annotated tuple `EFFECT_CONSUMERS = (ConsumerName.DUTY_RATE_ASK, …)` (26 members) and:
     ```python
     if consumer in EFFECT_CONSUMERS:
         return Effect(consumer)
     return Local(consumer)
     ```
   - It stays as static as now. Pyright narrows both branches, and an effect consumer missing from the tuple is an error at `Local(consumer)`.
   - The tuple must not be annotated `tuple[EffectConsumer, ...]`: then the second branch does not narrow and pyright refuses it. Say so in a comment.
   - The `LocalConsumer` and `EffectConsumer` Literals stay, because the two dispatch matches need them.

2. **`AggregateId`, a 23-member union only `Aggregate.id` uses: -26.** `messaging/facts.py:247-271`.
   - Make it `id: uuid.UUID`. AGENTS.md allows a bare uuid for "an aggregate of any kind", and `store.py:36` passes it straight into `OutboxEntry`.
   - An rg of src, tests, tests_browser and scripts finds no other use.

3. **`run_effect` takes 9 arguments only to build `EffectRun`: -18.** `consumers.py:192-213`, called once at `worker.py:110`.
   - Build `EffectRun` in `run_one`, then `run_effect(run, effect, fact) -> Ran | Deferred`.
   - `Skipped` in its return type is dead: `run_steps` returns `Ran | Deferred`.

4. **`_LineAccount` and `_account_of`: -16.** `carrier_invoices/matching.py:666-669, 707-719`, used at 783 and 883.
   - This is a second read of the line just locked. Add `account_id` and `carrier` to `_OpenLine`, with a join on `carrier_account` in its two queries (189-205, 677-689). `FOR UPDATE OF l` still locks only the line.
   - `_an_extra_label_of` then loses its `account_id` parameter.

5. **`_still_open`: -13.** `matching.py:447-459`, called at 500.
   - Start with `open_groups = list(uncleared.groups)`. After each line, `if outcome.cleared is not None: open_groups.remove(outcome.cleared.held)`.
   - `cleared.held` is the element `line_outcomes` took from that list. `tests/carrier_invoices/test_clearing_properties.py:129-131` already does it this way.

6. **`decisions.py`: -5.**
   - `_Case.id` (138, and in the SELECT) is never read.
   - The match at 280-286 can be `passed = share.passed if verdict.bearer == VarianceBearer.MERCHANT else None` plus an assert that it is not a `str`.

### src, medium confidence (about -185)

7. **`decode`'s 127-case match: about -128 after a new test.** `facts.py:1981-2262`.
   - Use one read-only table, `RECORDS: Final = MappingProxyType[MessageType, type[Fact]]({…})`. All 127 entries fit on one line each.
   - The body becomes:
     ```python
     record = RECORDS[message_type]
     return decode_fact(
         message_type,
         schema_version,
         payload,
         {message_type: {record.schema_version: record}},
     )
     ```
   - `messaging_kit.codec.decode_fact` exists for this, and fruggals uses it (`fruggals-3/src/messages.py:443, 514`). The special `newest = 2` list (1986-1991) goes.
   - fruggals' own nested `{type: {version: record}}` shape saves only about 90, but can hold two versions in flight.
   - **Cost:** a missing type is no longer a pyright error. Add a deterministic test that `RECORDS[spec.message_type] is spec.record_type` for every spec. The round-trip test alone is not enough (see E).
   - `docs/design-messaging.md` §3 says "an exhaustive `match`" and must change.

8. **24 `if not isinstance(fact, A | B): raise WrongFact(expected="…")` blocks, 101 lines: about -25.** `consumers.py:306` to `894`.
   - Widen the kit's `expect` to `expect[F](fact: object, *records: type[F]) -> F`. Pyright infers `A | B`, and a following match stays exhaustive. Existing one-record calls are unchanged.
   - The error then names the records, not the consumer; the delivery row already names the consumer.
   - It needs a `messaging-kit` release.

9. **Empty success records: about -30.** `matching.py:743-745, 760-762, 818-820, 830-832`.
   - `LineLinked | NotLinked(reason)` becomes `NotLinkedReason | None`, and likewise for `take_line`. `verdict_blocker` (`decisions.py:176`) already uses this shape.
   - `DecidedSmall(cases)` (`decisions.py:334`) becomes `int | Literal["note_missing"]`.
   - Callers: `web/staff_carrier_invoice.py:434, 464`, `web/staff_carrier_cases.py:311`, two test files. It is a style choice, since `None` then means "done".

### tests

10. **`test_two_aggregates_proceed_independently`: -14, high.** `tests/messaging/test_worker.py:162`.
    - Still covered by `test_a_failing_consumer…` (177-199): two probes in one drain, `len(results) == 2`, the healthy one `Applied` and `ECHOED`.
    - Change that must fail it: `return results` inside `drain_once`'s loop.

11. **Duplicated constants and helper: -8, high.**
    - `VND_PER_SGD` and `ECONOMY_VND` are in both `test_deciding.py:87-88` and `test_line_matching.py:77, 84`.
    - `_note` is in `test_deciding.py:162` and `test_carrier_invoice_import.py:69`. Move all three to `support.py`.
    - Three more `_note`: `tests/flow/carrier_invoice_actions.py:249`, `tests/catalog/test_prices.py:265`, `tests/catalog/test_classifying.py:134`.

12. **Three tests in `tests/messaging/test_wake.py` mostly test the kit or PostgreSQL: about -55, medium.** `test_a_running_worker_wakes…` (105) stays and holds our wiring and trigger.
    - `test_next_retry…` (33): covered by `conventions/tests/test_messaging_kit.py:441` (a due delivery beside a future one). Change that must fail it: `>` to `>=` in `NEXT_RETRY_AT_SQL`. The 2 s delay is at `test_worker.py:197`.
    - `test_a_delivery_committed_before_the_wait…` (58): the same sequence is at `test_messaging_kit.py:391-431`. Change that must fail it: `wait_for_work` returning False.
    - `test_a_rolled_back_delivery…` (74): NOTIFY on commit is PostgreSQL's own guarantee. `append_fact` committing by itself is caught by `test_a_crash_before_commit…` (`test_worker.py:272`).
    - Unknown: whether you accept cover in the conventions repo for vendored code.

## B. Uncertain

- **Probe: about -20 src.** `after_echo` and `after_finish` (`probe/flow.py:27-43`) are each used once, and their result is matched again. One match in `echo` and `finish` reads shorter. But `tests/probe/test_transitions.py:19` is the only direct test of "finish before echo raises", and design §5 names "decide with a pure function" as the pattern.
- **`taken_entry` (`carrier_invoices/entries.py:240-266`): about -30.** `line_entry` over `line_outcomes(bills, (), rate)` books the same accounts. But it posts one line pair per group instead of one sum, writes an entry when the groups cancel to zero, and loses "taken as ours" from the description. That changes the ledger, so I would leave it.

## C. Patterns elsewhere and shared packages

- **One-column list reads.**
  - 85 one-field records serve 94 `fetch_all` calls across src and tests (11 records in src). `postgresql_kit.rows` has `one_value` and `maybe_value`, but nothing for a list.
  - `all_values(conn, sql, params, value_type) -> list[T]` would remove the 35 whose field is a plain type or an enum: roughly -150 after the helper.
  - The 50 typed as a NewType gain less, since `value_type` must be a real class. One that only feeds `= ANY(…)`, such as `matching.py:153-188`, still gains.
  - The row-order check reads callers by name and must learn the new one.
- **`read_carrier_account` followed by `assert … is not None`:** `carrier_invoices/inbound.py:439`, `shipments/flow.py:496`, `rule_run.py:101`, `polling.py:159`, `inbound.py:134`, `cancelling.py:86`, `seed.py:318`. Same as the known PSP one.
- **`read_shipment` followed by an assert:** `consumers.py:716, 772, 800`. **`lock_payee` followed by an assert:** `consumers.py:869`.

## D. Rightly left alone

- Fact structs, the `Fact` union, `aggregate_of` and `consumers_for`: contracts, or matches the rules require. Facts without consumers are documented records.
- The wrappers in `delivery.py`, `store.py` and `worker.py` only bind our enums, clients and `transaction`. I found no logic copied from messaging-kit.
- `_open_lines` reading twice, and the paired queries for own and extra labels: needed for locking and for the indexes.
- `_InvoiceRow`, `_LineRow`, `_ChargeRow` and `_ToUndo`: the rows need `Fraction` or `Money` built from them.
- `decision_entry` and `reversal_entry`: merging needs a flag.
- The web pages use every field of `review.py`'s records.
- `test_an_old_number_with_other_content…`: each parameter is one compared field.

## E. Totals

- **Read in full:** about 10,000 lines, all of the area's Python plus both design docs.
- **Not read:** `tests/messaging/fact_schemas.json` (3,281 generated lines), and in messaging-kit the sync and SQL modules.
- **High-confidence net:** src about **-120**, tests about **-22**. Medium adds about -185 src and -55 tests.
- **Likely bugs:** none found.
- **Weak test:** `test_every_fact_decodes_back…` (`tests/messaging/test_facts.py:28`) draws 200 examples over 127 records. If draws were even, a given record would be missed in about one run in five, so a `decode` case naming the wrong record can pass. The test in finding 7 fixes this whether or not the table is adopted.
- **Stale comment:** `tests/messaging/test_wake.py:47-48` says a fact "waits behind the failed one"; deliveries have had no order since the redesign.
