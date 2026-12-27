# Paying merchants

Status: what is built of slice 9: which orders are safe to pay, and what of a merchant's
balance is payable (`mor.payouts`, `/staff/payouts`). Nothing is paid out yet: the run, the
rail, converting and the bank's side are designed in `plan-payouts.md` and move here as
they are built.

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
carrier differences. A trigger refuses a `merchant_payable` line on an entry without one,
as `build_entry` does.

Then, per merchant and currency, all from the ledger:

```
owed       = the balance of merchant_payable
held       = the sum, over orders that are held, of what each still has there,
             counted only where that is above zero
payable    = owed − held
```

- A held order whose deductions exceed its price lowers `payable` at once, as term 22 of
  `merchant-contract.md` says. One that is merely held never pays for another.
- **`owed` and `held` are read in one statement**, so from one snapshot. In two, a
  refund committing between them could be missed in one and counted in the other, and we
  would pay too much.
- Refunds still take no merchant lock. One that commits after the snapshot is the same
  as one made just after the payout.

**The staff pages** only read: `/staff/payouts` has every merchant's owed, held and payable
amounts per currency, and `/staff/payouts/{merchant}` each order with every reason that
holds it.
