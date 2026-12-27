# Plan: paying merchants (slice 9)

Its design moves to `design-payouts.md` as it is built, and the documents it changes are
rewritten with the step that builds each part.

## Where this stands

Steps 1 to 6 are built and not deployed. Step 6 added the flow machine, the concurrent
runs and a pinned race (`design-payouts.md` §11; the bugs planted for each check are in
`design-replay.md`), with the soak targets `payout-flow` and `payout-runs`. **Next: step 7**,
which waits on nothing: the answer below only adds to it.

**For the owner**, found by the fuzzer: money that a polled rail sends back after 30 days,
and that our bank shows without a reference, cannot be put right by a person
(`design-payouts.md` §10, open). Proposed: a person can look again at a paid transfer too.
If agreed, step 7 builds it, and the exception for it in
`tests/flow/payout_checks.py` (`unasked`) goes.

What step 7 has to know:

- `/staff/payouts` has the in-transit table and a payout's page has what our bank showed.
- An unexplained rest (a bank's charge) has no write-off: it stays in transit, shown.
- A new form or fact of payouts joins the flow machine, and the people of the concurrent
  run where two may press it at once. The first soak shows whether their budgets reach the
  rare milestones.

What prod has to know:

- It has no `payout_currency` rows and no rail account: both come with the real rail, whose
  account must hold money before a payout is sent, and needs a `rail_bank_account` row per
  currency: without one its movements stay in transit.
- Airwallex's docs do not say how long it keeps a key, so its `convert_guard` is chosen when
  its module is built.
- Real rates are loaded by hand, and those in `docs/markets/` are older than 5 days: a
  merchant paid in another currency than it prices in waits until someone loads new ones,
  at the run and again when its payout converts.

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

Built: `design-payouts.md` §10.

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

Done.

### 6. The fuzzers

Tier: heavy — a state machine and a concurrent run over money.

Runs beside refunds, returns, disputes and bank credits. After every step: no order is
released twice, no payout exceeds `payable`, and the fake paid each key once. After
draining: every in-transit account is zero unless a fault says otherwise. Each check is
seen to fail on a planted bug, one of them the two-statement read of §2.

Done.

### 7. The merchant's API and the rest of the pages

Tier: standard — the API's conventions exist.

§7, and `merchant-contract.md`, `README.md` and the other documents brought up to date.
