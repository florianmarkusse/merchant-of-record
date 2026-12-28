All savings are estimates from reading; nothing was run. Paths are under /home/florian/Desktop/merchant-of-record-2.

## A. Findings: src

**1. `post` and `negated` shared by the entries files: about -65, high.** Yes, `_post` belongs in `ledger/entry.py`.
- There are four copies, not three: carrier_invoices/entries.py:146, payouts/entries.py:63, settlement/entries.py:67, and bank/entries.py:60. Bank's has no zero case; its amount is never zero (CHECK `bank_entry_amount_minor_check`, dev_client.py:104), and `build_entry` would still refuse an entry with no lines.
- `ledger/entry.py`: `def post(lines: list[Line], account: Account, amount: Money) -> None`, which appends `Line(account, amount)` unless the amount is zero.
- `money/amount.py`: `def negated(amount: Money) -> Money`. `Money(-x.amount_minor, x.currency)` is written out about 24 times in src, and about 11 of those calls go from 4-5 lines to 1.
- `invoice_entry` (carrier_invoices/entries.py:112-125) becomes two `post` calls. `reversal_entry` (:318-325) becomes `PassedOn(negated(..), negated(..))`.
- The nested `post` in `released_entry` (refunds/entries.py) is the same function too.
- Check at payouts/entries.py:120 that the fee's currency is `paid_in`.

**2. `bank/accounts.py`: read `BankAccount` directly: about -30, high once the SQL check accepts it.** `_AccountRow` and `_account` (:21-45) only turn two integers into `timedelta`.
- Select `timeout_ms * interval '1 millisecond' AS timeout` and `statement_interval_s * interval '1 second' AS statement_interval`, then use `fetch_one(..., BankAccount)` in both readers.
- The same shape is in psp/accounts.py:37, carriers/accounts.py:31 and rails/accounts.py:24, so the total is several times this. No src SQL uses `interval '1 …'` yet: try one first.

**3. One function to lock the payout a fact is about: about -28, high.** settlement/store.py:677-738 has `PayoutKey`, `_PAYOUT_KEY_COLUMNS`, `payout_key` and `lock_payout_by_key`, used only at messaging/consumers.py:633-634.
- Replace them with `lock_payout_of(conn, fact) -> LockedPayout | None`. The payout fact calls `lock_payout`.
- The line fact selects `WHERE (account_id, vendor_payout_id) = (SELECT account_id, vendor_payout_id FROM settlement_line WHERE id = %(line)s) FOR UPDATE`.
- The key never changes. A payout not committed yet still gives None, and its own fact reruns the reconcile.

**4. One set of note results: about -22, high.** `Resolved | AlreadyResolved | NoSuchException | EmptyNote` (settlement/review.py:297-318) mirrors `Noted | AlreadyNoted | EmptyNote | NothingToNote` (bank/matching.py:515-535).
- Move `note_payout` (matching.py:579, writes `settlement_payout_note`) beside `resolve_exception`, with the one result type there. `bank/matching.py` imports it; there is no cycle.
- web/staff_settlement.py then loses its dotted `mor.bank.matching.` cases. Keep the empty-note answer: without it the CHECK gives a 500.

**5. `book_fee` for a settled line: about -19, high.** The same 14 lines (line_entry, record if not None, set `BOOKED`) are at settlement/store.py:466-478, dispute_lines.py:180-193 and refund_lines.py:201-214.
- `async def book_fee(conn, line: LockedLine, estimate: Money, now, rng) -> None` in the store. All three have already checked `line.currency`.

**6. `money.divide` and `Divided`: about -17, high.** The only src caller is catalog/shop_prices.py:68, which takes `.result`. No src code reads `remainder`.
- Use `Money(round_fraction(listed.amount_minor / (1 + rate), mode), listed.currency)`.
- Also update design-architecture.md:733 and the `parse_major` docstring.

**7. Pending lines of an attempt: about -15, high.** settlement/store.py:283 and dispute_lines.py:195 differ only in the line types.
- `lock_pending_lines(conn, attempt_id, types: Sequence[LineType])` with `l.type = ANY(%(types)s::settlement_line_type[])`. The refund version filters on another column and stays.

**8. settlement/review.py `_AccountRow`: about -14, high.** It is copied field by field into `AccountSummary` (:41-61, :105-118). Make it `AccountSummary(account: AccountFigures, balances)`. About 10 reads in the web page change.

**9. Small ones: about -15, high.**
- `WholeNumericLoader.load` (db/numeric.py) becomes `return int(bytes(data))`: `int(b"1.5")` already raises ValueError. Change the `match=` in test_connect.py.
- `match_account(account: … | None)` (matching.py:455): return `Stale()` at consumers.py:663 instead of passing None.
- `LockedBankAccount.currency` is never read.
- `rounding_entry` returns None only for zero, but its one caller guards `change != 0` and then asserts. Return `JournalEntry`. Its two property tests need a zero guard.

