# Simplify the codebase

The aim is less code that is at least as clear, by sharing what domains repeat, dropping
needless records and checks, and removing tests another test already covers.

The findings, with their sites, are in `docs/simplify-survey/`: one report per area, read
in full on 28-Dec-2026 at commit afb5b6e. That folder goes with this plan. A step works from the reports it
names; line numbers there have moved, so find the code by name.

## What it comes to

About 5,650 net lines at high confidence, of about 160,000 lines of Python, before overlaps
between reports are taken off. Every figure is a reader's estimate. Not counted: about 390 lines in
report 11 that go only because the formatter can then join lines (`open_connection`
positional, `_get`/`_post` in `main.py`).

| Report | src | tests | scripts |
|---|---|---|---|
| 00 refunds, disputes, returns | 220 | 120 | |
| 00 test harness | | 1,125 | |
| 01 payments, PSP, orders, invoices | 200 | 95 | |
| 02 settlement, bank, ledger, db | 225 | 150 | |
| 03 payouts, rails | 87 | 70 | |
| 04 shipments, carriers | 183 | 190 | |
| 05 carrier invoices, messaging | 120 | 22 | |
| 06 shops, catalog | 230 | 74 | |
| 07 storefront, checkout, merchants, quote | 171 | 143 | |
| 08 markets, tax, duties | 169 | 30 | 245 |
| 09 staff pages | 565 | 27 | |
| 10 API, shop admin | 132 | 127 | |
| 11 buyer pages, sandbox | 140 | 125 | |
| 12 fake vendors, seed | 610 | 57 | |

## What was checked

`docs/simplify-survey/notes.md` has the details.

- The main `src` findings of reports 00 to 04 were read against the code and hold; a few of
  05. Reports 06 to 12 were not: a step checks its own first.
- These tests can go: the code they cover was broken and a remaining test failed.
  `test_an_account_that_gives_no_parts_back…`, `test_a_rail_with_keys_is_asked_again…`,
  `test_a_label_booked_met_again…`, `test_a_price_in_another_currency…`, the `divide` tests with
  `money.divide`, the second half of `test_a_credit_without_its_reference…`,
  `test_a_payout_is_booked_as_reported`, `test_account_without_lines…`,
  `test_two_aggregates_proceed_independently`, `test_a_merchant_says_whether_the_marketplace…`.
  Any other deletion is tried the same way first.
- Reading an account's `timedelta` from `… * interval '1 millisecond'` was tried on
  `rails/accounts.py`: 32 lines less; the row-order check, pyright, ruff and 58 payout tests pass.
- Rejected: the quantity check in `request_refund` (it guards money), and deleting
  `test_a_refund_that_paid_or_may_still_pay…` (no other refund test covers its pending
  rule) or `test_money_taken_without_an_order…` (nothing else covers its branch).

## Where this stands

