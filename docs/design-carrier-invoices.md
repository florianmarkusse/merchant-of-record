# Carrier invoices: import, matching and differences (slice 7)

Status: built. The flows are in `mor.carrier_invoices`: `inbound` (§3), `matching`
(§5, and a line a person links or takes), `decisions` (§6), `entries`, and
`review`, which reads what the pages show. The pages are
`mor.web.staff_carrier_invoices`, `staff_carrier_invoice` and
`staff_carrier_cases`.

## 1. What this covers

Slice 6 left a parcel booked and followed. Weeks later the carrier bills us
for it. This slice imports that bill, books what we owe, clears what the
buyer paid us for it, and has a person decide who bears each difference
(`design-architecture.md` §9).

Out of scope:

- paying the carrier. We pay it at the bank by hand, and a person links the debit to the
  carrier, not to an invoice (`design-payouts.md` §10);
- the merchant's statement (merchant surfaces), a real carrier's file (slice 10).

## 2. What real carriers send

Read 25-Dec-2026:

- **DHL Express** lets the customer download each invoice as CSV from its
  MyBill portal. Transport and customs invoices have a file each, with nearly
  the same columns: `Invoice Number`, `Original Invoice Number`,
  `Invoice Type`, `Invoice Date`, `Due Date`, `Shipment Number`,
  `Currency`, the weight as we gave it and as DHL measured it, a
  `Weight Charge`, and up to 9 (transport) or 11 (customs) extra charges
  (`XC1 Code`, `XC1 Name`, `XC1 Charge`, `XC1 Tax`, …). There is no id per
  line. One file can hold several invoices. The published samples hold the
  header row only, so how a credit note looks is not known. The customer can
  leave columns out of the transport file and move them, so it is read by
  column name.
- **ShipX** (draft contract, Art. 5.2) invoices every Tuesday, payable in 7
  days, in VND. The file's format, and whether duties are on the same
  invoice, is not known (CON-3, open). Freight complaints must be made within
  7 days of delivery (Art. 4.2; CON-7, open), and a cancelled label costs 10%
  (SGL Terms A12).
- **FedEx and UPS** publish format guides, but their sites refuse automated
  reads, so nothing here rests on them.

