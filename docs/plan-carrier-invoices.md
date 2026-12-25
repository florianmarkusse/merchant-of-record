# Plan: carrier invoices (slice 7)

What is left to build of `design-carrier-invoices.md` (§ below is that
document), in order. One step per session.

## Where this stands

Steps 1 and 2 are built: a file uploaded on `/staff/carrier-invoices` is stored,
read by `carrier_invoice_decode` and booked whole as owed. No line is matched yet,
so all of it sits in `carrier_suspense`. **Next: step 3.** No decision is open.

Before step 3, look at the first nightly soak on `53601c0` or later
(`docs/README.md`, "To check first"): steps 3 and 5 build on the shipment
fuzzers.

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

- `carrier_invoice_line_received` names the account and the line, and has no
  consumer yet (`consumers_for`). A line read before this step has no delivery, so
  the migration appends one for each, or such a line is never matched.
- A line can have no charges, or charges that sum to zero: no entry then.
- `carrier_invoice_line` has no index on `tracking_number` yet; the match from
  the label's side needs one.
- `carrier_invoice_line_match`, a consumer of `carrier_invoice_line_received` and
  `shipment_label_booked`, under the shipment lock; the clearing rows with their
  unique index; the entry per line at the quote's rate (§5).
- What we held, per group, is a pure function of the paid quote option. It must
  agree with what `src/mor/orders/posting.py` booked at capture: a test compares
  the two for drawn quotes.
- The fake's freight, fuel and demand surcharge are what its rate call answers, so
  a clean cut leaves no `carriage` difference for a quote priced by that call. Its
  duty, import tax and fee for paying duties are its own and will differ.
- `variance_case` is opened in the same transaction (§6). Nothing decides one yet.
- `carrier_invoice_line_matched` is sent.
- Tests: the properties of §9, a second bill, a cancelled label, a line before its
  label, two currencies and one.

### 4. Decide who bears a difference

Tier: heavy — entries on a merchant's balance.

- `variance_decision` and its entries, a changed decision reversing the one
  before, the cap on credits, the CHECK on causes (§6).
- A line without a shipment: linked to one, which runs step 3's match, or taken as
  ours.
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
- Each invariant is seen to fail on a planted bug, no shipment lock and no unique
  index among them.
- Then the slice is built: `design-carrier-invoices.md` describes what exists,
  `docs/README.md` moves slice 7 to Built, and this plan goes.
