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
  05. Reports 06 to 12 were not, save the bugs named below: a step checks its own first.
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
  rule) or `test_money_taken_without_an_order…` (it cannot fail: fix it).

## Bugs found on the way

Seen in the code or by running it:

- `checkout/addresses.py`: `\d` accepts Thai numerals. The phone's CHECK wants `[0-9]`, so the buyer
  should get an error page; a postcode is stored as typed.
- `markets/records.py`, `_canonical_lines`: a route's `service` is left out of the hash, so a
  changed live route is "unchanged" and never loads.
- `bank/inbound.py`: the newest bank page is picked by comparing inbox ids, which `AGENTS.md` forbids.
- `payments/inbound.py`, `apply_event`: an event with another payment id than the stored one is applied.
- `payments/attempts.py`, `record_payment`: asserts on something a PSP can cause.

Reported, not checked by a second reading:

- `scripts/markets.py check` refuses a law change entered ahead (08).
- The loader accepts two landed rates with one key (08).
- A NUL in an API text field or an address reaches PostgreSQL: a 500 (10).
- "²" in a staff number field, and an unknown shipment id, give a 500 (09).
- "1 days" in transit (11).

Tests that check less than they say: `drain` in `tests/payments/support.py` ignores failed
deliveries; the 11 concurrent runs do not catch `scheduler.Finding`, so a deadlock has no
last steps; `test_booking.py` redelivers nothing; `test_transfer_properties.py` ends in
`or once == PAID`; `test_shop_pages.py:394` counts too few tables; `test_every_fact_decodes_back…` can miss a
record.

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

Check the reported ones first. Split it if the payment and bank fixes need a design. The
market hash is fixed in step 10.

### 2. Shared helpers in the conventions

Repo: conventions

Tier: heavy — a shared package, and the soak check must keep seeing every fuzzer.

`fuzz_check.replay.run_rounds` and `fuzz_check.parallel_run.run_seeds` (00 test harness, A1, A4), with
`soak.py` recognising callers of both; `hidden(name, value)` in `html-builder` (09).
fruggals, news-check and recruitment have the same shapes.

### 3. The test harness

Tier: heavy — fuzzers and concurrent runs, whose draws must not change.

00 test harness, A1 to A13. Needs step 2. Keep the replay test of each concurrent run. Split
the flow fuzzers from the concurrent runs if it outgrows a session.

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

### 6. Staff pages

Tier: standard — report 09 gives each function and its home.

`grid`, `{id:uuid}` routes, `back_to`, `posted_form`, `hidden`. Needs step 2 for `hidden`.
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

### 11. Fake vendors and the seed

Tier: standard — mostly records copied into identical ones.

12. An item that changes how many statements a fake runs shifts the pinned seeds of
the shipment and return runs: the report marks them.

### 12. Shops, catalog, storefront, checkout, quote

Tier: standard — 06 and 07, less what step 5 took.

After step 9 of `plan-storefront.md` (Haravan). Then delete this plan and
`docs/simplify-survey/`.