Sources: [DHL MyBill CSV guide](https://www.dhl.de/express/mybillcsvguide),
[DHL sample, transport](https://www.dhl.de/content/dam/dhlde/external/Express/dhl-express_muster-csv_transport.zip),
[DHL sample, customs](https://www.dhl.de/content/dam/dhlde/external/Express/dhl-express_muster-csv_zoll.zip);
ShipX: `vendors/shipx/contract-questions.md`, `vendors/shipx/api-questions.md`.

What follows from it:

- One shipment is billed in several parts, on several invoices, in any order.
- The guard against a duplicate is the **invoice number**. A line is named by
  its invoice and its place on it.
- A bill can name a label we cancelled, or no label at all (an invoice fee).

## 3. Import

```
staff upload ─▶ decoded once to check it: a file we cannot read is refused
                on the page and nothing is stored
             ─▶ carrier_invoice_inbox (raw bytes, per account, the person)
                + carrier_invoice_inbox_stored
carrier_invoice_decode (local, per account): each invoice in the file once,
    by (account, invoice number), with its lines, its entry (§4) and one
    carrier_invoice_line_received per line
carrier_invoice_line_received ┐
shipment_label_booked         ┴▶ carrier_invoice_line_match (local,
                                 shipment lock): §5
```

- **A person uploads the file** on `/staff/carrier-invoices`, naming the
  carrier account. Fetching files on a schedule comes later, as a capability of
  the account, for a carrier that offers it. It stores into the same inbox. An
  upload is at most 1 MB, some 2,000 lines, as a file is decoded in one piece
  while the server answers nobody else.
- **The same invoice again** (the file sent twice, or a second file that holds
  it too) adds nothing. The same number with **other content** is a
  `carrier_invoice_conflict` row for a person, one per file however often it is
  read, and books nothing: an issued
  invoice is corrected by a new one. Every field is compared, the exact amounts
  included, and the row says which parts differ.
- **A file's invoices are stored in the order of their numbers**, not the file's.
  Two files that hold the same two, read at once, would otherwise each wait for
  the other's.
- **A total that is not the sum of its lines** is shown on the invoice with the
  difference. The lines are booked, as they say what is owed for what.
- The provider module turns the carrier's columns into our records
  (`decode_invoices`). Amounts finer than our unit are rounded half-even at
  import, per charge, with the exact value kept, as for a PSP's fee. So the
  stated total is kept exact too, and compared with the lines' exact sum:
  against the rounded one, a correct invoice would seem not to add up.
- **A row whose charges do not come to the row's own total** has an amount in a
  column we do not read. The file is refused, never booked short.

```
carrier_invoice_inbox   id, account_id, body_sha256, body, actor (who
                        uploaded it), received_at
                        UNIQUE (account_id, body_sha256)
carrier_invoice         id, account_id, vendor_invoice_no,
                        original_invoice_no, currency, stated total and its
                        gap to the lines, each as an exact numerator and
                        denominator, invoiced_on, due_on, inbox_id,
                        recorded_at
                        UNIQUE (account_id, vendor_invoice_no)
carrier_invoice_line    id, invoice_id, line_no, tracking_number (may be
                        empty), billed_weight_g, description
                        UNIQUE (invoice_id, line_no)
carrier_invoice_charge  line_id, charge_no, charge_group, charge_code, name,
                        amount_minor, exact numerator and denominator,
                        rounding, tax_minor   PRIMARY KEY (line_id, charge_no)
carrier_invoice_conflict  invoice_id, inbox_id (the later file), detail,
                        recorded_at   PRIMARY KEY (invoice_id, inbox_id)
```

All are append-only. The gap is stored, as an invoice never changes.

A charge's `group` is a closed set, `carriage` (freight, fuel, surcharges),
`duty_paid_fee`, `border` (duty, import tax, customs fees) or `other` for a
code the module does not know, kept with the carrier's own code. `tax_minor` is
the VAT on the carrier's service, part of the amount and stored apart, as we may
be able to reclaim it (§10).

## 4. What we owe: one entry per invoice

On import, whatever its lines turn out to be, keyed
`carrier-invoice:{account}:{invoice number}`, dated by the invoice, in its
currency:

```
Dr carrier_suspense:{carrier}   the sum of its lines
Cr carrier_payable:{carrier}    the same
```

A credit note posts the other way. `carrier_suspense` is a new account kind, as
`bank_suspense` is for the bank: it holds what is billed and not yet explained.
So `carrier_payable` equals what the carrier billed from the first moment, and a
line nobody can match never hides a debt.

## 5. Matching a line and clearing what we held

A line belongs to the shipment whose tracking number it names, or whose
cancelled extra label it names (`carrier_request.target_tracking_number`). No
match leaves it in `carrier_suspense`, on the staff list. As with a tracking
event, both sides run the match, so a label recorded late still finds its line.
Only a labelled or cancelled shipment is matched: from then on its label and the extra
ones are settled, so both sides give the same answer. While it is being cancelled its
lines wait, as the carrier's answer says whether they clear anything, and
`shipment_cancelled` or `shipment_cancel_refused` runs the match. An extra label of a shipment that
never got one of its own is on the staff list. The match locks the shipment, then
its lines in the order of their ids, and reads them again under those locks, as a
person may have taken one (§6).

**What we held** for a shipment is read from the parts of the quote option the
buyer paid, as the capture booked them, per group: `carriage` and
`duty_paid_fee`, and `border` where the carrier collects it.

**A held amount is cleared once, whole**, by the first line that bills its group
with a positive amount. Any later bill for that group clears nothing, so it is a
difference in full. A unique index on (shipment, group) of the clearing rows
holds this besides the lock. A cancelled label's line, a credit and the group
`other` clear nothing.

**A label cancelled after it was billed** (`design-refunds.md` §7): what its lines
cleared is held again, so that the refund can give it back, and what they billed for it
is a difference in full. Each group gets a row in `carrier_invoice_clearing_undone` and,
with `of_cancelled`, a case of its own beside the one its difference may have opened.
One entry, keyed `carrier-undone:{shipment}` and dated the moment it is made, as the bill
was right to clear until then: `Dr carrier_variance, Cr shipping_payable or
duties_payable`, through `fx_position` at the clearing's own amounts.

The entry, keyed `carrier-line:{line id}` and dated by the invoice, for each group
on the line:

```
currency we held it in (say SGD):
  Dr shipping_payable or duties_payable   what we held
  Cr fx_position                          the same
the carrier's currency (say VND):
  Dr fx_position                          what we held, converted
  Dr/Cr carrier_variance:{carrier}        the difference
  Cr carrier_suspense:{carrier}           what was billed
```

In one currency the two `fx_position` lines are left out.
`shipping_payable` holds `carriage`; `duties_payable` holds the other two.

**What we held is converted from its exact amount**, before each part was rounded
for the buyer. A price the carrier gave then comes back as it gave it. From the
booked amount, rounded up to a cent per part, every parcel would leave a small
difference. That rounding stays in `fx_position`, as the capture's does. In one
currency the booked amount is what clears.

**The rate is the quote's**, from the market load the buyer was priced with, not
the invoice day's. The difference then says only whether we estimated the
service right. A move in the exchange rate stays in `fx_position`, which is
ours, and never reaches a merchant's deduction. The exact rate, its load, the
exact amount and the rounding (half-even) are stored with the clearing. A line in a
currency that no confirmed rate of that load links to the buyer's stays in
`carrier_suspense`, on the staff list.

```
carrier_invoice_line_match  line_id (PK), shipment_id, matched_at, actor
carrier_invoice_clearing    shipment_id, charge_group (PK together), line_id,
                            what we held (booked and exact), what it cleared,
                            the rate, market_load_id, rounding
carrier_invoice_clearing_undone   shipment_id, charge_group (PK together), undone_at
```

All are append-only, and a clearing or a case names a line matched to its own
shipment, by a foreign key.

## 6. Who bears a difference

Each group of a matched line that leaves a difference opens a case:

```
variance_case      id, line_id, charge_group, shipment_id, difference_minor,
                   currency, of_cancelled, opened_at
                                    UNIQUE (line_id, charge_group, of_cancelled)
variance_decision  case_id, number (PK together), bearer (ours | merchant),
                   cause, note, merchant_amount_minor, merchant_currency,
                   passed_on_minor, the rate, market_load_id, rounding,
                   actor, decided_at             append-only
carrier_invoice_line_taken  line_id (PK), cause, note, actor, taken_at
                                                 append-only
```

- **Undecided is ours**: the amount is already in `carrier_variance`. Deciding
  `ours` records the cause and books nothing.
- **The merchant's** books, keyed `variance:{case}:{number}`:

  ```
  carrier's currency:   Dr fx_position        Cr carrier_variance
  merchant's currency:  Dr merchant_payable   Cr fx_position
  ```

  in the currency of the order's first line, as an order may be priced in several,
  and effective when it is decided. The rate is chained from the quote's load
  through the buyer's currency, as the quote converted both prices, so a merchant
  priced in the carrier's currency bears exactly what was billed. It is stored with
  the decision, with its load and rounding (half-even). An amount that rounds to
  nothing in the merchant's currency is refused, and stays ours.
- **A decision can be changed.** The highest number is in force. The new one
  first reverses what the old one booked, keyed `variance:{case}:{number}:reversed`
  with the old number. History stays.
- **A person decides the number the page showed as the next.** Two people on one
  case, or one form sent twice, make one decision; the other is told it was decided
  meanwhile.
- **A decision holds the shipment's lock**, as the next rule counts all the
  shipment's cases together.
- **A credit** the carrier gives can go to the merchant only up to what that
  merchant was charged for that shipment: it corrects a deduction, and is never
  a gain on top of the price they named. A larger credit gives back all of the
  charge, and the rest stays in `carrier_variance` (`passed_on_minor` is the part
  that left it). Where nothing was charged it is refused. Reversing a charge below
  a credit already passed on is refused, until that credit is decided again.
- Causes are those of `design-architecture.md` §9. `carrier_error` is a bill that
  is wrong and for which we ask a credit. There is no cause for the exchange
  rate, as §5 keeps it out of the difference. The merchant can bear only the
  `merchant_*` causes and `return_label`; a CHECK holds that, and only a return's own
  shipment takes `return_label`. The bill of a return's label is decided so by itself
  as it is matched, as we held nothing for it (`design-refunds.md` §8): an extra label
  of it, a line a person linked, and a credit above what the merchant was charged wait
  for a person. A bill is converted by the rates of the order's quote, a return's too. We may take one of those as ours. The
  cause `other` needs a note.
- **Most parcels will differ by a little** (fuel changes weekly). The page lists
  the largest first, and one form decides all open cases of one invoice and
  group up to an amount the person names as `ours`, with one cause. No limit is
  applied by itself. It takes no shipment's lock: a first decision that a case is
  ours changes nothing a merchant bears.

A line that matches no shipment is for a person, once and for good:

- **Linked to a shipment** of the same carrier account, it is booked as §5 books a
  match, with the person as actor. It clears what we held only if the shipment has
  its label and the line does not name one of its extra labels. A shipment without
  a label sent nothing yet, so what we hold waits for the label that will.
  Refused while the shipment's booking is not settled, as its label may still come
  and name this line, while it is being cancelled, and for a line that names another shipment's extra label.
- **Taken as ours** with a cause that is not a merchant's: it moves from
  `carrier_suspense` to `carrier_variance`. A label recorded later does not match
  it.
- A line the match is about to book is left to it, both ways. One whose currency no
  confirmed rate of the quote's load links to the buyer's cannot be linked; the
  page says so, and it can be taken.

A line leaves suspense once: both ways and the match hold the line's row lock,
taken after the shipment's, and share the ledger key `carrier-line:{line id}`.

## 7. The staff pages

- `/staff/carrier-invoices`: the upload, the invoices with their totals and how
  much of each is unexplained, conflicts, and per carrier the balances of
  `carrier_payable`, `carrier_suspense` and `carrier_variance`.
- `/staff/carrier-invoices/{id}`: its lines, those not explained first, each beside
  its shipment, what the buyer paid, what was billed, and our weight beside the
  carrier's; for a line not explained, the two forms of §6 or why it cannot be
  linked.
- `/staff/carrier-differences`: the open cases with the form for the small ones;
  `/staff/carrier-differences/{id}` one case, what each answer would do, the
  decisions so far and the form.
- **Held and never billed**, `/staff/carrier-unbilled`: shipments delivered over 45 days
  ago with a group no line has cleared, but no cancelled one, as nothing of it is held. Listed only: we do not know yet how late real bills come.
  45 days is a filter on the page and decides nothing.

As all staff pages, mounted outside prod only until staff sign-in.

## 8. The fake

`POST A/invoices` cuts an invoice of every label not billed yet, as two files
(transport, customs) in DHL's shape; `GET A/invoices/{number}` downloads one. It
prices from its own rows. Scripted per cut: a heavier measured weight, a
surcharge we did not list, a higher duty, a label nobody made, a line without a
label, an unknown charge code, a cancelled label billed, a second bill for a
shipment, a credit note, a total that does not add up, an old number with other
content. What it assumes of a real file (row types, signs, dates, how a row
adds up) is in the docstring of `mor.dev_vendors.carrier_invoices`. The sandbox
page cuts one, with a fault if asked, and links the files to upload. As the fake
has prices of its own, most lines it bills leave a difference.

## 9. Testing

- **Properties**: the decoder gives a typed record or a typed error for any
  bytes; every entry balances per currency for any amounts and rate; clearing
  gives the same account totals whatever order a shipment's lines of one currency
  come in; what we say we held is what the capture booked.
- **A flow machine** (`carrier-invoice-flow`,
  `tests/flow/test_carrier_invoice_flow_fuzz.py`), from paid orders whose labels are
  booked, some with the carrier's answer lost, so that a bill names a label we do not
  have yet. It cuts with drawn faults, uploads once, twice, or two invoices in one
  file in either order, crashes inside a step, hands a fact to its consumer again,
  and through the pages decides, decides again, links and takes. After every action
  (`tests/flow/carrier_invoice_checks.py`):
  - `carrier_payable` equals the booked lines' sum, per carrier and currency;
  - `carrier_suspense` equals the lines not matched and not taken, and a line is
    never both;
  - `carrier_variance` equals the differences and the taken lines, less
    `passed_on_minor` of the decisions in force;
  - a merchant's balance moved by the sum of `merchant_amount_minor` in force, and
    its deductions for a shipment never fall below zero;
  - a shipment's group is cleared at most once, and `shipping_payable` and
    `duties_payable` gave exactly what the clearings say, and got back those undone;
  - each decision is answered as §6 says.

  After draining, every uploaded invoice is stored once as the fake billed it, and
  every line of a label of ours is explained. In one run in three orders are cancelled,
  billed or not, in time or too late (`tests/flow/cancel_checks.py`).
- **A concurrent run** (`carrier-invoice-runs`,
  `tests/concurrent/test_carrier_invoice_runs.py`): the workers beside the driver and
  two people at the pages. Two invoices for one shipment, two files with the same
  invoices in another order, a line linked or taken while its label is recorded, two
  people deciding one case, a charge changed while a credit that rests on it is
  decided. A delivery that fails ends the run: without the shipment's lock the keys
  still refuse a double match, and only the failed delivery shows it.

## 10. Compliance touchpoints (named, not answered)

- The merchant contract must allow the deductions and say how a merchant
  disputes one (counsel).
- Duty and import tax collected from a buyer and never billed: whether we may
  keep it, or owe it back to the buyer (tax and consumer law advisers). Until
  answered it stays in `duties_payable`, listed.
- VAT on the carrier's service: whether it can be reclaimed follows from the
  entity (tax adviser).
- How long the invoices must be kept (tax adviser). Nothing deletes them.

## 11. Decided, and why

1. **Files come in by upload.** The one format we could read is a portal
   download. Fetching on a schedule is added later, into the same inbox.
2. **The quote's exchange rate**, not the invoice day's, so a currency move is
   ours and never reaches a merchant's deduction.
3. **Small differences are decided in bulk by a person**, per invoice and group,
   not taken as ours under an automatic limit.
4. **The bank debit that pays a carrier is linked by a person**
   (`design-payouts.md` §10): `Dr carrier_payable, Cr bank_suspense`. What is left in
   `carrier_payable` is what we still owe it.

Still open with ShipX, and answered only in its own module (slice 10): how duties
are invoiced (CON-3) and the 7 days for a freight complaint (CON-7).

## 12. Rules this applies

Facts only, taken late, twice and in any order; the vendor's own id as the
inbound guard; a row lock around every read-then-write and a unique index behind
it; an append-only ledger, corrected by new entries; exact rates stored with the
entry that used them; every rounding named; typed ids (`CarrierInvoiceId`,
`CarrierInvoiceLineId`, `VarianceCaseId`).
