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
under the shipment fuzzers. Returns are built in `mor.returns`, with the API and the
buyer's and staff pages (R §8, §9), under a flow machine and concurrent runs of their own
(R §11). The fake PSP has disputes, and the port reads and answers them (D §5). Disputes
are followed in `mor.disputes`: their money, who bears a lost one, their settlement lines,
and the refunds that wait for them (D §2, §3). Staff answer and decide on them on their
pages, and merchants read them and send us text through the API (D §4).
**Next: step 13**, the last. No decision blocks a step. What is still
open in the merchant's contract (`merchant-contract.md` §2) is a talk of its own and
changes no step here.

Look at the first nightly soak after 26-Dec-2026: it is the first with cancelling, with
parcels that never arrive and with `return-flow`, `return-runs` and `return-replay`, whose
budgets are from short runs. Step 13 builds on the refund fuzzers.

**`plan-storefront.md` is built beside this one**, in another worktree. Its step 8
changes the refund reasons, which returns share: whichever comes second rebases on the
other. Both add
migrations: take the next free number after a rebase on `origin/main`, and look again if
the push has to rebase, as git sees no conflict between two files with one number.

Known from steps 1 to 12:

- `decide_dispute` (`mor.disputes.decisions`) and `decide_answer` (`mor.disputes.answers`)
  take the number the person was shown as the next: a fuzzer's person passes it, stale at
  times.
- An answer (`dispute_answer`) ends by the PSP's reply and never moves the dispute. What to
  check of it: one on its way at most, evidence taken once for the inquiry and once for the
  dispute, and on `none` never sent twice (`sends`). `tests/disputes/test_answers.py` has
  each guard and fault by hand.
- What disputes add to `tests/test_coverage_ledger.py` stands under `DISPUTES_COME_NEXT`:
  step 13 gives each a fuzzer, and the constant goes.
- What a dispute left undone is on the staff list (`refunds_left_out`, `waiting_lines` in
  `mor.disputes.review`). Of a partly disputed payment the rest is not refunded either, as
  units go back whole.
- A cancelled order's money held for its carrier is released with its last unit, so it
  stays held where a lost dispute took the payment.
- The fake pays nothing out while a batch is below zero: a dispute test that settles needs
  other payments (`other_payments` in `tests/disputes/support.py`).
- The test market charges no conversion fee; `with_setup` takes a `market` that does.
- What the bank does at the fake is `POST A/payments/{id}/dispute` and
  `A/disputes/{id}/release`; `tests/payments/test_psp_disputes.py` drives all of it, with
  helpers in `tests/payments/psp_calls.py`. The sandbox page sends them too.
- The fake refuses a refund while a dispute is open. A refund of ours asked just before
  one opens then ends as a `failed` try, with `disputed`: a person tries it again.
- Without keys, evidence sent again after a lost answer is refused `already_submitted`,
  which says it arrived; an acceptance sent again is refused `not_open`, which does not
  say who ended it.
- `Wiring` in `tests/payments/support.py` draws `refunds` and `partial_refunds`; the
  fake's `refund` operation takes the call faults and `balance_short`. A pending refund
  ends only by `POST A/refunds/{id}/release`, which the sandbox page sends too.
- `try_again` takes the newest try the person saw (`seen`) and answers `TriedSince` when
  there is a newer one: a fuzzer's person passes it, stale at times.
- What people read of refunds is `mor.refunds.review`. A waiting settlement line shows
  on its refund's staff page, not on its account's.
- The order page's refunds are `_refunds` in `mor.web.order_html`; its
  page states come from `_refund_pages`, `_cancelled_pages` and `_return_pages` in
  `tests/web/page_states.py`.
- `what_applies` in `mor.merchants.return_settings` gives the choice for a
  buyer's country, and why; it needs the services that go there, from `return_services`
  in `mor.quote.returning`. Every row of `return_services.csv` is a placeholder, so on
  prod every buyer keeps the item.
- What the return fuzzers share is `tests/flow/return_actions.py` and `return_checks.py`:
  the rules of any snapshot, and `check_returns_drained`. A new way to refund units shows
  there as `owes` and `units_free`, worked out from the rows. A run that asks a dispute
  about an order with a return needs them beside its own.
- `correct_as_shown` (`tests/flow/correction_actions.py`) and `FakeLabel`
  (`fake_labels.py`) serve the shipment and the return fuzzers.
- A concurrent run that starts at a scene (`tests/concurrent/test_return_runs.py`) has the
  two that must meet due at once, and each scene is a milestone. A race found by chance
  got a scene of its own, as its planted bug then went unseen for 90 runs.
- A serial machine runs in rounds, until each milestone was reached 100 times: one below
  2 in 100 costs hours, so the deep start draws what is rare.
- A step that holds a row and updates it twice has its foreign keys checked, which locks
  what it names (`docs/design-architecture.md`, "One step locks one aggregate"): a table
  of step 10 that a step locks before its children is locked `FOR NO KEY UPDATE`.
- `ask_cancel` refuses a return's label.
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
- Step 13: a concurrent run's start takes the payment that leaves something due
  last, as taking the next one runs whatever is due. A pair that must meet is a milestone
  of its own, or a dropped lock goes unseen. Walk to rare cases in one rule: random steps
  alone reached six of the refunds' milestones in under 1 run in 100.
- A second capture whose line came before its news keeps the exception
  `not_captured`, and its fee stays in `psp_clearing`.

Known from reading the code:

- The conversion fee a capture collects is in `fx_fee_collected` (`FxFeeCollected`), apart
  from our margin. The merchant never bears it on a refund or a lost dispute (R §4, D §3),
  so both take it from there, not from `merchant_payable`. Where we bear the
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
cancelled shipment. A buyer's request that comes too late is offered the withdrawal (step 8b).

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
`return_label` decided by itself.

Done.

### 8b. Returns through the API and the pages

Tier: standard — the design names each page and route.

R §9 for returns: the buyer's two steps, the API, the staff pages.

Done.

### 9. The return fuzzers

Tier: heavy — a flow machine and a concurrent run.

R §11 for returns, beside the cancelling the shipment fuzzers have.

Done.

### 10. The fake's disputes, and the port

Tier: heavy — it sets the records the last steps use.

D §1, §5: opening, money, evidence, accepting, settlement rows, decoding.

Done.

### 11. Disputes and their money

Tier: heavy — money flow and concurrency with refunds.

D §2 and §3: the aggregate, its entries, settlement lines, no refund while one is
open, who bears a loss.

Done.

### 12. Evidence, the pages and the API

Tier: standard — the design names them.

D §4, and the staff pages with the decision form.

Done.

### 13. The dispute fuzzers

Tier: heavy — a flow machine and a concurrent run.

D §5. Then the slice is built: both designs describe what exists, `docs/README.md`
moves slice 8 to Built, and this plan goes.