Step 1 is done: the bugs the survey found are fixed, save the market hash (step 10), and
the tests that checked less than they said now check it. Step 2 is done: the shared helpers are
in the conventions (d73d9dc). Step 3 is done: the concurrent runs share their harness, and the flow
fuzzers and other tests their helpers (`tests/helpers.py`). Step 4 is done: every layer was
compared across the domains, and what they can share is in steps 4b, 4c and 5. Nothing is
deployed. Step 4b is done: the kits read a
one-column list with `all_values` (162f7b0). Step 4c is done: the one-field records that only
list reads used are gone, and `_Number` (`return_actions.py`) stays, as a single read uses it
too. Step 5 is done: a later step uses its helpers, and adds no copy of one. Step 6 is done:
`posted_form` (`web/forms.py`), and `grid`, `fact`, `back_to`, `amount_text` and `plain_words`
(`web/staff_layout.py`) are there for the pages of step 7, with `hidden` from `html-builder`.
The report's medium findings (one labelled field, one-button forms, the payout page's four
posts as two) were left. Step 7 is done: a later step uses `web/buyer_layout.py`, `one_button`
(`web/shop_html.py`), `countries_named` (`checkout/countries.py`), `order_url`
(`tests/payments/support.py`) and `settings_at` (`tests/helpers.py`). Report 10's item 10
(`shops.py` answers with `api_wire.json_response`) touches the sign-in and moved to step 12.
Step 8 was split by report (8a to 8d) so each session stays focused and runs its own flow
fuzzers. Step 8a is done: `Invoice` and `CreditNote` are flat row types with separate line
readers (`invoice_lines_of`, `credit_note_lines_of`), `payments` and `psp/dev_client.py`
dropped their repeated shapes, and `tests/payments/psp_calls.py` holds `ask_refund`.
Step 8b is done: `settlement` shares `book_fee`, `lock_pending_lines`, `lock_payout_of`,
`rounding_of`, `NoteResult` (with `bank/matching.py`, `note_payout` beside `resolve_exception`),
and `AccountSummary(account, balances)`; `ledger/entry.py` has `summed`, `dates.py` has
`start_of_day`, `money.divide`/`Divided` are gone, and redundant tests are trimmed.
Step 8c is done: `Payout` is a flat row type with `month` and `run_number`, `converting.py` and
`sending.py` share `FindCall` without `Sent`/`Looked` wrappers, `rails/dev_client.py` shares
`_listed`, `schedule_poll` computes its own wait, unread fields are dropped, and
`tests/payouts/support.py` shares `IN_VND`, `banked`, `book`, `their_transfer`, `release`, and
`send_unasked`.
Step 8d is done. Refund and dispute histories share the store's readers and records.
`order_by_attempt` finds the disputed order, and `try_entry` books a refund payment or its
return. Returns read straight into `ReturnRequest` and `ReturnUnits`. An unknown line
has no free units, so it gets `more_than_left`. Each quantity is still checked before
summing so a negative quantity cannot cancel a positive one on the same line.
Step 9 is done. `booked_account` (`shipments/store.py`) reads a shipment's carrier account,
and `new_request` gives a request its number and key in the insert. Matching an invoice line
reads its account with the line. The worker makes the `EffectRun`, and the tuple
`EFFECT_CONSUMERS` tells the two kinds of consumer apart. `tests/shipments/support.py` has
`release_events` and `labels_at_the_carrier`. The reports' medium findings (`live_prices`, the
empty success records, a wider `expect`, `test_a_price_in_another_currency…` and the wake tests)
were left.
Step 10 is done. `content_sha256` (`markets/records.py`) encodes `MarketSet` with deterministic
`msgspec.json.encode` (`PerLine` and `PerParcel` are tagged `msgspec.Struct`s so they stay
distinct), fixing the live route service hash bug. `markets/source.py` decodes all 20 CSVs into
`msgspec.Struct`s and shares `_known` and `_place_known`. `tax/explain.py`, `markets/store.py`,
`markets/load.py`, `markets/rules.py` (`places_of`), `markets/changes.py`, `tax/line_rates.py`,
`duties/lookups.py` and `scripts/markets.py` (now validating through `mor.markets.source.parse`
and sharing `scroll_table`, `status_cell`, `exponent`, `chained_rate` and domain enums) are
simplified, and redundant tests in `tests/markets` and `tests/tax` are trimmed.
Step 11 is done. `mor.dev_vendors.answers` shares `ErrorAnswer`, `error_response`, `read_json`
and `fake_page`; `mor.dev_vendors.webhooks` shares `PushHow`, `sign` and `push_signed`;
`mor.dev_vendors.connection` shares `next_number` and `new_id`. `psp.py`, `carrier.py`,
`rail.py`, `bank.py`, `duty.py`, `shop.py`, `carrier_invoices.py` and `migrate.py` read rows
straight into answer `Struct`s with `fetch_one`/`fetch_all`/`one_row`/`maybe_value`, decode
faults with `msgspec.convert(taken, Fault | None)`, share `PushBody` in `shop.py`, default
`_CutLine` and combine the refund loops in `psp.py`, and drop the redundant fault matches in
`carrier.py`. `public_ids.py` and `sealed.py` are trimmed, `seed.py` keeps the prod guard in
`lock_seed` alone and sends setup through `tell_fakes` and `FakeCall`, and `tests/test_seed.py`
and `tests/dev_vendors/test_carrier_fake.py` drop the redundant checks. Report 12's A14
(unknown-flavour 404 guards), A16 and B3 (statement-count traps for the pinned seeds), B1 and
B2 (decisions) and T3 were left.
Step 12 no longer waits for the demos of `plan-demo.md`, so that they verify the simplified
code. It is split by report (12a, 12b). Step 12a is done: `service_of` (`quote/shipping.py`)
finds a service of a load, `set_kyb_state` returns nothing, `LockedCart` is a `NewType`, and
tests have `fake_carrier` (`tests/helpers.py`), `request_to` (`tests/quote/fixtures.py`), and
`quoted_checkout`, `left`, `set_kyb` and `psp_says` (`tests/storefront/support.py`). Report 07's
uncertain findings (B) were left.
**Next is step 12b.** Nothing blocks it.

## Decisions

Not done, though they save lines:

