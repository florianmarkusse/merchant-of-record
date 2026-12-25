# Plan: carrier invoices (slice 7)

What is left to build of `design-carrier-invoices.md` (§ below is that
document), in order. One step per session.

## Where this stands

Steps 1 to 3 are built: a file uploaded on `/staff/carrier-invoices` is stored,
read and booked whole as owed; each line that names a label of ours is matched,
clears what we held, and leaves an open `variance_case` per difference. No page
shows matches or cases yet, and nobody can decide one. **Next: step 4.** No
decision is open.

Before step 4, look at the first nightly soak on `53601c0` or later
(`docs/README.md`, "To check first"): step 5 builds on the shipment fuzzers. It
had not run yet when step 3 was built.

## How a step is done

- Read first: the design, `.ai/rules/commands-and-tests.md`, and the
  conventions' `testing.md`, `storage.md` and `postgresql.md`; for steps 1 to 3
  and 5 also `messaging.md`, for a step with a fuzzer `fuzzing.md`, for one with
  pages `web.md`, for step 1 `vendors.md`.
- The code to follow is the bank's: `src/mor/bank/` (inbox, decode, a match run
  from both sides, `bank_suspense`), `src/mor/web/staff_bank.py`, `tests/bank/`.
  For rounding a vendor's amount and keeping its exact value:
  `src/mor/settlement/entries.py`.
- What a new thing has to join: a database enum `mor.db.enums`; an id `mor.ids`;
  a string code `ast-grep/rules/typed-domain-codes.yml`; a function that sends
  facts `tests/test_coverage_ledger.py`; a page `tests/web/page_states.py`; a
  fuzzer `deploy/soak.toml`.
- A migration is applied to `mor_dev` and `mor_sandbox` once it is pushed
  (`AGENTS.md`).

## Steps

### 1. The fake's invoices, and reading them

Tier: heavy — the plan's first step, and it sets the records all others use.

The fake is `mor.dev_vendors.carrier_invoices` (its docstring lists the faults and
what it assumes of a real file), the records are in `mor.carriers.port`, the
decoder in `mor.carriers.dev_client`.

Done.

### 2. Import: upload, store, book what we owe

Tier: heavy — a money flow with new tables.

`mor.carrier_invoices` holds the inbox and decoder (`inbound`), the entry
(`entries`) and what the page lists (`review`); the page is
`mor.web.staff_carrier_invoices`. The tests' setup, with cuts at the fake and files
made by hand, is `tests/carrier_invoices/support.py`.

Done.

### 3. Match a line and clear what we held

Tier: heavy — concurrency and money.

`mor.carrier_invoices.clearing` says what a line clears (pure), `matching` finds
the shipment and books it, `entries.line_entry` is the entry. The tests that start
from a paid order and end in the ledger are in
`tests/carrier_invoices/test_line_matching.py`; drawn paid quotes are in
`tests/payments/paid_quotes.py`.

Done.

### 4. Decide who bears a difference

Tier: heavy — entries on a merchant's balance.

- `variance_decision` and its entries, a changed decision reversing the one
  before, the cap on credits, the CHECK on causes (§6).
- A line without a shipment: linked to one, which runs step 3's match, or taken as
  ours.
- `match_shipment` finds a shipment's lines by tracking number and asserts it is
  `labelled`. A linked line may name no number, or an extra label of a shipment
  that never got one of its own: it needs a way in of its own to `_book_line`,
  which takes the actor already, and a rule for whether it clears.
- A line can also be unmatched because no rate of the quote's load links its
  currency to the buyer's. Linking it cannot work, so the page says why.
- The merchant's entry uses the rate of §5. `carrier_invoice_clearing` has it only
  when the line cleared something: otherwise ask `chained_rate` as `match_shipment`
  does, from the invoice's currency, then inverted.
- `variance_case` and `carrier_invoice_line_match` have no index for the pages yet.
- The pages of §7: one invoice, the open cases with the single and the bulk form,
  held and never billed, the balances per carrier. The sandbox page cuts an
  invoice and hands over the file.
- Tests: two people deciding one case, a decision changed twice, a credit above
  what the merchant was charged, and the browser smoke suite over each page.

### 5. The fuzzers

Tier: heavy — a flow machine and a concurrent run.

- `UNFUZZED` in `tests/test_coverage_ledger.py` lists the flows built without a
  fuzzer: each moves to `FUZZED`, and the list goes.
- Two files with the same invoices in another order deadlock when the decoder
  drops its sort by number: one more bug to plant.
- `carrier-invoice-flow` and `carrier-invoice-runs` with the invariants of §9,
  each with a milestone floor and a soak target, the flow with a replay target
  too.
- Without the shipment lock, the primary keys turn a double match into a failed
  delivery that is tried again, so the ledger still comes out right: the concurrent
  run has to fail on a `Failed` result, as the race in `test_line_matching.py` does.
- Each invariant is seen to fail on a planted bug, no shipment lock and no unique
  index among them.
- Then the slice is built: `design-carrier-invoices.md` describes what exists,
  `docs/README.md` moves slice 7 to Built, and this plan goes.
