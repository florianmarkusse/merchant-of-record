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
in the conventions (d73d9dc). Nothing is deployed. **Next is step 3**.

## Decisions

Not done, though they save lines:

- The fact decoder as a table (05, about 128): pyright would no longer catch a missing type.
- `writing(...)`, one context manager for connect and transaction (09, about 175): it hides
  transactions from the candidate rule `reads-inside-transaction`.
- Adapters for the handler wrappers in `main.py` (11, about 400): indirection the house rules
  refuse.
- One record for each fake's database, clock and client (12, about 380): a function takes
  what it needs.
- The numbering's series per country (01, about 20) and automatic payout approval (03, about
  13): unused now, but the designs describe them.
- `open_connection` positional (11, about 200): it only lets the formatter join lines.

Done:

- The market hash comes from `msgspec.json.encode` (08, about 150). Every stored hash changes
  once, so the next load is a new set. It fixes the hash bug.
- `_get` and `_post` in `main.py` (11, about 190).

## Steps

One step per session. Each ends with the full checks; a step that touches a fuzzed flow also runs that
flow's fuzzers on the bigger budget (`.ai/rules/commands-and-tests.md`).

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

### 3. The test harness

Tier: heavy — fuzzers and concurrent runs, whose draws must not change.

First a false alarm of the harness: `the_psp_releases_a_payment` (`tests/concurrent/actions.py`)
reads the waiting payments and then releases one, which a worker may have cancelled in between
(`psp_payment_abandon`); the fake answers `not_waiting` and the run fails. The nightly soak can
meet it. `test_settlement_runs.py` with `seed=96` shows it.

00 test harness, A1 to A13. The 12 runs' `except` also names `scheduler.Finding`, which the
shared version of A2 keeps, and `drain` takes `may_fail` for a test about a failed delivery.
Keep the replay test of each concurrent run. Split
the flow fuzzers from the concurrent runs if it outgrows a session.

How the shared helpers of step 2 are used:

- `run_seeds` is called in each test file, never in a helper: the soak check refuses it there.
- `one_run` is async and returns `parallel_run.Ended`; pinned seeds go in `pinned`.
- `TALLY.clear()` stays before `run_rounds`.
- The replay assertion (`assert_replays`) belongs in `tests/concurrent/run.py`, as its lock
  milestone is the project's own.

### 4. Search across the domains

Tier: heavy — it decides what the steps after it share, on money flows too.

The survey read area by area, so what is the same in every domain could show only by chance;
only the test harness was read across. Read one layer through all domains at a time, with
the reports at hand (their part C names candidates), before any domain is changed:

- a vendor call's life: request row, prepare, send, complete, poll, ask a person (payments,
  refunds, disputes, transfers, conversions, shipments, shops, lookups);
- what comes in: webhook, inbox, decode, unmatched, apply, and the vendor clients;
- storage: `store.py`, `accounts.py` and `review.py`, records, locks, numbers, notes;
- entries, amounts and the settling of what is owed;
- pages, forms and API answers across staff, shop, buyer and sandbox;
- the state machines, checks and actions of the fuzzers.

First compare two domains side by side in full, line by line: a layer whose best pair shares
little needs no reader. State the cost and ask the user before starting readers. For each
candidate say what the shared code must know about each caller, and count the lines with it
written. A large one gets its design here and the user's answer before a step builds it. Then
rewrite the steps below.

### 5. What the domains share

Tier: heavy — money flows and duplicate guards.

`may_send(state, guard)` (seven places, 01); `post` and `negated` in the ledger (02); one
`answer_to` for vendor calls (04, 03); accounts read with intervals (02, 03); `lock_order`,
`lock_merchant`, `read_address` and the account reads raise instead of returning None (01, 04, 06, 07);
`currency_of` (04). Everything after this builds on it.

With `may_send`, one rule for a call that never left (`Unavailable`): the request goes back to
what it was before that call, not to `not_sent`, as an earlier send without an answer may have
done the work. Refunds and payout transfers do so (`before` on their `CreateCall`, tested by
`test_a_lost_try_is_still_a_lost_one…` and `test_a_transfer_that_may_have_left…`). Payments,
disputes, conversions and shipments still write `not_sent`; nothing reads it wrongly there, so
this is for consistency and changes no result. Two things to keep in mind:

- The `UPDATE` stays one per table: a shared one would be SQL built at runtime.
- `_nothing_was_booked` (`shipments/cancelling.py`) asks for `sends <= 1` because of the old
  reset. Once shipments follow the rule, `not_sent` alone says it, and the count can go. That
  also cancels at once after two calls that never left, so it needs a test.

### 6. Staff pages

Tier: standard — report 09 gives each function and its home.

`grid`, `{id:uuid}` routes, `back_to`, `posted_form`, `hidden`. `whole_number` (`forms.py`)
reads a typed number; `order_return_form.py` and the carrier case pages still do it by hand. Needs step 2 for `hidden`.
Look at the pages in the browser before and after.

### 7. API, shop admin and buyer pages

Tier: standard — step 6's functions again, then 10 and 11.

What touches the shop admin's sign-in waits for step 9 of `plan-storefront.md`.

### 8. Payments, settlement, bank, refunds, disputes, returns, payouts

Tier: heavy — money flows.

01, 02, 03 and 00 refunds, less what step 5 took. Split by report if it outgrows a session.

### 9. Shipments, carrier invoices, messaging

Tier: standard — 04 and 05 say what changes, less what step 5 took.

### 10. Markets, tax, duties and the script

Tier: standard — 08, with the CSV reading by msgspec that `README.md` plans.

It fixes a bug: `_canonical_lines` (`markets/records.py`) leaves a route's `service` out of the
hash, so a changed live route is "unchanged" and never loads. Write its test first. The script is
checked against its old version as `.ai/rules/commands-and-tests.md` says.

### 11. Fake vendors and the seed

Tier: standard — mostly records copied into identical ones.

12. An item that changes how many statements a fake runs shifts the pinned seeds of
the shipment and return runs: the report marks them.

### 12. Shops, catalog, storefront, checkout, quote

Tier: standard — 06 and 07, less what step 5 took.

After step 9 of `plan-storefront.md` (Haravan). Then delete this plan and
`docs/simplify-survey/`.
