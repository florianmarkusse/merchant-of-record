# Paying merchants

Status: slice 9, built and not deployed: which orders are safe to pay, what of a merchant's
balance is payable, the monthly run that makes up a payout, a person's approval, the
conversions that gather its money, the rail that sends it, so far only a fake one, what
our bank shows of it, and what the merchant is told (`mor.payouts`, `mor.rails`, `mor.bank`,
`/staff/payouts`, `/v1/balance`, `/v1/payouts`).

## 1. Which orders are paid

**The payout run decides it, once a month.** Nothing is scheduled per order. One pure
function takes an order's facts and the run's `now`, and returns `Releasable` or `Held`
with every reason. The run, the staff page and the merchant's API all call it, so what a
merchant is told is what the run does.

An order is releasable when all of these hold:

| Condition | Read from |
|---|---|
| Its parcel's story is over: delivered with the return window closed and, on a polled account, polling `over`; or cancelled, or never confirmed by its merchant; or lost, returned or destroyed, with its refund booked | `shipment`, `order_confirmation`, `refund` |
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
holds it, what became of each month, what the reserve holds, and the forms of §4. The
first also lists the payouts that wait for a person, those that are late or did not arrive
(§6), and a payout has a page of its own.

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
- **Paid once**: `UNIQUE (merchant_id, month, number)` on the run and the primary key
  `order_id` on the released orders. The merchant's lock makes two runs take turns.
- **A month is run again**, under the next number, only when its payout was withdrawn
  because it no longer fitted (§6), and only while that payout's run is the month's last. The
  month's first run alone schedules the next month, so there is one chain of runs.
- A month stopped by us, or whose payout did not arrive, neither counts towards the three nor
  starts them again; one with nothing due starts them again.

## 4. Settings

Append-only, numbered under the merchant's lock, the newest in force. Staff set them on the
merchant's page; each form carries the number it showed, so a second click writes nothing.

- **Terms** (`merchant_payout_terms`): the reserve rate, 0 to 10%. There is no default, as
  the rate follows from the merchant's risk: without one nothing is paid.
- **Destination** (`merchant_payout_destination`): holder, bank, account number and
  currency. The number is encrypted (`mor.sealed`), and pages show its last four characters.
- **What paying in a currency takes** (`payout_currency`): the method, the minimum, the
  transfer fee, the rail account that sends it and the most it takes per transfer. A merchant
  can only be paid in a currency that has a row, so another currency is a row, never a branch
  in the code. A row without a rail makes up payouts that nobody can approve yet. The seed
  makes VND and USD, with made-up fees and a fake rail each.

## 5. The reserve

`reserve_hold` is what one payout held back in one currency, and `reserve_use` what a run
took out of it, because its time was over (`ended`) or against a debt (`debt`). What is left
is the difference, and all of it together is the ledger's `reserve` of that merchant.

## 6. Approval, and what becomes of a payout

```
awaiting_approval ─▶ funding ─▶ instructed ─▶ paid ─▶ returned
        │                            └──────▶ failed
        └─▶ withdrawn
```

**A person approves each payout** on its page (`/staff/payout/{payout}`), or refuses it.
`mor.payouts.approving.approve` locks the merchant, then the payout, and reads the balance
again. The run took all that was payable, so an amount below zero now is a refund, dispute or
difference since. What was decided, by whom and why is one append-only
`merchant_payout_decision`.

- **It goes where the approver saw it go.** A payout uses the destination in force when it is
  approved. The page says so if that one is newer than the payout, and the form carries its
  number: if it changed after the page was shown, nothing is approved.
- **It is withdrawn** (`merchant_payout_withdrawn`) if the balance no longer covers it or the
  merchant is now paid in another currency; the month is then run again at once. One that a
  person refuses waits for the next month, as a second run would only make it again.
- **It cannot be approved now** if the merchant is not approved or no rail sends its currency.
  It then keeps waiting. The page and the handler ask the same function.
- **Approval is final.** The rail then gathers the money (§7), and a refund or dispute that
  comes meanwhile is a deduction from the next payout, as one after the transfer is.
- **Automating it is one function.** `approval_needed` says `by_person` for everything. A
  limit per merchant would be decided there, from the payout and the terms; the run would then
  call the same `approve`, with the same checks and itself as the actor.

**The money goes back to the balance** when a payout is withdrawn or a transfer fails, comes
back or was never sent. Its orders stay released and its reserve stays held, so the next run
pays the rest without looking at either again.

