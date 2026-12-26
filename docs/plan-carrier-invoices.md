# Plan: carrier invoices (slice 7)

What is left to build of `design-carrier-invoices.md` (§ below is that
document), in order. One step per session.

## Where this stands

Steps 1 to 4 are built: a file uploaded on `/staff/carrier-invoices` is stored,
read and booked whole as owed; each line that names a label of ours is matched and
clears what we held; a person decides each difference, links a line that names no
label of ours or takes it as ours. **Next: step 5**, the fuzzers, which ends the
slice. No decision is open.

The shipment fuzzers step 5 builds on ran clean in the nightly soak of
26-Dec-2026, on `b2f6239`.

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

`mor.carrier_invoices.attribution` says what a merchant is charged or given back
(pure), `decisions` decides, `matching.link_line` and `take_line` are for a line
nothing explains. The rules are in §6. The tests, through the pages, are in
`tests/carrier_invoices/test_deciding.py`.

Done.

### 5. The fuzzers

Tier: heavy — a flow machine and a concurrent run.

- `UNFUZZED` in `tests/test_coverage_ledger.py` lists the flows built without a
  fuzzer: each moves to `FUZZED`, and the list goes. The handlers of step 4 are
  among them: the machine decides, changes a decision, links and takes through the
  pages, as a person does.
- What step 4 adds to the invariants of §9: `carrier_variance` equals the
  differences and the taken lines, less `passed_on_minor` of the decisions in
  force; a line is matched or taken, never both; a merchant's balance moved by the
  sum of `merchant_amount_minor` in force.
- The concurrent run adds a line linked or taken while its shipment's label is
  recorded, and a charge changed while a credit that rests on it is decided. Bugs
  to plant: the match without the lines' locks or without its second read, `decide`
  without the shipment's lock, no cap on a credit.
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
