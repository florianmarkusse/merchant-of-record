# Plan: refunds, returns and disputes (slice 8)

What is left to build of `design-refunds.md` (R below) and `design-disputes.md`
(D), in order. One step per session.

## Where this stands

The design is decided. Steps 1 to 7 are built: the fake PSP refunds and settles them,
`mor.refunds` owes, asks, books and tries again, a second capture included, its
settlement lines are booked, and each refund of an order has its credit note. A
merchant starts one through the API, and the buyer, staff and sandbox pages show it
(R §9). The refund fuzzers run over all of it (R §11). An order is cancelled before
pickup by the merchant, the buyer or staff (R §7), under the shipment and carrier
invoice fuzzers. The market data says what a carrier does with a parcel it cannot deliver
and which services carry a return, a merchant sets through the API what happens to
returned goods, and a person of ours refunds a parcel lost, returned or destroyed (R §8),
under the shipment fuzzers. **Next: step 8a.** Returns are
designed down to their tables (R §8), and no decision blocks a step. What is still
open in the merchant's contract (`merchant-contract.md` §2) is a talk of its own and
changes no step here.

Before a fuzzer step, look at the last nightly soak: steps 8 and 9 build on the shipment
fuzzers, whose first night with cancelling and with parcels that never arrive is the one
after 26-Dec-2026, steps 9 and 13 on the refund ones.

**`plan-storefront.md` is built beside this one**, in another worktree. Its step 8
changes the refund reasons, so never run it at once with step 8 here. Both add
migrations: take the next free number after a rebase on `origin/main`, and look again if
the push has to rebase, as git sees no conflict between two files with one number.

Known from steps 1 to 7 (what says step 8 is for 8a, and for 8b where it names a page):

- `Wiring` in `tests/payments/support.py` draws `refunds` and `partial_refunds`; the
  fake's `refund` operation takes the call faults and `balance_short`. A pending refund
  ends only by `POST A/refunds/{id}/release`, which the sandbox page sends too.
- `try_again` takes the newest try the person saw (`seen`) and answers `TriedSince` when
  there is a newer one: a fuzzer's person passes it, stale at times.
- What people read of refunds is `mor.refunds.review`. A waiting settlement line shows
  on its refund's staff page, not on its account's.
- Step 8: the order page's refunds are `_refunds` in `mor.web.order_html`; its
  page states come from `_refund_pages` and `_cancelled_pages` in
  `tests/web/page_states.py`.
- Step 8: `what_applies` in `mor.merchants.return_settings` gives the choice for a
  buyer's country, and why; it needs the services that go there, from `return_services`
  in `mor.quote.returning`. Every row of `return_services.csv` is a placeholder, so on
  prod every buyer keeps the item. A choice's row in `merchant_return_choice` has an id
  that its record leaves out: a return that names the choice it went by needs it there.
- Step 8: the fake carrier books no label from a buyer's country yet.
- Step 8: `recent_shipments` and `mor.refunds.undelivered` take only an order's first
  shipment (`sequence = 0`), so a lost return is on no staff list until it is added.
- Steps 8 and 9: `tests/flow/undelivered_actions.py` checks that a parcel had not arrived
  when it was refunded as lost or undeliverable, and that the staff list is right. Its
  checks read all shipments of an order: a return's have to be left out.
- Step 8: a buyer too late to cancel is sent to the merchant by `_too_late` in
  `mor.web.order_html` and `post_cancel` in `mor.web.order_pages`: the return starts
  there. `shipment_cancellation` is of any shipment, so a return's label can be
  cancelled by it, but `shipment_cancel_refund` refunds the order: a return has to be
  left out of it.
- The checks about cancelling are `tests/flow/cancel_checks.py`, the actions
  `cancel_actions.py`. The fake scans one label of a shipment, as one parcel goes by
  one; it refuses to cancel that one.
- Shipping goes back with an order's last unit: what depends on it, such as
  `_release_held` in `mor.refunds.requests`, is reached only by refunding all units.
- The refund tests share `tests/refunds/support.py`. The fake cuts no batch under
  `SMALLEST_PAYOUT_MINOR`, so a test that refunds much needs a second payment.
- What the refund fuzzers share is `tests/flow/refund_actions.py` (`Refunding`, the
  PSP's and the staff's actions, `drain_refunds`) and `refund_checks.py`. `late` names
  the refunds a call reached after we gave up on it: only those may be paid twice.
- Steps 9 and 13: a concurrent run's start takes the payment that leaves something due
  last, as taking the next one runs whatever is due. A pair that must meet is a milestone
  of its own, or a dropped lock goes unseen. Walk to rare cases in one rule: random steps
  alone reached six of the refunds' milestones in under 1 run in 100.
- A second capture whose line came before its news keeps the exception
  `not_captured`, and its fee stays in `psp_clearing`.
- Step 8 adds `refund.return_id`.
- Step 11: `request_refund` holds the attempt's lock where the check for an open
  dispute goes.

Known from reading the code:

- `mor.shipments.flow.create_shipment` takes the service from the paid quote and the
  shipper from the merchant's ship-from. A return has neither, nor a market service
  from a buyer's country: every service in `docs/markets/services.csv` starts
  in VN.
- The conversion fee a capture collects is in `fx_fee_collected` (`FxFeeCollected`), apart
  from our margin. The merchant never bears it on a refund or a lost dispute (R §4, D §3),
  so steps 2 and 11 take it from there, not from `merchant_payable`. Where we bear the
  loss it stays, as the merchant keeps its price and is paid.