```
withdrawn: the run's entry the other way round, but for the reserve
a transfer that did not arrive, in the currency paid in:
  Dr merchant_payout_in_transit:{merchant}
  Cr merchant_payable:{merchant}
```

- Withdrawn, nothing was converted or sent: each currency goes back as it was, with the
  transfer fee.
- A transfer that failed was already in the currency paid in, so that is what the merchant
  has: converting it back would book a second rate move. A transfer fee that was taken stays
  ours, as the transfer was made.

**What staff hear of without looking for it**, on `/staff/payouts`, whatever else a payout
waits for:

- **Late** (`late_payouts`): approved 3 days ago, or 7 by SWIFT, and still not ended. It
  counts from the approval, so money that is not there yet makes a payout late too. The days
  are our own choice, not a rail's promise.
- **Failed or sent back** (`not_arrived`): each transfer whose money is the balance again, at
  once, with why. It stays until a later run of that merchant paid the money out again or
  found that none is due, as until then its account may have to be mended.
- **The alert** is these two as `sql_checks` of the deploy kit, which send a Telegram message
  when one begins to fail. It comes with the deploy slice (`README.md`): until then nothing
  runs that could send it.

## 7. Gathering its money

A payout is sent from the rail's account in the currency paid in, and only whole. Every
approved payout passes through `funding`, where two consumers take turns:

- **`payout_fund`** asks the rail what the account holds, and a pure function
  (`mor.payouts.buying`) what to do about it. Enough: it writes the transfers (§9). Too
  little in all currencies together, at our reference rates: it sells nothing, staff see it
  on `/staff/payouts`, and it looks again each day or when a person says so. Otherwise it
  writes one conversion, from the currency worth most: it buys exactly what is missing, or
  sells all there is of that currency where that is less.
- **`rail_convert`** makes the conversion, and `payout_fund` looks again once it is settled:
  what is bought may arrive later, so until then we ask daily, or as often as the rail's
  `poll_interval` says.

What an earlier payout left there counts, so the money of a failed transfer is not bought a
second time.

**Two payouts never count the same money.** What other payouts were promised is taken off the
balance: transfers the rail has not confirmed, and what was bought for a payout not sent yet.
A balance is asked for outside any transaction, so each transfer or conversion written also
raises `rail_account.uses` under the account's lock. If that moved since the balance was
asked for, it is asked for again. Where the two overlap we buy too much, never too little.

**The rate** is the reference rate of the day of converting, from the market data in force.
One more than 5 days old is not used: the payout waits, as the run does (§3).

**A lost answer** meets the account's `convert_guard`, as a transfer meets `transfer_guard`
(§9): `vendor_constraint` asks again with the same key, `none` only looks for our reference.
One the rail does not show waits for a person, who asks us to look again or says that it was
never made (`given_up`); what is missing is then bought anew. Until that is known no other
payout of that account converts, nor sends in either of the two currencies.

```
requested ─▶ booked ─▶ settled ◀─ given_up, once our bank shows it (§10)
    ├──────▶ settled
    ├──────▶ refused       the next look tries another way, in the same round
    └──────▶ needs_person ─▶ booked, settled, refused or given_up
```

A conversion whose currencies or amount are not what we asked goes to a person too, and books
nothing.

**What it costs beyond the reference rate is ours.** The rail's rate, its moment and the
reference rate are stored with the conversion:

```
the conversion, at the rail's moment:
  Dr fx_position (sold)               what was bought, at the reference rate
  Dr fx_variance (sold)               what was sold beyond that; Cr if it was less
  Cr funds_in_transit (sold)          what was sold
  Dr funds_in_transit (bought)        what was bought
  Cr fx_position (bought)             the same
once the payout goes out, per currency:
  Dr fx_fee_collected                 the conversion fees left; Cr where they are below zero
  Cr fx_variance                      the same
```

- **`funds_in_transit`** is per rail account, and is what conversions moved until the bank
  shows it (§10).
- **The fee is cleared once.** What is cleared is all that is left in `fx_fee_collected` of
  the orders this merchant's payouts released. A refund after the payout gives some of it
  back, so what is left is below zero, and the next payout clears that as our cost (term 14
  of `merchant-contract.md`). `fx_variance` is then what converting cost us, less what
  buyers paid for it.

## 8. The rail

