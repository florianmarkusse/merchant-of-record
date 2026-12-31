# Refunds, cancelling and returns (slice 8a to 8c)

Status: built: the fake PSP's refunds and the port (§3, §10), the
refund with its amount and entries (§3 to §5) in `mor.refunds`, its settlement lines
in `mor.settlement.refund_lines`, the credit note (§6) in `mor.invoices`, cancelling
before pickup (§7) in `mor.shipments.cancelling`, the refund of a parcel that never
arrived in `mor.refunds.undelivered`, what carriers can return and what merchants choose
(§8), returns (§8) in `mor.returns`, and the API, pages and fuzzers of these (§9, §11).
Disputes are in `design-disputes.md`.

## 1. What this covers

Giving a buyer money back: the refund itself (8a), an order cancelled before the
carrier has it (8b), and a parcel sent back or kept (8c).

Out of scope: a real return carrier or hub (after slice 10), exchanges and store
credit, reclaiming border duty, emails to the buyer (notify), collecting a
buyer's bank details ourselves (the PSP asks for them), releasing the merchant's
money (slice 9).

## 2. What real PSPs do

Read 26-Dec-2026:

- **A refund can fail after it succeeded.** Adyen sends `REFUND_FAILED` "even a
  few days after" a success, and `REFUNDED_REVERSED` for bank methods. At Stripe
  the money returns as a new balance transaction, up to 30 days later.
- **Refunds take time.** Stripe holds a card refund `pending` while the balance is
  short, and fails it after 45 days; for other methods it fails at once. For
  PromptPay it asks the buyer for a bank account (`requires_action`). Xendit
  answers `PENDING`, `SUCCEEDED` or `FAILED`.
- **Several partial refunds** are allowed up to what was captured, where the
  method supports them.
- **The original fee is not returned** (Stripe, Xendit). A refund may cost a fee
  of its own (Adyen: a `Fee` row).
- **How long a refund's key is honoured** was not on the pages read for Adyen and
  Xendit. It is checked with the first real module, as for every guard.

