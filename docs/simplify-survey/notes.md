# Verified so far (parent's notes; readers' line estimates)
## Pilot: refunds/disputes/returns ~-340, harness ~-1125. Rejected: no_units in request_refund, deleting
refund_state property test, deleting no-order-no-note test (fix it: passes with its branch broken).
Test fixes: tests/payments/support.drain ignores Failed; 11 concurrent runs miss scheduler.Finding (BaseException).
Shared pkg: replay.run_rounds, parallel_run.run_seeds (soak.py must recognise both).
## 1 payments/psp/orders/invoices: src ~-200, tests ~-95 (high); medium src -60, tests -50. 262k tokens.
Checked by reading: may_send in 7 places (messaging/guard.py; keep the comments' reason; disputes' NONE branch
does _end), record_payment->replace, lock_order never None, FindCall.operation unread, decode_inbox tail x3.
Not checked: flat Invoice/CreditNote, dev_client _events_page, create_psp_account RETURNING, test items.
Bugs to raise: apply_event ignores a differing provider_payment_id; record_payment asserts on one (vendor can cause).
User decision: invoices/numbering.py generality (-20) is by design in design-payments §6.
## 3 payouts/rails: src ~-87 high, -26 med-high, -30 medium (interval -> timedelta CONFIRMED on psycopg); tests ~-70. 283k tokens.
Checked: Sent/Looked wrappers, _PayoutRow, _RunRow, _AccountRow, after_status, complete_create vs complete_convert.
User decision: approval_needed "automatic" branch (-13) is deliberate in design-payouts §6. Fix test_transfer_properties.py:37 (`or once == PAID`).
## 4 shipments/carriers: src ~-183, tests ~-190 high. 332k tokens.
Checked: _account x3, CustomsLine=CustomsItem, two _party fns, new_request, answer_to copies. tracking number UNIQUE only per carrier account.
Fix test_booking.py:153 (claims redelivery, does none; `SELECT 1` as a count).
Deletions CONFIRMED by mutation: test_converting lost_conversion, test_polling met_again, shipping_price other_currency,
test_rounding divide tests (with money.divide), test_bank second half, settlement booked_as_reported, ledger zero_balance.
## 2 settlement/bank/ledger/money/db: src ~-225, tests ~-150 (+-58 test_transaction, medium: relies on the kit's own tests). 285k tokens.
Checked: _post x4, payout key, note results, book_fee x3, divide only in shop_prices.
BUG confirmed by reading: bank/inbound.py:109 orders pages by inbox_id (AGENTS.md: no decision reads an order from an id).
## 5 carrier invoices/messaging: src ~-120 high, ~-185 medium (decode table -128 loses a pyright check; user decision); tests ~-22. 339k.
Checked: run_effect args, AggregateId one use, _still_open. test_two_aggregates deletion CONFIRMED by mutation.
## 6 shops/catalog: src ~-230, tests ~-74. 357k. ## 7 storefront/checkout/merchants/quote: src ~-171, tests ~-143. 344k.
Not yet checked by the parent beyond what is said here. lock_merchant is in both 6 and 7 (count once, ~-12).
BUG confirmed by running: checkout/addresses.py \d accepts Thai numerals (phone CHECK [0-9]; postcode has none). Page path not run.
Marketplace test deletion (test_storefronts.py:149) CONFIRMED by mutation both ways.
## 8 markets/tax/duties: src ~-169, scripts ~-245, tests ~-30 high; medium source.py msgspec ~-350; hash change needs a decision.
