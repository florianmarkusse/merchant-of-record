# What the merchant contract has to say

Input for counsel, not contract text. It gathers what the system does to a merchant's
money and orders, so the contract allows exactly that. The reasons are in the document
named behind each term; a decision that changes one of them changes this page too.

## 1. Decided: the contract must match these

"Not built" means the term is decided and the code is still to come.

**Price and sale**

| # | Term | From |
|---|---|---|
| 1 | The merchant sells to us and we resell to the buyer, in our name, with our invoice | `design-psp-integration.md` §1 |
| 2 | The merchant names its price without tax and is credited exactly that. Our margin, the payment and exchange fees, shipping, tax and duty are added on top and paid by the buyer | `design-architecture.md` §8 |
| 3 | Nothing is sold before we approved the merchant (KYB). A suspension stops new payments; one already open runs to its end | `design-payments.md` §6 |
| 4 | We decide the customs code that is declared; the merchant's is a hint | `design-shipments.md` §4 |
| 5 | We offer apparel only for now | `design-shipments.md` §12 |

**Shipping costs**

| # | Term | From |
|---|---|---|
| 6 | The carrier account is ours and we pay its bills | `design-architecture.md` §9 |
| 7 | A bill higher than what the buyer paid is ours, unless its cause is the merchant's weight, dimensions, customs code, description or address: then it is deducted, per case, with the shipment and the invoice line shown | `design-carrier-invoices.md` §6 |
| 8 | A credit from the carrier goes to the merchant only up to what it was charged for that shipment | `design-carrier-invoices.md` §6 |

**Refunds and returns** (not built)

| # | Term | From |
|---|---|---|
| 9 | Change of mind, defect or not as described: the merchant bears the whole refund, shipping, duty and our fees included, but not the tax we collected ourselves | `design-refunds.md` §4 |
| 10 | It also bears the return label | `design-refunds.md` §8 |
| 11 | Cancelled before pickup: the merchant bears its price and our fees. A merchant can no longer cancel once the carrier has the parcel | `design-refunds.md` §4, §7 |
| 12 | Lost by the carrier: we bear the refund, the merchant keeps its price, and any claim on the carrier is ours | `design-refunds.md` §4 |
| 13 | Undeliverable, returned or destroyed: as 9, unless it was the carrier's fault, then as 12 | `design-refunds.md` §4 |
| 14 | We keep our margin and the payment fee on a refund, except where we bear it | `design-refunds.md` §4 |
| 15 | A withdrawal inside the legal window is approved without asking the merchant. The merchant has 3 days to answer a defect claim; after that we decide it | `design-refunds.md` §8 |
| 16 | The merchant chooses per buyer country whether the buyer keeps the item or returns it to an address. Where no carrier can return it, or nothing is set, the buyer keeps it | `design-refunds.md` §8 |
| 17 | The buyer is refunded once the return is delivered, or 14 days after asking if the carrier has it by then; so sometimes before the merchant has the item | `design-refunds.md` §8 |

**Disputes with the buyer's bank** (not built)

| # | Term | From |
|---|---|---|
| 18 | We answer every dispute. The merchant gives us what we need for it | `design-disputes.md` §4 |
| 19 | A lost dispute for "not received" or "not as described" is the merchant's, with its fee, unless the carrier lost the parcel. Fraud and unrecognised charges are ours | `design-disputes.md` §3 |

**Paying the merchant** (not built)

| # | Term | From |
|---|---|---|
| 20 | We pay out once a month. An order is in the first payout after the buyer's return window closed, if its money reached our bank, and not while a return or dispute is open | `design-architecture.md` §9 |
| 21 | We pay out only money that reached our bank | `design-payments.md` §7 |
| 22 | Deductions come off the balance, which may go negative; the merchant then owes us the rest | `design-refunds.md` §4 |
| 23 | What the merchant bears is converted at the rate of the buyer's quote, never a later one. Currency moves are ours | `design-refunds.md` §5, `design-carrier-invoices.md` §5 |
| 24 | A deduction can be decided again; the old one is then reversed in full | `design-carrier-invoices.md` §6 |
| 25 | We hold back a rolling reserve of 0 to 10%, set per merchant by its risk, for 120 days. A chargeback that comes later (Xendit names up to 540 days for some reasons) is taken from the balance, and we carry the risk that there is none | this page |
| 26 | A merchant has 14 days to object to a deduction, from the monthly statement that shows it. We decide within 7 days of the objection; if we do not, the merchant is right and the deduction is reversed | this page |
| 27 | A negative balance is taken from the merchant's next sales first. Otherwise, when we choose to, we send an invoice or notice to pay, and in the last resort hand it to debt collection | this page |
| 28 | A merchant that leaves gets its last payout once its last return window closed. The reserve stays until its normal end, and what the merchant still owes comes out of it first | this page |

**Risk**

| # | Term | From |
|---|---|---|
| 29 | A merchant needs no liability insurance to start with: we carry that risk, as we start with low-risk items. Looked at again before we sell other categories | this page |

## 2. Recommended by our research, not decided

The full list and its reasons are in
`research/product-compliance/06-consumer-law-liability.md`, part B3:

- the merchant's warranties on product safety, labels and the data it sends;
- its indemnity: it pays us back what its product costs us;
- a right of set-off;
- help with recalls, and an answer within 5 business days when asked who made an item;
- our right to refuse or withdraw a product;
- a cap on our own liability;
- Singapore law, with arbitration there.

## 3. Still open

For us to decide:

- **next to discuss**: which of the terms in §2 we take over as the starting point for
  counsel;
- whether we take out product liability insurance of our own, as an indemnity is worth
  only what the merchant can pay. A broker's quote, with and without the US and Canada,
  comes first;
- the minimum payout: it follows from what the bank charges per transfer and for
  exchange, so it waits for the bank.

For counsel and advisers:

- whether each deduction in §1 may be taken from a merchant, 9, 14 and 19 above all;
- whether holding and paying out this money needs a licence;
- duty the buyer paid that the carrier never billed: whether we may keep it
  (`design-carrier-invoices.md` §10);
- which of our companies signs, and what the merchant needs from us for its own export
  VAT (`design-logistics.md` §6).

## 4. What the buyer's terms need from this

The buyer's contract is with us. From the same decisions it must say: the return window
and how to withdraw, who pays for sending an item back, when the money is returned, and
that a buyer may be told to keep the item. The legal minimum per country is in
`research/product-compliance/06-consumer-law-liability.md`.
