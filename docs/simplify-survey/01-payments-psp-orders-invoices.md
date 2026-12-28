Area: payments, psp, orders, invoices, tests/payments. Read-only; nothing was run. Savings are estimates by eye.

## A. Findings: src

1. **One function for "may this request be sent (again)?": about -80 across the repo, about -40 of it here. High.**
   - The same nested `match request.state` / `match guard` stands in 7 places: `payments/flow.py:505` and `:660`, `refunds/flow.py:~160`, `disputes/answering.py:~137`, `payouts/sending.py:~220`, `payouts/converting.py:~137`, `shipments/flow.py:~600`.
   - Put it beside the enums in `messaging/guard.py`: `def may_send(state: VendorRequestState, guard: DuplicateGuard) -> bool`. NOT_SENT is True. SENT is True for VENDOR_CONSTRAINT and COMPENSABLE, False for NONE. SUCCEEDED or REFUSED raises.
   - Callers become `if not may_send(request.state, account.create_guard): return FindCall(...)`. Disputes runs its `_end(...)` there instead.
   - What changes: six sites now raise on COMPENSABLE, where the shared function would send. CHECKs already refuse that value: create and capture in `0039_baseline.sql:1394,1397`, refund `0052:15`, evidence `0067:19`, transfer `0077:23`, convert `0081:11`. Only `book_guard` allows it, and shipments does resend on it.
   - The assertion messages lose the row's id.

2. **Invoice and credit note read into their public records: about -60. Medium.**
   - `_InvoiceRow` (`invoices/store.py:173`) is copied field by field into `Invoice` + `BuyerAddress` (`records.py`). `_NoteRow` (`credit_notes.py:164`) is copied into `CreditNote`.
   - Make both records flat (`buyer_name`, …) and without `lines`, use them as the row type, and add one lines reader per table.
   - This also drops a lines query: 5 of the 9 `invoice_for_order` callers read only `number_text` (`order_pages.py:149,269`, `api.py:330`, `staff_markets.py:553`, `disputes/evidence.py:97`).
   - Callers that change: `order_pages.py:283,298,332`, and `invoice_html.py` `_parties`, `invoice_body`, `credit_note_body` and the two `_document` functions, which take `lines`.
   - Smaller version (high, about -11): drop `Invoice.order_id`, `series` and `number`, which nobody reads, and `Invoice.id`, which only the lines query needs (from the row).
   - `credit_note_of_order` reads all notes and compares `number_text` in Python. A `WHERE` does it: -3.

3. **`decode_inbox`, one tail for the three event kinds: about -28. High.** `payments/inbound.py:214-303` repeats `record_unmatched(...)`, `continue` and `append_fact(..., DECODER, now, rng)` three times. The thin-notice half (`:170-211`) already has the better shape: `received: … | None = None`, a `match event` that fills it, then one unmatched branch and one append.

4. **`create_psp_account`: about -20. High.** `psp/accounts.py:~140-160` rebuilds the 19-field record by hand. Use `_account(await one_row(conn, f"INSERT … RETURNING {_ACCOUNT_COLUMNS}", …, _AccountRow))`.

5. **`dev_client`: about -17. High.**
   - `fetch_events:450`, `fetch_refund_events:527` and `fetch_dispute_events:601` have one body and differ only in the path. Use `_events_page(http, account, path) -> FetchResult`.
   - `find_payments:376` spells out what `_get:819` does with the same statuses. `find_refunds` already uses `_get`.

6. **`record_payment` uses `replace`: about -13. High.** `payments/attempts.py:304-321` copies 14 fields to change 2. `refunds/store.py:266` and `payouts/store.py:130` already use `Locked…(replace(…))`.

7. **`lock_order` returns `LockedOrder`, never None: about -10 src, about -19 tests. High.**
   - Every src caller asserts not None on the next line: `confirming.py:69,171`, `order_return_form.py:480`, `api.py:442`, `undelivered.py:136`, `returns/requests.py:104`, `consumers.py:535,540,670,712,745,759`. So do about 19 test sites.
   - Raise inside, as `lock_attempt` does (`attempts.py:203`), or use `one_row`.

8. **`FindCall.operation` is never read: about -7. High.** `payments/flow.py:264`, set at `:520` and `:674`. With three fields left it needs no `kw_only`, like the `FindCall` in refunds.

9. **`_schedule_polls`: about -7. High.** `attempts.py:416` appends the same fact in two branches. Compute `deliver_at` first, then append once.

10. **`apply_event` writes `provider_payment_id` with its own UPDATE: about -6. High.** `inbound.py:~373`. Call `record_payment(conn, attempt, event.provider_payment_id, None, now)`. Its id check cannot fire there, as the id is None. It also sets `updated_at`, which no src code reads for an attempt.

11. **`_Payment.status`: -3. High.** `dev_client.py:114` lists the six words of `PaymentStatus` as a `Literal`, then converts. Type it `PaymentStatus`, as `_Refund.status` does.

## A. Findings: tests