- The fact decoder as a table (05, about 128): pyright would no longer catch a missing type.
- One bare uuid for `Aggregate.id` (05, about 26): the typed-id check refuses the widening from
  each domain id, and the union takes them as they are.
- `writing(...)`, one context manager for connect and transaction (09, about 175): it hides
  transactions from the candidate rule `reads-inside-transaction`.
- Adapters for the handler wrappers in `main.py` (11, about 400): indirection the house rules
  refuse.
- One record for each fake's database, clock and client (12, about 380): a function takes
  what it needs.
- The numbering's series per country (01, about 20) and automatic payout approval (03, about
  13): unused now, but the designs describe them.
- `open_connection` positional (11, about 200): it only lets the formatter join lines.

Alike in every domain, and still not shared. The tables differ and SQL is literal, so one
version would take table names or callbacks:

- `store_inbox` (six, 65 to 89 % the same), the step, event and decision inserts, and
  `_mark_sent`, `_set_request` and `_finish` per request table.
- `complete_poll` and `apply_event`: what follows the shared first lines is each domain's rule.
- The call, answer and `FindCall` records of each vendor call, and the webhook handlers.
- The two lines that take an amount through `fx_position`: with `post` and `negated` (step 5)
  they are two short lines.
- The fuzzers' actions and checks: refunds, returns and disputes share theirs already, and the
  others have only `fetch_all` with a query of their own in common.

Done:

- The market hash comes from `msgspec.json.encode` (08, about 150). Every stored hash changes
  once, so the next load is a new set. It fixes the hash bug.
- `_get` and `_post` in `main.py` (11, about 190).

## Steps

One step per session. Each ends with the full checks; a step that touches a fuzzed flow also runs that
flow's fuzzers on the bigger budget (`.ai/rules/commands-and-tests.md`).

To show that a change leaves the fuzzers' draws alone, compare a copy of the tree from before
with one from after, each with its own cluster and `PYTHONPATH`: for a state machine the
trace (`HYPOTHESIS_PROFILE=replay SOAK_EXAMPLES=60 REPLAY_TRACE=<file>`, a fixed
`PYTHONHASHSEED`), with `cmp`; for a concurrent run a hash of the steps of `_one_run` on a few
seeds, from a scratch test beside the others. A concurrent run's steps hold the SQL text, so a
reworded query can change the hash and not the draws.

### 1. The bugs and the tests that cannot fail

Tier: heavy — payments, the bank and market data, each fix with a test that failed first.

The bugs in the reports, save the market hash.

Done.

### 2. Shared helpers in the conventions

Repo: conventions

Tier: heavy — a shared package, and the soak check must keep seeing every fuzzer.

`fuzz_check.replay.run_rounds` and `fuzz_check.parallel_run.run_seeds` (00 test harness, A1, A4), with
`soak.py` recognising callers of both; `hidden(name, value)` in `html-builder` (09).
fruggals, news-check and recruitment have the same shapes.

Done. Conventions d73d9dc.

### 3a. The concurrent runs

Tier: heavy — concurrent runs, whose draws must not change.

00 test harness, A1, A2, A11 and A12, and the false alarm of a payment released after a worker
cancelled it.

Done.

### 3b. The flow fuzzers and the other tests

Tier: heavy — fuzzers, whose draws must not change.

00 test harness, A3 to A10 and A13.

Done.

### 4. Search across the domains

Tier: heavy — it decides what the steps after it share, on money flows too.

Each layer read through all domains: vendor calls, what comes in, storage, entries, pages,
fuzzers. No readers were needed: the best pairs were read in full, and scripts counted
the rest over the whole tree.

Done.

### 4b. A list reader in the conventions

Repo: conventions

Tier: heavy — a shared package, and the checks that read its callers must learn it.

`all_values(conn, sql, params, value_type: type[T]) -> list[T]`, beside `one_value` in
`postgresql_kit.rows` and `rows_sync`, and in `sqlite_kit` alike: every row's one column, in the
query's order, each checked against `value_type`. More than one column raises, and so does a
null, as a list of values has no place for it. pyright refuses a `NewType` as `type[T]`, so an
id is read as `uuid.UUID` and wrapped at the call, as with `one_value`.

What lists the readers by name has to learn it, each with a case in its tests: the ast-grep
rules `connection-parameter-first` and `no-sql-composition`, and, if a list of a closed column
read as `str` is to be found, `typed_checks/rows.py`. The row-order check finds a reader by its
`LiteralString` parameter, so there only a case is added. `storage.md` names the readers too.

Done. Conventions 162f7b0.

### 4c. One-column lists read by it

Tier: light — one pattern over 89 reads; a codemod script.

