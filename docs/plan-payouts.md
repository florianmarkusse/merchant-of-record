# Plan: paying merchants (slice 9)

Its design moves to `design-payouts.md` as it is built, and the documents it changes are
rewritten with the step that builds each part.

## Where this stands

Steps 1 to 4 are built and not deployed. Step 3 added `mor.rails`, the fake rail
(`mor.dev_vendors.rail`), `mor.payouts` (`approving`, `sending`, `inbound`, `store`,
`transfers`), `mor.web.staff_payout` and the migrations `0076`, `0077` and
`migrations_fake/0027`. Step 4 added `mor.payouts.buying`, `funding`, `converting`,
`conversions` and `rates`, and the migrations `0080`, `0081` and `migrations_fake/0028`.
**Next: step 5**, which waits on nothing.

What step 5 has to know:

- `funds_in_transit` is per rail account (`rail_account_id`), and nothing clears it yet, nor
  links a rail account to the bank account its statement is of.
- The bank can find a conversion by our reference (`payout_conversion.id`) or the rail's
  (`provider_conversion_id`), stored with what was sold and bought.
- A conversion that a person gave up may have been made after all. Nothing looks at it again:
  the payout's next look counts what it bought, as that is in the balance, but it has no
  entry until the bank shows it.

What step 6 has to know:

- `payout_fund` asks for a balance outside its transaction; `rail_account.uses` is what makes
  two payouts at one account safe. Not raising it is a bug to plant.

What prod has to know:

- It has no `payout_currency` rows and no rail account: both come with the real rail, whose
  account must hold money before a payout is sent.
- Airwallex's docs do not say how long it keeps a key, so its `convert_guard` is chosen when
  its module is built.
- Real rates are loaded by hand, and those in `docs/markets/` are older than 5 days: a
  merchant paid in another currency than it prices in waits until someone loads new ones,
  at the run and again when its payout converts.

Step 6 also takes the `PAYOUT_RUNS` lines out of `tests/test_coverage_ledger.py`.

It builds terms 20 to 23, 25, 38 and 39 of `merchant-contract.md`: a monthly payout of
the orders that are safe to pay, less a reserve, through a fake rail, followed until our
bank shows the money gone.

## 1 and 2. Which orders are paid, and how much

Built: `design-payouts.md`. The run asks `mor.payouts.balance.merchant_balance`, whose
`Releasable` orders are the ones it takes.

## 3. The run

Built: `design-payouts.md` §3 to §5.

## 4. The payout and the rail

Built: `design-payouts.md` §6, §8 and §9.

## 5. Currencies and converting

Built: `design-payouts.md` §3, §4 and §7.

## 6. The bank

`bank_entry_match` learns three more things to match by reference, never by amount: the
debit of a transfer, both sides of a conversion, and the credit of a returned transfer.
Each clears its in-transit account. After a clean payout,
`merchant_payout_in_transit` and `funds_in_transit` are zero, and staff see any that are
not.

A person can also link a debit to a carrier (`Dr carrier_payable, Cr bank_suspense`).
`design-carrier-invoices.md` §11 left that for this slice.

## 7. Settings, pages and the API

- Terms and destinations, the payouts that wait for a person, a payout's own page and each
  merchant's balance are built (`design-payouts.md` §2, §4, §6). Still to do: a list of the
  payouts that failed or came back.
- **Merchant API**: `GET /v1/balance` (held, payable, reserve) and `GET /v1/payouts`, each
  payout with its orders and deductions.

## 8. Not in this slice

- Objecting to a deduction (term 26), a merchant that leaves (28) and collecting a
  negative balance (27). A negative balance is shown, and is taken from the next sales.
- The self-billed document a Vietnamese merchant needs: it waits for the adviser.
- Telling the merchant (`payout_paid` by email or webhook): the notify slice.
- Airwallex itself. Its guards are read in its docs when its module is built.

Compliance, named and not answered: whether paying merchants needs a licence, and whether
export proceeds may arrive in VND (`merchant-contract.md` §2).

Rules this applies: one aggregate per step, with the payout run as the planned exception
(`design-architecture.md` §4); facts only; no call to a vendor inside a transaction; an
append-only ledger; exact rates and named rounding; time starts work and never decides it.

## Steps

### 1. The order on its entries, and what is releasable

Tier: heavy — the plan's first step, and a change to the ledger.

§1 and §2: `order_id` with its trigger and backfill, the pure function, the balance in
one statement, and the staff page that shows each held order and why.

Done.

### 2. The run

Tier: heavy — a money flow with the merchant's lock.

§3 and the settings of §7: terms, destinations, the reserve and its holds, the minimum,
the payout with its orders and entry. It ends at `awaiting_approval`.

Done.

### 3. The rail and its fake

Tier: heavy — a new port that moves money, under each guard.

§4: approval, instructions, status by push and poll, failed and returned transfers. Tried
with an account that already holds the payout's currency.

Done.

### 4. Converting

Tier: heavy — exact rates and a second operation that moves money.

§5, with the conversion fee cleared.

Done.

### 5. The bank's side

Tier: standard — the matching there is, with new things to match.

§6, with the carrier's debit linked by a person.

### 6. The fuzzers

Tier: heavy — a state machine and a concurrent run over money.

Runs beside refunds, returns, disputes and bank credits. After every step: no order is
released twice, no payout exceeds `payable`, and the fake paid each key once. After
draining: every in-transit account is zero unless a fault says otherwise. Each check is
seen to fail on a planted bug, one of them the two-statement read of §2.

### 7. The merchant's API and the rest of the pages

Tier: standard — the API's conventions exist.

§7, and `merchant-contract.md`, `README.md` and the other documents brought up to date.
