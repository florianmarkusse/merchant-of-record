Area: payouts + rails, at afb5b6e. Nothing was run or edited. Line savings are estimates.

## A. Findings: src

**1. Drop the wrapper records around rail answers. About -30, high.**
- `ConvertSent`/`Looked` (converting.py:80-87) and `CreateSent`/`Looked` (sending.py:100-107) are only unwrapped with `answer.result`.
- They also tell a send from a look (converting.py:285, sending.py:328), but `complete_*` already receives `call`.
- Change: `send_*` returns `ConversionResult | FindConversionsResult` (or the transfer pair). Match on `answer`, and use `isinstance(call, ConvertCall)` / `CreateCall`.
- `FindCall` is identical in both files (converting.py:72-77, sending.py:92-97). Keep one.

**2. `Payout` as its own row type. About -23, high.**
- store.py:68-77 `_PayoutRow` is copied field by field into `Payout` (109-119).
- Give `Payout` `amount_minor`, `transfer_fee_minor` and `currency`, as `Instruction` and `Conversion` have. Then `return LockedPayout(await one_row(..., Payout))`.
- Only these read `.amount`/`.transfer_fee`: approving.py:185, 191, 251, 252 and funding.py:144, 151, 191, 195. Half of them want only the currency or the minor amount.
- `Payout.destination_id` has no reader. `facts.destination_id` in staff_payout.py is `review.PayoutFacts`, another record. Drop it too.

**3. Read the run's month with the payout. About -10, high.**
- approving.py:220-223 and 262-267 read `month, number` of the run that `lock_payout` already joins (store.py:102).
- Add `month` and `run_number` to `Payout`; delete `_RunRow` and the query.
- Neither column ever changes: the only UPDATE is run.py:185, which sets state, left and updated_at.

**4. Shape `complete_create` like `complete_convert`. About -18, medium-high.**
- sending.py:300-344 calls `_unanswered(...)` three times, about ten lines each, differing in state and detail.
- Let those cases set `state` and `detail` and fall through to `_unanswered`'s body, inlined once.
- Move lines 345-366 to `_shown(conn, sending, payout, instruction, account, shown, now, rng)`, called for the two found cases.
- `_set_request(REFUSED)` must stay in its case. The two flows then read alike.

**5. One GET-a-list helper in rails/dev_client.py. About -13, high.**
- `find_transfers` (144-158), `fetch_balances` (190-200) and `find_conversions` (277-291) share send, non-200, object and list checks.
- Sketch: `async def _listed(http, account, name: str, params: dict[str, str]) -> list[object] | CallFailure`. `name` is both the path and the JSON key.
- Each caller keeps its own typed loop. No flag or callback.

**6. `after_status`. About -8, medium-high.**
- transfers.py:41-64: the `PENDING` arm equals the first arm except for `PENDING` news.
- Merge them, with `return StaleNews() if state == TransferState.PENDING else TransferState.PENDING`. It stays exhaustive.

**7. `schedule_poll` works out its own time. About -6, high.**
- Both callers (store.py:392, sending.py:423) pass `now + poll_wait(account, state)`.
- Take `account` instead of `at`, and inline `poll_wait` (store.py:327), which has no other use.
- Keep the name: tests/test_coverage_ledger.py:180 lists it.

**8. Unread fields. About -5, high.**
- `Conversion.number` (conversions.py:109) and `Instruction.number` (store.py:141) are never read in Python. SQL can still order by the column.
- `MerchantBalance.rest` (balance.py:60) is read only by tests/payouts/test_run.py:88. The next line there asserts the same -200 through `payable_minor`.
- conversions.py:355/376: return the query directly instead of via `rows`.

**9. Drop `_AccountRow` and `_account` in rails/accounts.py:17-45. About -30, medium.**
- They exist only to turn two integers into `timedelta`.
- Select `timeout_ms * interval '1 millisecond' AS timeout` and `poll_interval_s * interval '1 second' AS poll_interval`, with `RailAccount` as the row type.
- To verify: psycopg should load an interval as `timedelta`, but I did not run it, and no query in `src` does this yet.
- It also removes a record whose repr shows `webhook_secret`; the port hides that field.

## A. Findings: tests

1. **Fake transfer POST, about -23, high.** The same JSON is at test_at_the_bank.py:101-118, test_sending.py:278-290 and 532-545. Move `_send` to support.py as `send_unasked(setup, reference, amount) -> str`, returning the rail's id.
2. **`IN_VND`, about -18, high.** The same value is at test_at_the_bank.py:61, test_converting.py:68, test_run.py:142 and test_sending.py:692. Put it once in support.py. test_deciding_properties.py has other amounts and stays.
3. **Delete `test_a_rail_with_keys_is_asked_again_for_a_lost_conversion`, about -12, high.** test_converting.py:440.
   - Still covered by `test_an_answer_lost_after_the_work_never_buys_twice` (424), which asserts `sends == 2` for the keyed guard (435).
   - The change that must fail it: `pass` to `return find` at converting.py:141, so `sends` stays 1.
   - Keep the transfer twin (test_sending.py:324): it is the only direct test there that asserts `sends`.
