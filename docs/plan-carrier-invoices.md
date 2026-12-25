# Plan: carrier invoices (slice 7)

What is left to build of `design-carrier-invoices.md` (§ below is that
document), in order. One step per session.

## Where this stands

The design is decided and nothing is built. **Next: step 1.** No decision is
open.

Before step 1, look at the first nightly soak on `53601c0` or later
(`docs/README.md`, "To check first"): steps 2 and 5 build on the shipment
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

- The fake (§8): `POST A/invoices` cuts the two files from its own rows, with
  every scripted fault; `GET A/invoices/{number}` downloads one. Tables in
  `migrations_fake/`.
- The records of an invoice, its lines and charges, and `decode_invoice` in the
  carrier's module, returning a typed record or a typed error; rounding per
  charge (§3).
- The columns come from the design's §2. Amounts, signs and dates inside a real
  file are not known: what the fake assumes is said in its docstring.
- Tests: the decoder's properties (§9), and each fault of the fake read back.

### 2. Import: upload, store, book what we owe

Tier: heavy — a money flow with new tables.

- `carrier_invoice_inbox`, `carrier_invoice`, `carrier_invoice_line`,
  `carrier_invoice_charge`, `carrier_invoice_conflict` (§3), on the shape shared
  in `mor.vendor_inbox`.
- The account kind `carrier_suspense`, and the entry per invoice (§4).
- `/staff/carrier-invoices` with the upload and the list of invoices and
  conflicts. `mor.web.forms.read_form` reads URL-encoded forms only: an upload
  is multipart, read by Starlette with `python-multipart`, which the shared list
  allows and this project does not have yet (`uv add`). Give the upload a size
  limit and keep the `same_origin` guard.
- `carrier_invoice_line_received` is sent, with no consumer until step 3.
- Tests: the same file twice, two files with one invoice, the same number with
  other content, a total that does not add up, a credit note, an unreadable file
  storing nothing.

### 3. Match a line and clear what we held

Tier: heavy — concurrency and money.

- `carrier_invoice_line_match`, a consumer of `carrier_invoice_line_received` and
  `shipment_label_booked`, under the shipment lock; the clearing rows with their
  unique index; the entry per line at the quote's rate (§5).
- What we held, per group, is a pure function of the paid quote option. It must
  agree with what `src/mor/orders/posting.py` booked at capture: a test compares
  the two for drawn quotes.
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

- `carrier-invoice-flow` and `carrier-invoice-runs` with the invariants of §9,
  each with a milestone floor and a soak target, the flow with a replay target
  too.
- Each invariant is seen to fail on a planted bug, no shipment lock and no unique
  index among them.
- Then the slice is built: `design-carrier-invoices.md` describes what exists,
  `docs/README.md` moves slice 7 to Built, and this plan goes.
