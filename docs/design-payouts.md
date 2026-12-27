# Paying merchants

Status: what is built of slice 9: which orders are safe to pay, what of a merchant's
balance is payable, and the monthly run that makes up a payout (`mor.payouts`,
`/staff/payouts`). A payout waits for approval and nothing is sent yet: the rail,
converting and the bank's side are designed in `plan-payouts.md` and move here as they are
built.

## 1. Which orders are paid

**The payout run decides it, once a month.** Nothing is scheduled per order. One pure
function takes an order's facts and the run's `now`, and returns `Releasable` or `Held`
with every reason. The run, the staff page and the merchant's API all call it, so what a
merchant is told is what the run does.

An order is releasable when all of these hold:

| Condition | Read from |
|---|---|
| Its parcel's story is over: delivered with the return window closed and, on a polled account, polling `over`; or cancelled; or lost, returned or destroyed, with its refund booked | `shipment`, `refund` |
| No return is open: none `requested`, and none `approved` that is not refunded yet | `return_request`, `refund` |
| No dispute is open, and a lost one has a bearer decided | `dispute`, `dispute_decision` |
| Its money reached our bank: its capture's settlement line is booked and that PSP payout is matched to a bank credit | `settlement_line`, `bank_match` |

- A decided loss also ends a parcel that never arrived and a return not refunded: the
  dispute took what a refund would have given back, so none follows.
- A cancelled order whose refund was never booked stays held, whatever a dispute says: the
  merchant sent nothing, so it is not paid for it.
- An order that a payout has taken stays released. A refund, dispute or carrier difference
  that comes later is a deduction like any other.

**Why no entry moves an order's money from pending to available.** It would make every
deduction ask whether its order was released, under the order's lock, so refunds, disputes
and carrier decisions would each lock a second aggregate (`design-architecture.md` §4). It
would also need checks scheduled again whenever a window moves. A run that looks once needs
neither.

## 2. How much: the order on its entries

`journal_entry.order_id` names the order of captures, refunds, dispute decisions and
carrier differences, and `payout_run_id` the run whose entry it is. A trigger refuses a
`merchant_payable` line on an entry with neither, as `build_entry` does.

Then, per merchant and currency, all from the ledger:

```
owed       = the balance of merchant_payable
held       = the sum, over orders that are held, of what each still has there,
             counted only where that is above zero
payable    = owed − held
```

- A held order whose deductions exceed its price lowers `payable` at once, as term 22 of
  `merchant-contract.md` says. One that is merely held never pays for another.
- What no unpaid order accounts for (deductions from orders paid out before, what the
  reserve gave back) is the `rest`: payable in full, or a debt. The query sums it, so the
  page and the run read only the orders not paid out yet one by one.
- **`owed` and `held` are read in one statement**, so from one snapshot. In two, a
  refund committing between them could be missed in one and counted in the other, and we
  would pay too much.
- Refunds still take no merchant lock. One that commits after the snapshot is the same
  as one made just after the payout.

**The staff pages**: `/staff/payouts` has every merchant's owed, held and payable amounts
per currency. `/staff/payouts/{merchant}` has each unpaid order with every reason that
holds it, what became of each month, what the reserve holds, and the forms of §4.

## 3. The monthly run

`merchant_payout_due` is a scheduled fact, one per merchant and month, due on the 1st at
00:00 UTC. The merchant's first destination schedules the first one, as before it there is
nowhere to pay; each run schedules the next once it is over. The consumer
`merchant_payout_run` locks the merchant, asks a pure function (`mor.payouts.deciding`),
and writes in one transaction. In order:

1. It stops if the merchant is not approved (`not_approved`) or nobody set its reserve
   (`no_terms`).
2. Reserve holds whose 120 days are over go back to the balance.
3. If the balance is worth less than nothing, the reserve covers it, the oldest hold first,
   as far as it goes (`nothing_due`).
4. The reserve is held back: the merchant's rate times what the newly released orders add,
   per currency, rounded down.
5. If what is left is below the minimum, it is `carried_over`: no order is released and
   nothing is held back. After three such months the next one pays anyway, less the
   transfer fee, unless the fee takes all of it.
6. Otherwise it writes the payout (`payout_made`), its orders and its entry.

```
what the reserve gives back (2 and 3):
  Dr reserve:{merchant}
  Cr merchant_payable:{merchant}
the payout, per currency of the balance:
  Dr merchant_payable:{merchant}            what is payable; Cr where it is a debt
  Cr reserve:{merchant}                     what we hold back
  Cr fx_position                            the rest, where it is paid in another currency
and in the currency paid in:
  Dr fx_position                            that rest, converted
  Cr merchant_payout_in_transit:{merchant}  what we send
  Cr transfer_fee_collected                 the fee, for a payout below the minimum
```

- **One payout takes every currency**, so a debt in one is set off against another. The
  balance and the reserve stay in the currencies of the merchant's prices.
- **The rate is our reference rate** (the ECB's, and the State Bank of Vietnam's for VND),
  from the market data in force on the day of the run, stored with each part of the payout.
  The merchant gets its price's full worth, as the cost of converting was passed on to the
  buyer (term 39). Each currency is rounded half to even; the rest stays in `fx_position`.
- **A rate more than 5 days old is not used.** The run then waits (`waiting_for_rate`),
  writes nothing else and looks again each day; staff see it. The next month is scheduled
  only once this one is over, so it cannot overtake it. A balance in the currency it is paid
  in needs no rate.
- **Paid once**: `UNIQUE (merchant_id, month)` on the run and the primary key `order_id` on
  the released orders. The merchant's lock makes two runs take turns.
- A month stopped by us neither counts towards the three nor starts them again; one with
  nothing due starts them again.

## 4. Settings

Append-only, numbered under the merchant's lock, the newest in force. Staff set them on the
merchant's page; each form carries the number it showed, so a second click writes nothing.

- **Terms** (`merchant_payout_terms`): the reserve rate, 0 to 10%. There is no default, as
  the rate follows from the merchant's risk: without one nothing is paid.
- **Destination** (`merchant_payout_destination`): holder, bank, account number and
  currency. The number is encrypted (`mor.sealed`), and pages show its last four characters.
- **What paying in a currency takes** (`payout_currency`): the method, the minimum and the
  transfer fee. A merchant can only be paid in a currency that has a row, so another
  currency is a row, never a branch in the code. The seed makes VND and USD, with made-up
  fees.

## 5. The reserve

`reserve_hold` is what one payout held back in one currency, and `reserve_use` what a run
took out of it, because its time was over (`ended`) or against a debt (`debt`). What is left
is the difference, and all of it together is the ledger's `reserve` of that merchant.