**10. Medium**
- `check_net` → `rounding_of(reported, lines) -> int | None`, dropping `AddedUp`, `NetDiffers` (its fields are never read) and the match in `reconcile_payout`: about -18.
- `_Entry` (matching.py:115-145): select `(CASE WHEN amount_minor > 0 THEN 'in' ELSE 'out' END)::bank_side AS side` straight into `UnmatchedEntry`: about -12. It repeats `side_of` in SQL.
- Capture `_settle` (store.py:371-443): return `_Misfit | None` as refund_lines.py:98 does, with one `record_exception`: about -12.
- `_Balance`, `sums` and the output loop are the same in orders/posting.py and refunds/entries.py `request_entry`. `summed(lines) -> list[Line]` in `ledger/entry.py`: about -12. Append zero lines too, not through `post`: skipping them can change line order, and an entry rebuilt after deploy would raise `IdempotencyKeyReused`.
- `_retry` (settlement/fetch.py) and the two failure cases in bank/fetch.py: one text from `.detail`: about -12. Loses the word "answer" in the retry text.
- `start_of_day(day)` in `mor/dates.py` for `_invoice_day`, `booked_at` and `month_start` (payouts/settings.py:234): about -8.

## A. Findings: tests

- **tests/money/test_rounding.py: about -50, high, with src 6.** Delete `test_sg_gst…`, `test_id_vat…`, `test_refund_amount…` and the two `divide` properties. Kept by `test_round_fraction_per_mode…` (:11): swap the HALF_EVEN and HALF_AWAY bodies and it fails. Shop prices keep test_shop_prices.py:110: change that mode to HALF_EVEN and the 2.5 → 3 case fails.
- **tests/bank/test_bank.py, second half of `test_a_credit_without_its_reference…` (from "A person links it"): about -45 with imports, high.** Kept by test_bank_pages.py `test_a_person_links_a_credit…`: remove the `_book_match` call from `link` and its "one match, suspense 0, transit 0" fails; it also covers the second link.
- **tests/db/test_transaction.py: about -58, medium.** Four of five tests exercise only the shared kit. conventions/tests/test_postgresql_migrations.py covers them: row lock (:150), return and forced rollback (:192), nesting (:221). Keep `test_a_write_outside_a_transaction_is_refused`: it fails if `mor.db.connect` stops using the kit.
- **tests/settlement/test_settlement.py: about -30, high.** `_exceptions`, `_reconciliations` and `_line_states` each have a one-field record. One `_texts(setup, sql)` with one record serves all three.
- **tests/settlement/test_settlement_properties.py `test_a_payout_is_booked_as_reported`: -22, high.** Kept by `test_a_net_rounded_either_way…`: swap the two accounts in `payout_entry` and `in_transit == reported` fails.
- **tests/ledger/test_store.py `test_account_without_lines_has_zero_balance`: -4, high.** Kept by `test_same_key_for_different_content…`: remove the COALESCE and its `CARRIER_2` balance raises.

Further sites of known repetition:
- Run-only loops: test_settlement.py has them in the lines-not-listed, ahead-of-books, settled-twice and any-order tests; test_refund_settlement.py:184 is already the helper.
- `_start_reading`, `_cut` and `_read_settlement` copy tests/bank/support.py `start_settlement`, `cut` and `look_again`. test_refund_settlement.py:53-75 has them again, and disputes/support.py:133 has the first.

## B. Uncertain

- `record_entry`'s result is used by no src caller. Returning None would remove `Recorded` and `AlreadyRecorded` (about -18), but the ledger tests use them to tell a retry from a first write.
- `test_money_refuses_a_float_amount`: the bool test covers the same line, but float is the rule people care about.
- `bank_entry.balance_after_minor` and `settlement_payout.reconciled_at` are written and never read in src or tests. Dropping them needs a migration; they may be wanted for audit.

## C. Patterns elsewhere, shared packages

- `*_ms` and `*_s` row records exist only to make `timedelta` (src 2).
- Same-shaped result unions per form handler (src 4).
- Nothing here is generic enough for a shared package. `negated` and `post` depend on our `Money` and `Account`.

## D. Rightly left alone

- `class_row` cursors versus `fetch_all`/`fetch_one`: same line count, so not worth a sweep.
- `kind_of`, `scope_of`, `exponent` and the enum table: exhaustive by rule.
- `start_reading` versus `start_settlement_reading`, and the note inserts: different tables, literal SQL.
- `build_entry`'s checks, `Money.__post_init__`, `has_more` without a line id, and the lines' lock order: cheap guards on money or vendor input.
- The typed call and answer pairs in settlement/fetch.py. The database refusal tests in the ledger. test_newest.py.

## E. Totals

- **Read:** every file in the area in full (9,112 lines), plus carrier_invoices/entries.py and payouts/entries.py. In part: refunds/entries.py, disputes/entries.py, orders/posting.py, the two staff pages, consumers.py, design-payments.md (settlement and bank).
- **High confidence, net:** src about -225; tests about -150 (about -210 with test_transaction.py).
- **Tests that cannot fail:** none found.
- **Likely bug:** bank/inbound.py, the `bank_balance_shown` upsert, decides the newest page with `bank_balance_shown.inbox_id < excluded.inbox_id`. AGENTS.md says no decision reads an order from an id. Two pages stored in one millisecond, or a clock that steps back, can leave the older balance on the staff page as "ours off by …". It needs a number on the inbox row or the cursor.