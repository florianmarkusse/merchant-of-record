Read-only review of refunds, disputes and returns. I edited nothing and ran no tests. Line savings are counted by hand, before formatting.

Constraints for this area are in `migrations/0053_refunds.sql`, `0064_returns_flow.sql`, `0068_disputes.sql` and `0069_dispute_answering.sql`, not in the 0039 baseline.

## A. Findings

### Source, high confidence

**1. Read returns straight into `ReturnRequest` (about -58).** `src/mor/returns/store.py:30-80`
- `_ReturnRow` has the same 13 fields as `ReturnRequest`. `_return` copies them, and `return_reason` only narrows the reason.
- The narrowing is guaranteed by CHECK `return_request_reason` (`0064:27`), so `reason: ReturnReason` is as safe as any other `class_row` field.
- Delete `_ReturnRow`, `return_reason`, `_return` and the loop at :117-120. Pass `ReturnRequest` to `one_row`/`fetch_all`.
- In `returns/review.py:78,187`, declare `reason: ReturnReason` and drop the call.

**2. One `order_by_attempt` instead of two `disputed_order` functions (about -31).**
- Sites: `disputes/resuming.py:27-38`, `disputes/store.py:242-255`, and the extra `SELECT address_id` in `disputes/evidence.py:98-104`.
- Add `order_by_attempt(conn, attempt_id) -> Order | None` to `src/mor/orders/store.py`, beside `order_by_session`.
- `undo_decision` asserts it is found. `evidence` uses `.id` and `.address_id`. `messaging/consumers.py:740` uses `.id`.

**3. Merge `paid_entry` and `returned_entry` (about -25).** `refunds/entries.py:268-315`, `refunds/store.py:290-317`
- Sketch: `try_entry(refund_id, number, psp_account_id, amount, moved: Literal["paid", "returned"], moved_at, actor, now, rng)`. It has the same form as `disputes/entries.py:73 funds_entry`.
- Keep the keys `refund-paid:` and `refund-returned:` exactly.
- `settle_try` works out `moved`, then has one `record_entry`.

**4. History pages have second records and queries for the same rows (about -41).**
- `DisputeEventHeard` and its query (`disputes/review.py:229-237, 287-297`): add `occurred_at` and `recorded_at` to `DisputeNews` and call `events_of` (same order). About -18.
- `TryMade` and its query (`refunds/review.py:194-202, 251-259`): add `detail`, `actor_id` and `created_at` to `RefundTry` and call `tries_of`. About -13. `DisputeAnswer` already serves both uses this way.
- `DecisionMade` (`disputes/review.py:240`) is `DisputeDecision` plus four fields: keep one record. About -10.
- `tests/refunds/test_refund_properties.py:206` and `tests/disputes/test_dispute_properties.py:173` build these records and need the new fields.

**5. Four unused fields on `Refund` (about -18).** `refunds/store.py:54-93`
- Nothing in `src` or `tests` reads `order_id`, `number`, `reason` or `bearer` of a `Refund`/`LockedRefund`. I checked `flow`, `inbound`, `requests`, `consumers` and `settlement/refund_lines.py`.
- Drop them from both records and the SQL, then inline the single-use `_refund` into `lock_refund`.

**6. `_LineUnits` and `_units` (about -18).** `returns/store.py:203-250`
- Select `line_no AS line, quantity` straight into `ReturnUnits`, as `refunds/review.py:62-70` does with `RefundUnits`.

**7. Checks in `ask_return` that its only production caller guarantees (about -16, a third in fuzzers).** `returns/requests.py:260-262, 264-266, 166-167`
- `web/order_return_form.py:115,137-145` takes lines from `range(line_count)` and keeps only quantities above 0.
- Drop the `quantity < 1` loop, `unknown_line`, `line_count` and the session read. Keep `no_units` for an empty form.
- An unknown line still falls to `more_than_left` through `free.get(line, 0)`. That shows the same buyer message (`order_return_form.py:171`).
- A quantity below 1 would hit `return_line CHECK (quantity > 0)`.
- Also change `tests/returns/test_returns.py:461-462`, `tests/flow/return_actions.py:231-237` and `tests/flow/test_return_flow_fuzz.py:266,506-507`.

**8. `refund_history` and `merchant_refund` (about -8).** `refunds/review.py:103-119, 227-248, 271-276`
- Use `fetch_one` instead of `fetch_all` plus `[0]`.
- Join `credit_note` into `RefundFacts` instead of a second query. `web/staff_refunds.py:193` then reads it from `facts`.

**9. Same column list and join twice (about -4).** `disputes/review.py:311-315` and `:340-344`: one constant.

### Source, medium confidence

**10. `no_units` in `request_refund` (about -9 with tests).** `refunds/requests.py:110, 321-327`
- The API guarantees it (`web/api_wire.py:142-156`: `quantity ge=1`, `line ge=0`, `lines min_length=1`). Internal callers pass a non-empty `units_left` or `_units_to_refund`.
- Without it, empty input ends as `no_amount` and writes nothing.
- Keep the upper line bound: the API needs it.
- It is a money path, and the refund fuzzer's model at `test_refund_flow_fuzz.py:362` must change too.

### Tests, high confidence

**11. Use the existing `correct_as_shown` (about -31).** `tests/refunds/test_undelivered.py:110-125` and `tests/returns/test_returns.py:313-330` hand-write `tests/flow/correction_actions.py:118`. It opens its own transaction, so drop the outer one. Leave `test_undelivered.py:328-334`, which runs inside `second_waits`' transaction.

**12. Split `ask` into `ask_on(conn, setup, …)` (about -22).** `tests/refunds/support.py:43`. It replaces the lock-and-request blocks in `test_refund_flow.py:492-505`, `test_credit_notes.py:167-178` and `test_disputes.py:488-501`.

