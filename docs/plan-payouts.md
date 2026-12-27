# Plan: paying merchants (slice 9)

Its design moves to `design-payouts.md` as it is built, and the documents it changes are
rewritten with the step that builds each part.

## Where this stands

Step 1 is built and not deployed: `mor.payouts` (`release`, `balance`),
`mor.web.staff_payouts`, `journal_entry.order_id` with its trigger (migration `0073`, to
apply to `mor_dev` and `mor_sandbox` once pushed). **Next: step 2**, which waits on the
owner's answer to §9: which exchange rate counts.

What step 2 has to know:

- An entry of a payout is on `merchant_payable` and is no order's. The trigger
  (`ledger_check_entry`) and `build_entry` refuse it until they also take a payout's id.
- `merchant_balance` reads every order the merchant ever had. Once payouts take orders, the
  released ones are summed in the query instead of read one by one, in the same statement.

It builds terms 20 to 23, 25, 38 and 39 of `merchant-contract.md`: a monthly payout of
the orders that are safe to pay, less a reserve, through a fake rail, followed until our
bank shows the money gone.

## 1 and 2. Which orders are paid, and how much

Built: `design-payouts.md`. The run asks `mor.payouts.balance.merchant_balance`, whose
`Releasable` orders are the ones it takes.

## 3. The run

`merchant_payout_due` is a scheduled fact, one per merchant and month, due on the 1st at
00:00 UTC; each run schedules the next. The run locks the merchant, then in one
transaction:

1. stops, recording why, if the merchant is not approved (KYB) or has no destination;
2. gives back the reserve holds whose 120 days are over;
3. finds the releasable orders and `payable`;
4. if `payable` is negative, takes from the reserve, oldest hold first, as far as it goes;
5. holds back the reserve: the merchant's rate times what the newly released orders add;
6. if what is left is below the minimum, records `carried_over`: no order is released and
   no reserve is held. After three in a row it pays anyway, less the transfer fee;
7. otherwise writes the payout, its orders and its entry.

```
Dr merchant_payable:{merchant}            what leaves the balance
Cr merchant_payout_in_transit:{merchant}  what we send
Cr reserve:{merchant}                     what we hold back
```

Where the merchant prices in another currency than it is paid in, what we send goes
through `fx_position` at the rate of §5. The balance and the reserve stay in the
currencies of its prices, and one payout takes them all, so a debt in one is set off
against another.

`UNIQUE (merchant_id, month)` on the run and `UNIQUE (order_id)` on the released orders
are the guards; the merchant's lock serializes a run with an approval.

## 4. The payout and the rail

```
awaiting_approval ─▶ instructed ─▶ paid ─▶ returned
        │                 └──────▶ failed
        └─▶ withdrawn (it no longer fits the balance, or a person says no)
```

- **A person approves each payout** on the staff page, at the amount shown. Under the
  merchant's lock we check that the balance still covers it. If a refund has eaten into
  it, the payout is withdrawn and the run is done again with today's balance.
- **Automating it is one function.** `approval_needed(payout, terms)` says `by_person` or
  `automatic`, and answers `by_person` for everything now. Both ways call the same
  `approve`, with the same check under the lock and the actor recorded, so a limit per
  merchant later changes that function and one setting, not the flow.
- `failed`, `returned` and `withdrawn` book a reversing entry. The money is the merchant's
  balance again, its orders stay released, and the next run pays it.
- **The rail** is a port like the others: `src/mor/rails/` with `port.py`, `registry.py`
  and `dev_client.py`; accounts are `fake`, `sandbox` or `live`. It has two operations
  that move money, `convert` and `transfer`, each with its duplicate guard. On `none` a
  lost answer waits for a person and is never sent again.
- Status comes by webhook or by polling, through the one inbound path.
- A payout above the rail's limit (VND 499,999,999) goes out as several
  `payout_instruction` rows, each with its own key. The payout is `paid` once all are. If
  only some fail, only their amount is reversed.
- **The fake** offers each guard, push and poll, and these faults: an answer lost after
  the work, a refused account, a transfer returned days later, an event sent twice or out
  of order. It counts transfers per key, which proves that nothing was paid twice.

## 5. Currencies and converting

**The currency a merchant is paid in is its own setting**, whatever it prices in: VND by
local transfer or USD by SWIFT now. What a currency needs (the method, the minimum, the
most per transfer) is a row of the rail account, so another currency is a row and a rail
that serves it, never a branch in the code.

**The rate, where the two differ** (proposed, §9): our reference rate (the ECB's, and the
State Bank of Vietnam's for VND) on the day of the run, stored with the payout. The
merchant gets its price's full worth, as the cost of converting was already passed on to
the buyer (term 39). A run whose rate is more than 5 days old waits, and staff see it.

**Converting itself**: we owe VND, say, and hold the buyers' SGD, GBP and so on. Before
the transfer, the payout buys exactly what the account in its currency lacks. It sells the
currencies we hold, largest value first. If all accounts together hold too little, it
waits and staff see it; a payout is never sent in part.

```
Dr fx_position (SGD)        what was sold     Cr funds_in_transit (SGD)
Dr funds_in_transit (VND)   what was bought   Cr fx_position (VND)
```

The real rate, its source and moment are stored with the entry. The released orders'
`fx_fee_collected` is then cleared against what the conversion cost beyond our reference
rate; the difference goes to a new account, `fx_variance`, and is ours.

## 6. The bank

`bank_entry_match` learns three more things to match by reference, never by amount: the
debit of a transfer, both sides of a conversion, and the credit of a returned transfer.
Each clears its in-transit account. After a clean payout,
`merchant_payout_in_transit` and `funds_in_transit` are zero, and staff see any that are
not.

A person can also link a debit to a carrier (`Dr carrier_payable, Cr bank_suspense`).
`design-carrier-invoices.md` §11 left that for this slice.

## 7. Settings, pages and the API

- **Terms per merchant**, append-only: the reserve rate (0 to 10%), set by staff.
- **Destination per merchant**, append-only: holder, bank, account number and currency.
  The number is encrypted (`mor.sealed`), and pages show its last four digits. Staff enter
  it for now. A changed one is used only by payouts approved after it, and the approval
  page says that it changed.
- **Staff**: payouts to approve, those that failed or wait for a person, and per merchant
  the balance with every held order and why.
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

## 9. Open, before step 2

Which rate counts when a merchant is paid in another currency than it prices in? Proposed:
the reference rate on the day of the run (§5). The alternative is the rate the provider
really gave, which costs us nothing but makes the merchant pay the provider's markup.

## Steps

### 1. The order on its entries, and what is releasable

Tier: heavy — the plan's first step, and a change to the ledger.

§1 and §2: `order_id` with its trigger and backfill, the pure function, the balance in
one statement, and the staff page that shows each held order and why.

### 2. The run

Tier: heavy — a money flow with the merchant's lock.

§3 and the settings of §7: terms, destinations, the reserve and its holds, the minimum,
the payout with its orders and entry. It ends at `awaiting_approval`.

### 3. The rail and its fake

Tier: heavy — a new port that moves money, under each guard.

§4: approval, instructions, status by push and poll, failed and returned transfers. Tried
with an account that already holds the payout's currency.

### 4. Converting

Tier: heavy — exact rates and a second operation that moves money.

§5, with the conversion fee cleared.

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