`src/mor/rails/` is a port as the PSP's is: accounts are `fake`, `sandbox` or `live`, picked by
provider in `registry.py`. An account says how we hear of a transfer (`push` or `poll`) and
has a duplicate guard for transfers and one for conversions, each `vendor_constraint` or
`none`. A CHECK refuses `compensable`: neither can be undone.

The fake (`mor.dev_vendors.rail`) offers both guards and both modes. It holds a balance per
currency, refuses what that does not cover, and converts at made-up rates less 1%, at once or
later. Its faults are an answer
lost after the work, by a timeout or an error, an error before it, and a refused account. A
transfer may be sent back at any time after it was paid, and an event may come twice, forged
or out of order. On an account without keys a transfer sent twice is two rows, which is how a
test sees that nothing was paid twice. The sandbox page puts money in an account, settles its
conversions, and has a button for each end of a transfer. Each thing it does with our money
is a pending transaction at the fake bank account named for the currency, but for a top-up;
that bank can leave the reference out, name only the rail's id, take a charge or list a
transaction twice.

## 9. Transfers

Once the money is there, `payout_fund` writes one `payout_instruction` per transfer, more
than one where the payout is above the rail's limit, each with its own idempotency key. `mor.payouts.transfers` is the pure table
of what news does to one, and what the payout is by all of them: `instructed` until every one
has ended, `paid` only if all are. If some fail, only their amount goes back.

```
requested ─▶ pending ─▶ paid ─▶ returned
    │            └────▶ failed
    └─ no answer, not found ─▶ needs_person ─ a person: it never left ─▶ given_up
```

- **`rail_transfer_create`** marks the transfer `sent`, commits, then calls. After an answer
  that never came, `vendor_constraint` sends again with the same key. `none` only looks for our
  reference, and never sends again: one the rail does not show may still be on its way, so it
  goes to a person (`needs_person`), and its money counts as sent.
- **The person** looks at the rail, then asks us to look again, or says that it was never sent
  (`given_up`), which gives the money back. The rail's news still counts after that: if it made
  the transfer after all, the money is taken again.
- **A person may look again at any transfer that went out**, also one that is paid
  (`can_look_again`): it takes long, or its money came back unseen. Also at one given up, and
  at a conversion given up (`can_look_for`): the rail may have made it after all, and the bank
  does not tell where a person linked another entry to it before. We only look for our
  reference. What the rail says counts as its news does; if that is nothing new, or it no
  longer shows the transfer, a step says so and no money moves.
- **Events** come by webhook or by polling through one path: raw bytes, then one
  `rail_event_received` per event, then applied once by the rail's event id under the payout's
  lock. `returned` heard before `paid` ends the same way. An amount that is not ours goes to a
  person.
- **An event that names no transfer of ours**, or a second one under our reference, is a
  `rail_event_unmatched` row, listed on `/staff/payouts`.
- **A polled rail is asked daily for 30 days after it paid**, as a transfer can come back. What
  comes back later shows at the bank (§10).
- Every step is a `payout_instruction_step`, with who or what made it and why. A step that
  moves money has its entry under its number.
- The account number is unsealed for the call alone. No page, log or fact holds it.

## 10. At our bank

The rail says what it did; our bank's statement shows that it happened. `rail_bank_account`
names, per rail account and currency, the bank account whose statement shows it, set once.
`bank_entry_match` (`design-payments.md` §7, the bank statement) then matches four kinds of
entry besides a PSP's payout, by reference and never by amount:

```
a transfer leaving, and its money coming back (then the other way round):
  Dr merchant_payout_in_transit:{merchant}
  Cr bank_suspense:{bank account}
what a conversion sold; what it bought is the other way round:
  Dr funds_in_transit:{rail account}
  Cr bank_suspense:{bank account}
a debit that paid a carrier, which only a person links:
  Dr carrier_payable:{carrier}
  Cr bank_suspense:{bank account}
```

- **The reference** is our id or the rail's. Ours exists before the rail hears of it. The
  rail's may reach the bank's text before it reaches us, so `rail_movement_named`, written
  where we learn it, runs the match again.
- **An entry is one thing, once.** `bank_match` has the entry as its key, names one of the
  four, and takes each side of a transfer or conversion once. A transfer that left twice
  leaves two candidates, so both wait for a person.
- **The bank can know more than we do**: a transfer or conversion that a person gave up
  leaves after all, or money comes back after a polled rail was last asked (§9). The match
  writes `bank_showed_transfer` or `bank_showed_conversion`, and we ask the rail. Its answer,
  never the bank's entry, moves the transfer or books the conversion.