**13. Use the PSP helpers in `tests/payments/psp_calls.py` (about -20).**
- `script_refund_fault` (`refunds/support.py:134`) is `script(setup, "refund", fault)`; `tests/web/page_states.py:829` uses it too.
- `tell` replaces the posts at `refunds/support.py:127`, `test_refund_flow.py:169,268` and `test_refund_settlement.py:302`.

**14. Delete `test_an_account_that_gives_no_parts_back…` (about -15).** `test_refund_flow.py:411`
- Still covered by `test_refund_pages.py:187`.
- Mutation to try: remove `if not account.partial_refunds…` at `refunds/requests.py:353`.

**15. Smaller test simplifications (about -32).**
- `test_answers.py:156-182`: one body for all modes; call `start_dispute_listing` always and move the clock when polled (-9).
- `test_refund_properties.py:239-261`: inline `_Halves` and `_halves` (-11).
- `test_returns.py:101,140-149`: `one_value` instead of `_Declared` (-8).
- `test_returns.py:534`: `replace(FAT_SALE_KEYED, partial_refunds=False)` (-4).

### Tests, medium confidence

**16. Delete `test_money_taken_without_an_order_gets_no_note` (about -16).** `test_credit_notes.py:215`
- I found no realistic mutation it catches. Notes are issued only through a locked order.
- Without the `refunded is None` branch (`consumers.py:754`) the consumer would fail its assert, and the test's `drain` ignores failures. So no surviving test covers that branch either.

**17. Delete `test_a_refund_that_paid_or_may_still_pay…` (about -12).** `test_refund_properties.py:408`
- It restates `refund_state` line by line.
- `test_refund_flow.py:362` covers the `SUCCEEDED` line (mutation: delete `refunds/records.py:129-130`). The `PENDING` line would have only the fuzzers, which is weak cover.

**18. Shared setup steps (about -14 here, more across tests).**
- Starting the settlement reader is written in `test_refund_settlement.py:53`, `disputes/support.py:133`, `settlement/test_settlement.py:95` and `bank/support.py:78`.
- "Another paid session" is in `test_refund_settlement.py:150`, `disputes/support.py:140`, `settlement/test_settlement.py:81` and `bank/support.py:85`.
- "Pay, then decline" is in `test_refund_flow.py:519`, `test_refund_pages.py:344` and `test_refund_settlement.py:388`.
- Put one of each in `tests/payments/support.py`. Some copies pass `NOW`, others `clock[0]`.

## B. Uncertain

- **`ReturnSeen` and `_SeenRow`** (`returns/review.py:43-207`): 26 near-identical fields. Holding the row plus `units`, as `MerchantDispute` does, saves about 45. It touches many `seen.x` uses in `web/`, so the real net is unknown.
- **`NewsApplied`** (`refunds/store.py:402`): `stale` is read once (`flow.py:274`). Returning only the refund saves about 12, but a stale create answer would then be recorded as applied. I did not check whether anyone reads that.
- **`ReturnUnits` and `RefundUnits`** are identical. One record saves about 6 but changes many imports.
- **`UndeliveredRefunds` and `_Sums`** (`refunds/undelivered.py:66-104`): one flat record saves about 8, but the page then builds the `Money`.
- **Quote rate**: the block "`chained_rate`, assert not `FxMissing`, `1 / rate`" is at `refunds/requests.py:363, 474` and `disputes/decisions.py:209`. A shared function is clearer but about 0 net lines.

## C. For cross-cutting readers

- **`read_psp_account` followed by `assert account is not None`**: about a dozen sites in `src`, four here plus the wrapper `disputes/polling.py:65`. A raising read, with an optional one for `web/webhooks.py:61`, would remove them.
- **A private `_XRow` copied field by field into a public record**: check whether the public record can be the `row_type`.
- **A `review.py` with its own record and query** beside a store function for the same rows.
- **`_mark_sent` / `_unsend` / `_finish` per request table** (`refunds/flow.py:101-128`, `disputes/answering.py:70-84`): the table name must stay literal, so I would leave them.
- **Carrier `events/release` posts**: about 30 across tests; `returns/support.py:79 scan` is one wrapper.
- **`tests/payments/support.py:310 drain` ignores `Failed` results**, while `drain_all_but` asserts on them. A consumer that crashes can go unnoticed in most tests.
- **Shared packages**: I found nothing here generic enough to move, and no helper that `postgresql_kit.rows` already has. I looked at that module only, not the other packages.

## D. Rightly left alone

- `refund_cancelled` and `refund_unsent` share an ending, but a common helper costs as many lines as it saves.
- The three "read, then lock dispute" sites take different locks; merging nets about 0.
- `CreateSent`/`Looked`, the exhaustive matches, and the lateral joins and long `ORDER BY`s.
- `_AnswerRow` and `_PartRow` do real nesting.
- `answer_blocker` and `taken_of_inquiry` tables: cheap, with cases no other test here reaches.
- The pinned races, including `test_two_people_confirming_at_once…`: `docs/design-refunds.md` §11 names it.
- Trimming of explanation, note and rejection texts: not traced to every caller.

## E. Totals

- **Read in full**: all 32 non-empty files in the area, 11,941 lines.
- **Docs**: `design-disputes.md` in full. Of `design-refunds.md` only about lines 330-514; the start was cut off in my output and I did not go back.
- **High confidence**: about -219 source (items 1-9, a few of item 7's in tests) and about -120 tests (items 11-15), so about **-339** net.
- **Medium confidence**: about -51 more (items 10, 16-18).
- **Likely bugs**: none found, apart from the `drain` weakness in C.