Sources: [Stripe refunds](https://docs.stripe.com/refunds),
[Stripe refund object](https://docs.stripe.com/api/refunds/object),
[Adyen refund](https://docs.adyen.com/online-payments/refund),
[Adyen settlement details report](https://docs.adyen.com/reporting/settlement-reconciliation/transaction-level/settlement-details-report),
[Xendit create a refund](https://docs.xendit.co/apidocs/create-a-refund.md).

## 3. The refund

One aggregate per refund of one captured attempt, always on the account that took
the payment.

```
requested ─▶ pending ─▶ succeeded ─(the money came back)─▶ failed
    │            └────▶ failed
    └─ answer lost on a `none` guard, not found ─▶ needs_person ─ news of it ─▶ any
failed | needs_person ─ a person tries again ─▶ requested
```

- **Each try stands on its own** by that table, so its money is booked once whatever
  became of the others. The refund's state is read from its tries: one that paid, or
  may still pay, counts before the newest. So when a person tried again and the first
  try turns out to have paid, the second is not sent; and if that money then comes
  back, the second goes out.
- **The amount is computed**, from the reason and the lines and quantities, never
  typed in. The order's lock keeps the refunds together within what was captured,
  and a unit is refunded once. A failed refund keeps its units: its buyer is still
  owed them, and trying again pays them.
- **A line's share** is its goods line on the invoice and its own tax and duty. What
  the goods line holds above the merchant's price is our fees and the conversion fee,
  which the lines share by that excess.
  Shipping, and what belongs to no line, goes back with the last unit. Each
  refund is the share so far (half-even) less what was refunded before, so the parts
  always add up to the whole, whatever their order.
- **Refused before anything is written**: units that are not there or were refunded
  already, `cancelled` with units left over, units that cost the buyer nothing, and a
  part where the account gives none back (`psp_account.partial_refunds`). The PSP
  may still refuse, which is a `failed` try.
- **Try again** is the next `refund_request`, with a new key. After a lost answer
  the person first checks at the PSP: it may have paid already. The person's form
  names the newest try they saw, and is refused once there is a newer one, so a form
  sent twice never asks for two.
- **The duplicate guard** is `refund_guard` on the account, `vendor_constraint` or
  `none`, never `compensable`. The reference we send is the refund's id, the same on
  every try, so a lookup gives one refund for each try, oldest first. One whose id
  we do not know yet is taken to be of the oldest try without an answer, in a lookup
  and in an event alike.
- **The port** (`mor.psp.port`): `create_refund` answers with the refund (`pending`,
  `succeeded` or `failed`, a failure in the PSP's words) or with a refusal: not
  captured, more than is left, a part where only the whole goes back, or an open
  dispute.
  `find_refunds` is the lookup, `fetch_refund_events` the poll. A refund's events are
  records of their own and carry the PSP's refund id. A failure is one kind of event,
  before a success and after it: the state it meets tells which.
- `psp_refund_create` (effect) makes the call. News comes by the account's status
  mode, through the PSP inbox, as for payments. The transition table is pure and
  total. An event for a refund we did not ask for, such as one made on the PSP's own
  dashboard, is a `psp_event_unmatched` row for a person. One of another amount than
  ours makes the try `needs_person` and books nothing.
- A poll account is asked while a refund is pending, not after. That the money came
  back later is learned there from the settlement line (§5), which asks for the
  refund's events as a thin webhook does.
- A refund is refused, and not tried again, while the payment has an open dispute, and
  so is one that no longer fits beside what a lost dispute took. A cancelled order's and a
  return's are asked for once the dispute ends (`design-disputes.md` §2).

```
refund          id, attempt_id, order_id (empty for a capture without an order),
                number, reason, bearer, amount_minor, currency, state, what the
                merchant bears besides the goods and its rate, actor, requested_at
                UNIQUE (attempt_id, number)
refund_line     refund_id, line_no (empty for what belongs to no line), quantity,
                amounts per group; append-only
refund_request  one try: refund_id, number, idempotency_key UNIQUE, state, sends,
                outcome, provider_refund_id, detail
refund_event    what the PSP said, once by its event id; append-only
```

**Whether an order is refunded** is read from its refunds. `order_.state` stays
`paid`: a second copy could disagree.

## 4. Who bears it

The reason decides, by a table in code:

| Reason | The merchant bears | We bear |
|---|---|---|
| `withdrawal`, `defective`, `not_as_described` | everything but the tax we collected and the conversion fee, and the return label | nothing |
| `cancelled` before pickup | its price and our fees but the conversion fee | nothing |
| `lost` by the carrier | nothing: it keeps its price | everything; a person claims it from the carrier |
| `undeliverable`, returned or destroyed | everything but the tax we collected and the conversion fee | nothing |
| `out_of_stock`, a storefront order its merchant did not have or did not answer for (`design-storefront.md` §7) | as `cancelled` | nothing |
| `second_capture` | nothing | nothing: the money was never ours |

- **The merchant never bears the conversion fee.** What a refund takes off the
  balance or the reserve is held unconverted, so that much less is converted at a
  payout and the fee collected is not needed. This holds after the order was paid
  out too, as later sales or the reserve cover it. Only when a merchant that owes
  us never sells again is the fee lost, and that is ours. So a refund need not
  read the balance.
- Our margin and the PSP fee the buyer paid stay booked as ours, so the merchant
  bears them in every row but `lost` and `second_capture`. Global-e does the same.
- `undeliverable` when it is the carrier's fault is refunded as `lost`: the person
  who confirms it (§8) picks.
- **The merchant's balance may go negative.** We owe the buyer whatever it is, so a
  refund takes no merchant lock. The payout run (slice 9) reads the balance under
  that lock.

## 5. The entries

On request, keyed `refund:{refund}`, in the buyer's currency:

```
Dr tax_payable:{country}              the refunded lines' tax we collected
Dr shipping_payable, duties_payable   only when cancelled before pickup: what we
                                      held for the carrier
Dr fx_fee_collected                   the refunded lines' conversion fee, where the
                                      merchant gives back its price
Dr merchant_payable or refund_borne   the rest, by §4
Cr refund_payable:{psp account}       the refund
```

- What the merchant bears is booked in its own currency through `fx_position`: the
  goods at the exact price the capture credited, the rest at the quote's rate, in
  the currency of the order's first line, half-even, as the sum so far less what
  earlier refunds passed on. The rate, its load and the rounding are stored. A currency move stays ours, as for a carrier's difference.
- After pickup, what we held for shipping and duty stays, for the carrier's bill.
- **On cancelling, everything held for the carrier is given up**, as it carries
  nothing. The refund of the units left takes its part by the entry above. Two more
  entries take the rest, each once:
  - What earlier refunds gave back of it was borne by the merchant or by us, as the
    carrier was still owed it. It returns to whoever bore it, the merchant's part in
    its own currency at the quote's rate, keyed `cancelled:{order}`:
    `Dr shipping_payable, duties_payable, Cr merchant_payable or refund_borne`.
  - What a bill had cleared before the label was cancelled is held again, keyed
    `carrier-undone:{shipment}` (`design-carrier-invoices.md` §5).

When a try paid, keyed `refund-paid:{refund}:{request number}`:

```
Dr refund_payable:{psp account}   Cr psp_clearing:{psp account}
```

- A failure after success posts the reverse, keyed `refund-returned:…`, so `refund_payable` always says what
  buyers are still owed.
- **A second capture**, one beside the session's own or on an attempt that had ended,
  makes the attempt `captured_again`. It is booked as `Dr psp_clearing, Cr
  refund_payable` and refunded in full by itself, once per attempt, with no order. The
  buyer's page says so. A capture of another amount than the attempt's stays
  `needs_person`.
- **Settlement** has the line types `refund` (its gross negative) and
  `refund_returned`. The refund's own steps book the money; the line books only the
  PSP's fee, to `psp_fee_variance`, under the refund's lock.
  - A line names the PSP's refund id, so it is of one try. It is booked once that
    try stands as the line says: paid for a `refund`, failed for a
    `refund_returned`. A failed try is booked under both, as its money left and came
    back whichever of the two we heard of.
  - Until then it waits, and asks for the refund's events once (§3). So does a line
    whose id no try has, while a try has no answer: a lost one is found this way.
  - `refund_try_ended`, one fact for each try that paid, failed, came back or went to
    a person, runs the lines that wait. The refund's own facts would not do: a try
    can end without changing what the refund is, when another try stands for it.
  - What does not fit is an exception, as a capture's (`design-payments.md` §7): no
    refund or no try of ours, such as one made on the PSP's dashboard, is
    `unknown_reference`; a try that waits for a person is `not_refunded`.
  - A second capture's own line books its fee to `psp_fee_variance` too. One that
    came before we heard of the capture is `not_captured`, and stays so. A polled
    account hears of it only so, as its polling stops at the attempt's end: a person
    takes it from there.

New account kinds: `refund_payable` (per PSP account) and `refund_borne`.

## 6. The credit note

One per refund of an order, `credit_note` with its lines, naming the invoice, in a
series of its own (`CN`), gapless, append-only, `UNIQUE (refund_id)`. A local
consumer (`credit_note_issue`) issues it once both the refund and the invoice exist:
both facts run it, under the order's lock.
It is issued on the request, as the money is owed from then, and a failed payout to
the buyer does not undo it. Page and PDF as the invoice.

- Seller, merchant and buyer are read from the invoice, which never changes.
- Its lines are the invoice's, in the same words and with the same rate, for the
  amounts of the refund's lines: goods with the units refunded, shipping, tax,
  border. A refund holds one amount of tax for an order line; where the invoice has
  several charges for it, the amount is shared out by them. So the notes of an order
  add up to its invoice in each section, and a single charge may be a unit off
  after several partial refunds.

## 7. Cancelling before pickup (8b)

The merchant (API), the buyer (order page) or staff ask. The label is cancelled
first, and only then is anything refunded (`shipment_cancel_refund`, on
`shipment_cancelled`): every unit not refunded yet, by the reason `cancelled`.

```
labelled ─ asked ─────────────▶ cancelling ─▶ cancelled ─▶ refund
booking  ─ asked, label came ─▶     └ the carrier has it ─▶ labelled again
         ─ asked, no label is made ─▶ cancelled
```

```
shipment_cancellation   shipment_id (PK), state (asked | by_hand | cancelled |
                        too_late), who asked and when, who ended it and when
```

- **An order that still waits for its merchant has no shipment**: it is cancelled and
  refunded at once (`design-storefront.md` §7).
- **One per shipment, for good.** Asked again, by whomever, it is the same one. A
  parcel the carrier has does not come back into our hands, so `too_late` stays.
- **The carrier's word decides**: its answer to the call (`NotCancellable`), or a scan
  it already sent, which is the same answer, so then nothing is asked. That we have
  heard of no scan proves nothing. Too late, a merchant is told so, and a buyer is
  offered the withdrawal (§8), or sent to the merchant where that is not possible.
- **While a booking's answer is out the shipment stays `booking`**, as its label may
  exist. The label is cancelled once it comes; a refusal ends in `cancelled`. Only a
  booking no call of which ever reached the carrier is cancelled at once, as is a
  `label_failed` shipment.
- **Not every carrier can cancel**: ShipX's API has no such call. The account says
  so (`cancel_mode`: `api` or `by_hand`), and `by_hand` waits for a person who has asked
  the carrier. So does an answer we cannot read, and a `needs_person` shipment, whose
  carrier may hold labels it does not show. A `compensable` account is `api` (a
  CHECK), as its extra labels go by that call. A lost answer is asked for again.
- A shipment asked to be cancelled is not booked again.
- **A scan on a cancelled label** puts the shipment on the staff list until the parcel
  is `returned`. Its tracking goes on, and a polled one that stays silent for 45 days
  is over, not stopped, as silence is what it should bring.
- A carrier that has two labels of one shipment, both scanned, is for a person.
- A bill for the cancelled label clears nothing and opens a case; a bill that came
  before is undone (`design-carrier-invoices.md` §5).

## 8. Returns (8c)

**What is possible is the carrier's, what happens is the merchant's choice.**

- *Carrier data*, in the market data (`mor.quote.returning`), per service and
  destination: what happens to a parcel that cannot be delivered
  (`undeliverable.csv`: `returned`, `destroyed` or `unknown`), and which services carry
  a return from a buyer's country to where (`return_services.csv`). ShipX's documents
  disagree on the first (CON-9): their terms destroy EU duty-paid parcels, and US ones
  after 30 days, where the contract returns them. So `unknown` is a value, the same as no
  row, and is never read as `returned`. No carrier has agreed to carry returns yet:
  every such row is a `placeholder`, which prod does not count.
- *The merchant's setting* (`mor.merchants.return_settings`), per buyer country with a
  default, through the API: `keep_it`, or a return address, which may be local, a hub or
  in Vietnam. Each change is the settings whole, a new numbered version, so a country
  left out has the default again; the same again writes nothing.
- **`keep_it` applies when nothing is set, and when no service carries a return
  from that country to that address.** The API answers with what applies in each
  country we sell into, and why: `chosen`, `default`, `not_set` or `no_service`.
- The setting in force when the buyer asks is copied to the return. The buyer's
  rights never depend on it.

Most returns may end at a hub that destroys them, or with the buyer keeping the goods: to us
a hub is a return address like any other.

Why not always back to Vietnam: a single parcel costs US$15 to 40 (estimate), and is
taxed on re-import without a customs file per original export
(`research-logistics.md` §7).

```
requested ─▶ approved ─▶ (keep it) refunded at once
    │            └─▶ (send it back) a label ─ first scan ─▶ on its way ─▶ received
    │                    └─ not scanned in 30 days ─▶ closed ─ staff ─▶ approved
    └▶ rejected                    (the refund is its own record)
```

```
return_request  id, order_id, number, UNIQUE (order_id, number); reason, the buyer's
                explanation, state, choice_id (the merchant's choice it went by, empty
                when none was set), the market load that said whether a service
                carries it, whether it goes back, answer_due_at, closes_at, who
                asked and decided, when, and why it was rejected
return_line     return_id, line_no, quantity; append-only
shipment        gains return_id UNIQUE, from a buyer's address to a return choice's
refund          gains return_id UNIQUE
```

- **Stored are only our decisions**: `requested`, `approved`, `rejected`, `closed`.
  Whether it has a label, is on its way or was received is read from its shipment: a
  second copy could disagree.
- **Locks** go order, then return, then shipment. A unit is in one open return at a
  time, and one refunded already in none. The buyer's form names the number the return
  would get, so a form sent twice makes one.
- **The buyer asks on the order page**, by the link they have, without signing in
  and without JavaScript, in two steps: "Withdraw from contract here", then
  "Confirm withdrawal". EU law asks for this since 19-Jun-2026
  (`research/product-compliance/06-consumer-law-liability.md`). The request is a row
  with its moment, which never changes. Its emailed confirmation comes with notify.
- **Which units**: the buyer picks them. Where the payment gives no parts back
  (`psp_account.partial_refunds`), only all that is left, and the page says why.
- **Before the first scan the buyer is offered cancelling** (§7). When that comes too
  late, the page offers the withdrawal.
- **A withdrawal inside the window is approved by itself**, decided under the
  shipment's lock against `return_window_ends_at`. It may come before delivery. A
  parcel lost, brought back or destroyed is not returned: a person refunds it.
- **A defect claim** needs a delivery and an explanation, and the page takes one
  whatever its age, as the law's guarantee runs for years: the merchant or staff judge
  it, and one made after the payout may take the balance below zero. It is approved or
  refused, with a reason, by the merchant through the API. From `answer_due_at`, 3 days
  after the request, the merchant can no longer decide it and it is on the staff list,
  both read from that moment. Staff may decide earlier for a merchant who asks.
- **The label** is a second `shipment` of the order (`sequence` 1 and up) on the
  same booking and tracking code, by the first service of `return_services` we have an
  account for, naming the original export declaration. Its parcel is the outbound one's,
  its customs lines the returned units. It has no return window, so its polling is over
  at its delivery. An order's cancelling never touches it.
- **It is booked duty-paid** where the service allows, so nothing is asked at the door
  of the return address: duty and tax on the way back are on the carrier's bill.
- **We held nothing for it, so its bill is a difference in full**, decided as the
  merchant's by itself, with the cause `return_label`. What cannot be passed on, such as
  a credit above what it was charged, is left to a person.
- **No label can be booked**: it is on the staff list, and a person books it again or
  refunds the buyer without a return. That is offered only where the booking failed or
  waits on a person. Once the buyer is refunded, for the return or for its units
  otherwise, no label is booked and it waits on nobody.
- **When the buyer is refunded**: once the return is delivered, or 14 days after the
  request if the carrier has it by then, whichever is first; on a later pickup, at
  that pickup. A scheduled `return_refund_due` wakes the step; the lock decides.
  With `keep_it`, on approval. The refund is of the return's units not refunded since,
  and happens once.
- **The first scan is a fact of its own** for a return, whatever it says: a parcel first
  seen `in_transit` reaches no milestone, and a late pickup would wake nobody.
- **Not sent within 30 days of its label, it is closed**: nothing is refunded, the
  merchant keeps its money, and the return no longer holds up its payout. The page names
  the last day beforehand, and afterwards tells the buyer to contact us. A person can
  open it again, for 30 more days. A scheduled `return_close_due` wakes the step; a
  parcel already scanned is not closed; where a person takes its only scan back after the
  last day, the close is due again. One scanned after the close refunds nothing by
  itself: it is on the staff list, and a person opens it again. That refunds what is still
  owed of it, also where some of its units were refunded since, unless another open return
  has them. One never sent is opened again only with all its units.
- **A return parcel the carrier loses or destroys** is refunded to the buyer all the
  same, as the carrier had it, and the merchant bears that as any withdrawal. What the
  carrier pays for it goes to the merchant, once claims are built.
- **Lost and undeliverable parcels are not refunded by themselves**: they are on the
  staff list until all the buyer paid is given back, and a person confirms, as lost
  parcels turn up. The refund is of every unit left. A `lost` parcel is ours to bear. For
  one `returned` or `destroyed` the person says whose cost it is: `undeliverable`, the
  merchant's, or `lost`, ours, where it was the carrier's fault. The order's lock and then
  the shipment's hold the two together: a parcel whose status is no longer the one the
  person saw is not refunded.
- A destroyed parcel is an event kind and milestone of its own, `destroyed`, which ends
  the journey and the polling (`design-shipments.md` §7).
- A parcel delivered after such a refund is shown to staff, whatever its age, and waits
  on nobody; nothing is taken back from the buyer.

## 9. Pages and API

For refunds, cancelling, returns and parcels that never arrived:

- **API, cancelling**: `POST /v1/orders/{id}/cancel`, under an idempotency key, answers
  `asked` or `cancelled`. The order shows the same `cancellation`, or that it came
  `too_late`. A request that is too late is refused (`too_late_to_cancel`), and one in the
  moments before the order has its shipment is asked to come back. Neither uses the
  key up.
- **Buyer, cancelling**: a link on the order page while nothing is scanned, to
  `/o/{token}/cancel`, which asks to confirm, as it cannot be undone. The order page
  then says how it goes. That a merchant's own try came too late is not shown.
- **Staff, cancelling**: a shipment's page has the button, who asked, and for `by_hand`
  what to ask the carrier with a button for each answer. The list of shipments shows
  those first.
- **API, refunds**: `POST /v1/refunds` with `order_id`, `reason` and `lines` (each the
  number of an order line, 0 first, and a quantity), under an idempotency key;
  `GET /v1/refunds/{id}` (`ref_…`). The answer has the state, the amount the buyer
  gets and, once issued, the credit note's number. The order shows its `refunds`.
- **A merchant gives only the reasons that are its own**: `withdrawal`, `defective`,
  `not_as_described`. `cancelled` comes from cancelling the order, which cancels the
  label first (§7); `lost` and `undeliverable` from a person of ours who confirms
  them (§8), as we may bear those.
- **Buyer**: the order page says of each refund what goes back and where it stands. One
  that failed or needs a person reads as taking longer, with nothing for the buyer to
  do. The credit note is `/o/{token}/credit-notes/{number}`, and `.pdf`.
- **Staff**: `/staff/refunds`, those that failed or need a person first, then those that
  wait for the PSP. One refund's page has its parts, tries, events and settlement lines,
  and the button that tries it again, since a person decides that on its history.
- **API, return settings**: `GET` and `POST /v1/merchant/returns`. Sent are `default` and
  `countries`, each choice `{"type": "keep_it"}` or `{"type": "return_to", "address": …}`.
  An address is checked by the rules of its country, and a country we do not sell into is
  refused. The answer has the settings and, per country, what `applies`. No idempotency
  key: the same settings again change nothing.
- **Staff, parcels that never arrived**: the list of shipments shows them first, with a
  link to the shipment's page, where the button names what is still owed and whose cost
  it is. The page also says what the carrier does with a parcel it cannot deliver.
- **API, returns**: `GET /v1/returns` lists the merchant's returns, the newest first, 100
  at a time (`has_more`, `starting_after`), of one `state` if asked: `requested` are the
  claims to answer. `GET /v1/returns/{id}` (`ret_…`) is one. `POST
  /v1/returns/{id}/approve`, and `/reject` with the `reason` the buyer reads, take an
  idempotency key. Refused are a return decided before (`return_decided`), one past its
  `answer_by` (`answer_time_over`) and an approval with nothing left to refund
  (`refunded_already`). The order shows its `returns`.
- **Buyer, returns**: the order page lists the order's returns, each with where it stands,
  its label (`/o/{token}/returns/{number}/label.pdf`) and the last moment to send it, and
  whom to contact once it is closed. Below them it leads to `/o/{token}/withdraw`
  ("Withdraw from contract here", then "Confirm withdrawal") and `/o/{token}/claim`, each
  only while it can be asked (`may_return`). A withdrawal starts with every unit, and asks
  for no reason. A second form that names the same number but says something else is not
  taken for the first sent twice: the buyer reads so and sends it again.
- **Staff, returns**: `/staff/returns`, first those that wait on a person: a claim past its
  3 days, a label that cannot be booked, a parcel scanned after its return was closed while
  its units are owed. Then those whose parcel never came back, which wait on nobody. On a
  return's page a person decides a claim, books the label again, refunds without a return,
  or opens a closed one again. In the list of shipments, a return refunded without its
  label waits on nobody.

## 10. The fakes

- PSP: refunds that answer at once or `pending`, partial or whole only, under both
  guards; a success that fails later, a balance too short (a card's refund waits, a
  QR's fails), a refund made on its dashboard, which has the PSP's own reference, the
  usual call faults; refund rows in the settlement cut, a card's with a fee, and no
  payout while refunds leave less than the smallest one.
- Carrier: built are the refusal to cancel a label once it is scanned, a flavour
  without the call, a carrier asked by phone
  (`POST A/shipments/{tn}/cancel-by-phone`), an answer that cannot be read, events of a
  cancelled label, a parcel destroyed and one lost that turns up, and a return's label,
  which names the original export declaration and plays the tracking script its
  receiver's address picks.

## 11. Testing

- Properties: the transition tables are total; parts add up to the whole in any
  order; every entry balances; a full refund with the capture leaves the merchant
  what §4 says; decoders take any bytes.
- Flow machines and concurrent runs for refunds (built: `refund-flow` in
  `tests/flow/test_refund_flow_fuzz.py`, `refund-runs` in
  `tests/concurrent/test_refund_runs.py`).
  After every action: refunds within the capture; `refund_payable` equals what
  buyers are still owed; one credit note per refund, no gap in the numbers. After
  draining: the fake paid each refund once; `psp_clearing` clears. Only a call that
  arrives after we gave up on it may pay a refund twice, where no key holds it to its
  try's refund; a person hears of each.
- Cancelling is in the shipment and carrier invoice fuzzers
  (`tests/flow/cancel_checks.py`), as those have the bookings, scans and bills it
  meets. After every action: a cancelled order has no live label, one refund for it and
  none before its end; one kept though asked for was scanned. After draining: every
  request has its answer; a cancelled order's buyer has back all that was captured;
  nothing of it is held for the carrier; one that travels all the same is on the staff
  list, and no other.
- Parcels that never arrive are in the shipment fuzzers
  (`tests/flow/undelivered_actions.py`): a person refunds them on what they saw, twice, or
  as the parcel turns up. After every action: a parcel had not arrived when it was
  refunded as such, an order has one such refund, and the staff list names exactly those
  to decide and those that turned up since. After draining none is left to decide.
- Returns have a machine and a concurrent run of their own (`return-flow` in
  `tests/flow/test_return_flow_fuzz.py`, `return-runs` in
  `tests/concurrent/test_return_runs.py`), which start from orders whose parcels left; what
  they check is `tests/flow/return_checks.py`, the times written out again there. After
  every action: no unit is in two open returns, or refunded and in one; a return is
  refunded once, for no more than its units, by itself only after a scan and once it
  arrived or 14 days passed, by a person only where it has no label; it closes after its
  last day, unscanned; what is still to happen has a delivery that will do it; and the
  staff lists name exactly the returns that wait on a person. Why a request is refused is
  worked out beside the code. After draining: every return is refunded, rejected or
  closed, and one the carrier has is not closed with money owed. A concurrent run starts
  at a scene where two must not both win, such as a scan beside the close, or a label
  booked again beside the refund without one: each is a milestone.
- Races pinned: two refunds of one order; a cancel beside the booking and beside
  the pickup scan (`tests/shipments/test_cancelling.py`); a refund beside the parcel
  turning up, and two people confirming one (`tests/refunds/test_undelivered.py`);
  a return's delivery beside its 14 days (`tests/returns/test_returns.py`); a refund
  beside a dispute's opening (`tests/disputes/test_disputes.py`).

## 12. Compliance touchpoints (named, not answered)

- Return windows and who pays a return's postage, per country (consumer law
  adviser); whether a return may be closed after 30 days (§8) when the buyer withdrew
  in time; TW and KR ask more than the EU on collection and speed.
- The merchant contract must allow these deductions, and a negative balance.
- What a credit note must say, and whether it may be issued before the buyer has
  the money (tax adviser). Whether border tax refunded to a buyer can be reclaimed.
- Return addresses and claims are personal data; photos are not taken yet.

## 13. Rules this applies

Facts only; one aggregate per step under its row lock; vendor ids as the inbound
guard; a duplicate guard per operation, never `compensable` for money; time only
starts a step or is a promise; an append-only ledger with exact rates and named
rounding; capabilities as data, never a branch on a provider.