- **A conversion given up that the rail made otherwise than asked** stays given up, with
  why: its payout went on without it. Its entries stay in transit for a person.
- **A person links** what names nothing, on the bank page, to what the account still
  expects on that side. Money coming back is offered only where the rail said that it did.
- **What does not clear**: once a payout is over and the bank showed all of it, both
  in-transit accounts are zero. `/staff/payouts` lists each that is not, with what the bank
  has still to show and what nothing explains, such as a charge. There is no write-off yet.

- **What neither tells us, a person finds.** Money that a polled rail sends back after the 30
  days, and that our bank shows without a reference, is an unexplained credit. A person who
  sees it at the rail has us look again at the paid transfer (§9), and can then link it.

## 11. Testing

- The rules of release, the decision, buying and the transfer's table have property tests
  (`tests/payouts/test_*_properties.py`).
- The flow machine (`payout-flow` in `tests/flow/test_payout_flow_fuzz.py`) and the
  concurrent runs (`payout-runs` in `tests/concurrent/test_payout_runs.py`) share their
  actions and checks (`tests/flow/payout_actions.py`, `payout_checks.py`), beside those of
  refunds, disputes, settlement and the bank.
- After every action: an order a payout released was owed that much, with every refund that
  released it taken off, and is released once; no payout takes more than was payable; its
  parts and its transfers add up to it, and it stands as they do; the reserve and the
  in-transit accounts are what the rows say; the rail made each payment once; and an entry
  that names a movement by the rail's id is matched, or a fact that runs the match waits.
- After draining: every payout ended as the rail has it, every in-transit account is zero,
  and each merchant has one run scheduled. A currency is left out of the first two where
  the bank hid what an entry was, took a charge, or a person said what an entry is. In the
  drain a person looks again only at what came back after the last poll and is matched to
  nothing: any other the rail or the bank has to tell us of.
- Whoever gives up a transfer that the rail makes after all may have to say so: a polled
  rail does not tell, and the bank may name an id we never learned. The drain has a person
  who looks at the rail and links it.
- A concurrent run starts at a scene: two payouts gathering at one account, a run beside the
  refund of a return, two people at one payout, a person giving up or linking as the bank
  shows the movement, and the rail's id beside the bank's entry.
- The run beside a refund is also pinned, stopped after each number of turns
  (`tests/payouts/test_run_beside_refund.py`): §2's one statement split in two fails it.
- The planted bugs each check was tried on are in `design-replay.md`.

## 12. What the merchant is told

- **`GET /v1/balance`**: per currency what is held, payable (below zero: owed to us) and in
  the reserve. It asks what the run asks (§1, §2), so it is what a run would find now.
- **`GET /v1/payouts`** (`mor.payouts.told`): the newest first, 12 at a time. Our own steps
  before the money arrives are all `processing`, so they can change without the API changing.
- **Per currency** a payout shows what its `orders` came to, what was there from `earlier`,
  what went to the `reserve`, and what was `paid`. The first two less the third is what was
  converted. `earlier` is deductions from orders paid before, and money that came back: from
  the reserve, or from a payout that was withdrawn or did not arrive.
- **Per order** it shows what the payout paid for it, stored as the run read it, and every
  sale, refund, dispute and carrier difference in the ledger. One made after the payout
  counts in a later one, as `earlier`.

## 13. Not built, and what prod needs

- Prod has no `payout_currency` rows and no rail account: both come with the real rail, whose
  account must hold money before a payout is sent, and needs a `rail_bank_account` row per
  currency: without one its movements stay in transit.
- Airwallex's guards are read in its docs when its module is built. They do not say how long
  it keeps a key, which decides its `convert_guard`.
- Real rates are loaded by hand, and those in `docs/markets/` are older than 5 days: a
  merchant paid in another currency than it prices in waits until someone loads new ones, at
  the run and again when its payout converts.
- Not built: objecting to a deduction (term 26 of `merchant-contract.md`), a merchant that
  leaves (28), collecting a negative balance (27, shown and taken from the next sales),
  a write-off of what stays in transit, the self-billed document a Vietnamese merchant needs
  (it waits for the adviser), and telling the merchant (`payout_paid`, the notify slice).

Compliance, named and not answered: whether paying merchants needs a licence, and whether
export proceeds may arrive in VND (`merchant-contract.md` §2).