1. **Lost create answer: about -28. High.** `test_payment_flow.py:394` and `:421` have identical bodies. Parametrize over the guard with `replace(FAT_SALE_KEYED, guard=guard)`. Keep the comment on why each makes one payment.
2. **Counting charges and payments: about -18. High.** The 5-6 line `count_rows(… psp_fake_charge / psp_fake_payment)` assert stands 9 times in `test_payment_flow.py`. Two local helpers would do.
3. **`_key` (`test_orders_and_invoices.py:72`) is `support.merchant_auth`: about -8. High.** `_other_merchant_key:341` is the `stranger_auth` duplicate you already have.
4. **`_waiting_on_card_again` (`test_card_fields.py:101`): about -8. High.** `_waiting_on_card` covers it if it takes the last attempt.
5. **Wirings as `replace(FAT_SALE_KEYED, …)`: about -8. High.** `test_payment_flow.py:456,620`; `replace` is already imported.
6. **Second `Setup` at `test_orders_and_invoices.py:152`: about -7. High.** `replace(setup, session_id=…, option=…)`, as `test_a_double_pay` does.
7. **Delete `test_declined_card_lets_the_buyer_pay_again` (`:225`): about -27. Medium.**
   - Survivor: `test_card_fields.py:~80-96` checks `quoted`, the same message, a second try and `completed`.
   - Mutation that must fail it: in `end_payment` (`checkout/flow.py:620`) set `EXPIRED` instead of `QUOTED`; line 89 then fails.
   - Lost: the explicit one-charge count after a decline. The fuzzer's check covers it only when it reaches the case.
8. **`_refund` in `test_psp_refunds.py` and `test_psp_disputes.py`: about -12. Medium.** Same call; move it to `psp_calls.py`. Disputes must keep a different key per amount.
9. **Event JSON written out three times (`test_payment_flow.py:~740` and `_HALF_READABLE`): about -12. Medium.** A small `_event(id, reference, currency)`.

## B. Uncertain

- **Numbering is more general than its use** (`invoices/numbering.py`): `SERIES_BY_COUNTRY` is empty, `with_year` is always True, `Series.entity` is never read. Cutting `SoldTo`, the empty table and the `with_year` branch saves about 20 lines. But `docs/design-payments.md` §6 describes it as the way to grow, so it is the user's decision.
- **`capture_entry(captured_at, …, now)`**: src and all three test callers pass the same moment twice. About -5. I did not check whether the other entry builders keep the pair for consistency.
- **`complete_fetch` (`payments/flow.py:1005`)** locks the attempt and uses nothing from it; `store_inbox` has its own unique key. I did not check whether `run_steps` or the concurrency fuzzer relies on that lock.
- **`confirming._waiting:62`** reads the order and then locks it. Locking and comparing `merchant_id` saves 3 lines, but briefly locks another merchant's order for a guessed id.

## C. Patterns and shared packages

- **Hand-copied records**: look for `Locked…(X(` with every field listed (use `replace`), and `create_*` functions that rebuild what they just inserted (use `RETURNING`). `bank/accounts.py` and `carriers/accounts.py` look alike; not checked.
- **`lock_*` that returns `| None`** and is asserted at every call. `lock_session` may be another; its callers do handle None in places.
- **`fetch_one` instead of a `class_row` cursor saves no lines** here (9 against 9 in `orders/store.py`). Do not count it.
- **`try: msgspec.json.decode … except DecodeError: return UndecodableBody`**: 14 in the PSP client, 6 in carriers, 2 in bank. A `decoded(body, type)` helper saves only about one line a site.
- **`SELECT pg_advisory_xact_lock(hashtextextended(…))`**: `psp/accounts.py:210`, `markets/store.py:159`, `seed.py:193`. Possible `postgresql_kit` helper; I did not check other projects.

## D. Rightly left alone

- `registry.py`, one function per operation.
- The `_created` / `_captured` / `_looked_up` functions: their answers differ where it matters.
- `move`'s check of the captured amount, the id check in `record_payment`, and the `assert moved` in `decide`.
- The transition table.
- `prepare_poll` beside `prepare_fetch`: different rules.
- The invoice's `CHARGE_WORDS`: other words and keys than `tax/explain.py`.
- The cross-site pay test: each handler calls `same_origin` itself, so it is that rule's direct test for `/pay`.
- `test_a_capture_is_never_undone`: the rank test would allow captured → captured_again.

## E. Totals

- **Read in full**: all code and test files of the area, about 9,250 lines. **Not read in full**: `docs/design-payments.md` (only about lines 340-400) and AGENTS.md beyond what my context holds. Callers outside the area only at the lines cited.
- **High confidence**: src about -200, or about -210 with the small version of item 2 (some 40 of it outside the area, from item 1). Tests about -95, of which about 19 from `lock_order`. **Medium**: src about -60 (replaces the small version), tests about -50.
- **Possible bugs, from reading only**:
  - `record_payment` raises `AssertionError` when the PSP answers with another payment id than the stored one. A vendor can cause that, and AGENTS.md wants a returned value there.
  - `apply_event` never compares `event.provider_payment_id` with the attempt's, so an event of a second payment under our reference would be applied.
- **Weak test, to fix and not delete**: `test_any_bytes_from_the_psp_decode_or_are_a_typed_error` draws random binary, which is almost never valid JSON, and its `isinstance` checks repeat the static types. It can only catch an escaped exception. Drawing near-valid JSON would give it value.