80 private records have one field and only list reads use them: 11 in `src`, 69 in tests. The
record goes, and `[row.id for row in rows]` becomes `[OrderId(found) for found in …]`. About
380 lines less, 50 of them in `src`. A check that only compares the list with `[]` wraps
nothing. Not these: a field that may be None (`decided_by` in `catalog_checks.py`), `_Asked`
(`test_payment_runs.py`) and `_Tracked` (`test_shipment_flow_fuzz.py`), which are used as
records too. The fuzzers' draws stay, as a list keeps its order and length.
`all_values` raises `TypeError` on a null, so a column that may be NULL keeps its record.
A read whose rows nobody uses, only locked (`catalog/forgetting.py`, `catalog/quantities.py`),
may take `all_values` too.

Done.

### 5. What the domains share

Tier: heavy — money flows and duplicate guards.

- `may_send` (`messaging/guard.py`), `answer_to` (`mor/vendor_calls.py`), `post`
  (`ledger/entry.py`), `negated` (`money/amount.py`), `currency_of` (`money/currency.py`) and
  `quoted_rate` (`markets/store.py`) replace the copies in the domains.
- Accounts are read with intervals straight into the public record. The PSP's keeps its row,
  as `methods` is a tuple there, and the shop's for its sealed fields.
- `read_…` raises for an id of ours, `find_…` beside it returns None for one from outside, and
  `lock_merchant` raises.
- A call that never left puts its request back to what it was before that call, everywhere.

Left as it was: `invoice_entry` (`carrier_invoices/entries.py`) keeps its own loop. A line's number
is part of what `record_entry` compares, and `post` would swap a credit note's lines.

Done.

### 6. Staff pages

Tier: standard — report 09 gives each function and its home.

`grid`, `{id:uuid}` routes, `back_to`, `posted_form`, `hidden`. The bank and settlement pages
are the most alike (`render_accounts`, 84 %), and `grid` takes nearly all of that.
`whole_number` (`forms.py`) reads a typed number; `order_return_form.py` and the carrier case
pages still do it by hand. Needs step 2 for `hidden`. Look at the pages in the browser before
and after.

Done.

### 7. API, shop admin and buyer pages

Tier: standard — step 6's functions again, then 10 and 11.

What touches the shop admin's sign-in waits for step 9 of `plan-storefront.md`.

Done.

### 8a. Payments, PSP, orders and invoices

Tier: heavy — money flows.

Report 01, less what step 5 took (`may_send`, `create_psp_account`, `lock_order`). Verified
with full checks and soak-budget `payment-flow`, `order-flow`, `payment-runs` and `order-runs`.

Done.

### 8b. Settlement, bank, ledger, money and db

Tier: heavy — money flows.

Report 02, less what step 5 took (`post`, `negated`, `bank/accounts.py`). Check
`settlement-flow` and `settlement-runs` on the soak budget.

Done.

### 8c. Payouts and rails

Tier: heavy — money flows.

Report 03, less what step 5 took (`rails/accounts.py`). Check `payout-flow` and `payout-runs`
on the soak budget.

Done.

### 8d. Refunds, disputes and returns

Tier: heavy — money flows.

Report 00 (`00-refunds-disputes-returns.md`), less what step 5 took. Check `refund-flow`,
`refund-runs`, `return-flow`, `return-runs`, `dispute-flow` and `dispute-runs` on the soak
budget.

Done.

### 9. Shipments, carrier invoices, messaging

Tier: standard — 04 and 05 say what changes, less what step 5 took.

Done.

### 10. Markets, tax, duties and the script

Tier: standard — 08, with the CSV reading by msgspec that `README.md` plans.

It fixes a bug: `_canonical_lines` (`markets/records.py`) leaves a route's `service` out of the
hash, so a changed live route is "unchanged" and never loads. Write its test first. The script is
checked against its old version as `.ai/rules/commands-and-tests.md` says.

Done.

### 11. Fake vendors and the seed

Tier: standard — mostly records copied into identical ones.

12. An item that changes how many statements a fake runs shifts the pinned seeds of
the shipment and return runs: the report marks them.

Done.

### 12a. Storefront, checkout, merchants, quote

Tier: standard — 07, less what step 5 took.

Done.

### 12b. Shops, catalog and the shop admin's sign-in

Tier: standard — 06, less what step 5 took (`lock_merchant`), and report 10's item 10 (`shops.py`).

Check `connecting-flow`, `catalog-flow`, `shop-runs` and `confirming-runs` on the soak budget.
Then delete this plan, its line in `docs/README.md` and `docs/simplify-survey/`.