- `invoice.order_id` is unique, so a credit note is a table of its own.

## How a step is done

- Read first: the design, `.ai/rules/commands-and-tests.md`, and the conventions'
  `testing.md`, `storage.md`, `postgresql.md` and `messaging.md`; with a fuzzer
  `fuzzing.md`, with pages `web.md`, for the port and fakes `vendors.md`.
- The code to follow: `mor.payments` (an effect with a guard, a transition table),
  `mor.settlement.store` (lines), `mor.carrier_invoices.decisions` (a bearer, the
  merchant's currency), `mor.shipments.flow` (a label and its cancel).
- What a new thing has to join: a database enum `mor.db.enums`; an id `mor.ids`; a
  string code `ast-grep/rules/typed-domain-codes.yml`; a function that sends facts
  `tests/test_coverage_ledger.py`; a fact version its recorded schema; a page
  `tests/web/page_states.py`; a fuzzer `deploy/soak.toml`.
- A migration is applied to `mor_dev` and `mor_sandbox` once it is pushed.

## Steps

### 1. The fake's refunds, and the port

Tier: heavy — the plan's first step, and it sets the records all others use.

R §10 for the PSP: the refund calls in every mode and fault, their events by webhook
and poll, `refund_guard` on the account; `create_refund` and the lookup in the port,
registry and client; decoding. Nothing of ours uses it yet.

Done.

### 2. The refund, its amount and its entries

Tier: heavy — a money flow with new tables.

R §3 to §5 without settlement: tables, the pure amount and bearer, the request under
the order's lock, `psp_refund_create`, events, trying again, a failure after success,
the second capture. Started from tests only. A line's share includes its share of the
conversion fee, and the parts still add up to what the capture collected.

Done.

### 3. Refunds in settlement, and the credit note

Tier: heavy — money and a gapless series.

R §5 (settlement) and §6. The fake cuts refund rows.

Done.

### 4. Refunds through the API and the pages

Tier: standard — the design names each page and route.

R §9 for refunds: the API, the staff pages, the order page and credit note as page and
PDF, the sandbox page.

Done.

### 5. The refund fuzzers

Tier: heavy — a flow machine and a concurrent run.

R §11 for refunds, each check seen to fail on a planted bug.

Done.

### 6. Cancelling before pickup

Tier: heavy — concurrency between a booking, a cancel and a scan.

R §7, with the fake's `NotCancellable` and `by_hand`, the API, staff and buyer
requests, and the shipment fuzzers extended. "Held and never billed" leaves out a
cancelled shipment. Until step 8 a buyer's request that comes too late is refused.

Done.

### 7. What carriers can return, and what merchants choose

Tier: heavy — new market data with a service from the buyer's country, and a new event
kind through tracking.

R §8: the carrier data with `unknown` where no source says, the merchant's setting and
its API, the event kind and milestone `destroyed`, the staff list of lost and
undeliverable parcels with its confirmed refund.

Done.

### 8a. Returns: the flow

Tier: heavy — a new aggregate over shipment and refund.

R §8, started from tests only: the tables and facts, asking, deciding, the label and the
fake carrier's part in it, when to refund, closing and opening again, the cause
`return_label` decided by itself. `shipment.ship_from_id` and `receiver_address_id` are
`NOT NULL`, its CHECK gives every delivery a return window, and `book_again` compares the
ship-from with the service's origin: none of these fits a return.

- `variance_decision` has a CHECK that names the causes a merchant can bear, as
  `merchant_caused` does: `return_label` joins both. `decide` takes the case's shipment
  under its lock, which `match_shipment` holds when it opens the case.
- `_uncleared` in `mor.carrier_invoices.matching` reads what the order's option holds
  for any shipment of the order: for a return it has to be nothing, or its bill clears
  the outbound parcel's money.
- `move_tracking` in `mor.shipments.tracking` is where the first scan's fact goes, and
  gives every delivery a window by `return_window_days`. `next_poll` ends at a delivery
  only by its window. The preview in `mor.shipments.corrections` derives the window too.
- `ask_cancel` takes any shipment's id, from the staff page too: it refuses a return's.
- The fake's `BookBody` refuses fields it does not know, so the original export
  declaration joins it, the port's `BookRequest` and `dev_client` together. Its tracking
  script follows the receiver's first line, for a return the merchant's address.
- New enum values go in a migration of their own, before the one that uses them
  (`0059`, `0060`).

### 8b. Returns through the API and the pages

Tier: standard — the design names each page and route.

R §9, still to build: the buyer's two steps, the API, the staff pages.

### 9. The return fuzzers

Tier: heavy — a flow machine and a concurrent run.

R §11 for returns, beside the cancelling the shipment fuzzers have.

### 10. The fake's disputes, and the port

Tier: heavy — it sets the records the last steps use.

D §1, §5: opening, money, evidence, accepting, settlement rows, decoding.

### 11. Disputes and their money

Tier: heavy — money flow and concurrency with refunds.

D §2 and §3: the aggregate, its entries, settlement lines, no refund while one is
open, who bears a loss.

### 12. Evidence, the pages and the API

Tier: standard — the design names them.

D §4, and the staff pages with the decision form.

### 13. The dispute fuzzers

Tier: heavy — a flow machine and a concurrent run.

D §5. Then the slice is built: both designs describe what exists, `docs/README.md`
moves slice 8 to Built, and this plan goes.