4. **test_balance.py, about -9, high.** `PRICE` and `LATER` (44-46) are in support.py. `_banked` (74) is the middle of `releasable` (support.py:52): move it there and have `releasable` call it.
5. **test_run.py:157-163, about -8, high.** This is `fresh_rates(setup, setup.clock[0].date())` written out. Three imports go too.
6. **Releasing a transfer, about -14, medium.** The POST is at test_at_the_bank.py:86-98, test_sending.py:105-109 and 292-295, test_converting.py:271-276. The "their only transfer id" query is in two files. Share `release(setup, theirs, outcome, push)` and `their_transfer(setup)`.
7. **Test journal entries, about -14, medium.** support.py:113 `deduct`, test_converting.py:297-311 and 517-530 each build and record one. Share `book(setup, key, lines, order_id)`.

## Transfers and conversions: how much can be shared
- Shareable: `FindCall`, the list GET, and the overall shape (A1, A4, A5).
- Not worth merging: `_set_request`, `_mark_sent`, `_write_step`, `insert_*`, `settle_*`, `prepare_*`.
  - They write different tables with literal SQL, use different state sets and book money differently.
  - One version would need table names or callbacks.
- `create_transfer` and `convert` have the same tail, but refuse with different record types and reasons. Leave them.

## B. Uncertain
- **`approval_needed` and the `"automatic"` branch** (approving.py:66-72, run.py:523-529), about -13. It always returns `by_person`, so the branch is dead. But design-payouts.md §6 records it as the deliberate place to automate. The user should decide; removing it means rewriting that bullet.
- **`read_rail_account` returning `None`:** funding.py:107, inbound.py:156 and 235, converting.py:114 and sending.py:112 assert it is not. Only webhooks.py:129 needs `None`. Net about -3 here, so only worth doing together with the PSP version.

## C. Patterns elsewhere
- **Connect / timeout / 5xx handling.** rails/dev_client.py:49-61 is the same as shops/calling.py:15-32 `answer_to`, apart from the account type.
  - The same `except` pair is in the bank, duties and psp dev clients once each, and in the carriers dev client five times. psp has no 5xx check there, and carriers' tracking call treats any non-200 as unknown.
  - Candidate: one `answer_to(http, timeout, request)` beside `mor.vendor_failures`. About -13 in rails, more in carriers.
  - I did not check other projects for a shared-package case.
- **`_object`** (rails/dev_client.py:81) is close to `object_of` (shops/calling.py:35).
- **`_AccountRow` plus `_account`** (A9) repeats in psp, carriers and bank accounts.py. shops/apps.py:129 and duties/lookups.py:172 do the same conversion. psp also turns `methods` into a tuple, so it needs a little more.
- **The Sent/Looked wrappers** are also in payments/flow.py:300-314 and refunds/flow.py:83-90. There they pick between two handlers, so the gain is smaller.

## D. Rightly left alone
- Both second-transfer guards (inbound.py:237, store.py:371): one covers events, the other answers.
- `_as_asked`, the amount check in `apply_news`, `rail_account.uses` with `Again`, `ON CONFLICT`, and the `AssertionError` cases on request state.
- `_OrderRow` to `OrderFacts`: the nested parcel carries a real guarantee.
- `_HoldRow`, `_CurrencyRow`, `_RailRow`: they build `Money`.
- The registry, the entry builders, and review.py's near-twin step records, whose state types differ.
- The five `_finish` calls in run.py: restructuring saves about three lines.

## E. Totals
- **Read in full:** all 20 non-empty modules of src/mor/payouts and src/mor/rails, and all 11 files of tests/payouts (about 10,000 lines). design-payouts.md was read with long lines possibly cut.
- **Not read in full:** migrations (searched, two table definitions read) and callers outside the area (relevant parts only).
- **src:** high about -87 (1, 2, 3, 5, 7, 8); medium-high about -26 (4, 6); medium about -30 (9), plus -13 for the shared call helper in C.
- **Tests:** high about -70; medium about -28.
- **Likely bugs:** none found.
- **Test to fix, not delete:** test_transfer_properties.py:37 ends in `or once == TransferState.PAID`, which excuses every paid transfer. By the `after_status` table the plain equality always holds, so drop the `or`. As written, a paid transfer that moved on repeated `PAID` news would pass this test.