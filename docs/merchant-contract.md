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
| 2 | The merchant names its price without tax and is credited exactly that. Where its shop's prices include tax, it says whether we take them as they are or take its rate out. Our margin, the payment and exchange fees, shipping, tax and duty are added on top and paid by the buyer | `design-architecture.md` §8, `design-storefront.md` §4 |
| 3 | Nothing is sold before we approved the merchant (KYB). A suspension stops new payments; one already open runs to its end | `design-payments.md` §6 |
| 4 | We decide the customs code that is declared; the merchant's is a hint | `design-shipments.md` §4 |
| 5 | We offer apparel only for now | `design-shipments.md` §12 |
| 44 | The merchant lets us copy its products, texts, photos and brand from its shop into the international storefront, and sell them there through our own checkout. Agreed before it gets our app | `design-storefront.md` §12 |
| 46 | Where the merchant puts our extension in its own shop, buyers abroad pay at our checkout, which opens inside its shop's own page. For a country both it and we deliver to, the merchant chooses whose checkout the buyer gets. Details a buyer typed in the shop's checkout come to us when it goes on with us, and the other way round, and each of us uses them for that purchase only. What buyers buy at our checkout is our sale, on the same terms as an order from its storefront: where a term here says storefront, it means these orders too. The merchant keeps the extension's key to itself, and takes it away or makes a new one if somebody else may have it | `design-in-shop.md` §2 |

**Shipping costs**

| # | Term | From |
|---|---|---|
| 6 | The carrier account is ours and we pay its bills | `design-architecture.md` §9 |
| 7 | A bill higher than what the buyer paid is ours, unless its cause is the merchant's weight, dimensions, customs code, description or address: then it is deducted, per case, with the shipment and the invoice line shown | `design-carrier-invoices.md` §6 |
| 43 | The merchant gives the outside size and weight of its boxes, and packs an order from its storefront in the one we name. A wrong one falls under 7 | `design-storefront.md` §4 |
| 8 | A credit from the carrier goes to the merchant only up to what it was charged for that shipment | `design-carrier-invoices.md` §6 |

**Refunds and returns** (built: 9 to 14 and, but for the return's pages, 16)

| # | Term | From |
|---|---|---|
| 9 | Change of mind, defect or not as described: the merchant bears the whole refund, shipping, duty and our fees included, but not the tax we collected ourselves nor the conversion fee | `design-refunds.md` §4 |
| 10 | It also bears the return label, with any duty and tax charged on the way back | `design-refunds.md` §8 |
| 11 | Cancelled before pickup, by the merchant, the buyer or us: the merchant bears its price and our fees, and gets back the shipping and duty that earlier refunds of the order took from it. Nobody can cancel once the carrier has the parcel, and the carrier's word on that decides | `design-refunds.md` §4, §5, §7 |
| 12 | Lost by the carrier: we bear the refund, the merchant keeps its price, and any claim on the carrier is ours | `design-refunds.md` §4 |
| 13 | Undeliverable, returned or destroyed: as 9, unless it was the carrier's fault, then as 12. We decide which it was | `design-refunds.md` §4 |
| 14 | We keep our margin and the payment fee on a refund, except where we bear it. The merchant never bears the conversion fee (39) of what is refunded or lost in a dispute | `design-refunds.md` §4 |
| 15 | A withdrawal inside the legal window is approved without asking the merchant. The merchant has 3 days to answer a defect claim; after that we decide it | `design-refunds.md` §8 |
| 16 | The merchant chooses, by default and per buyer country, whether the buyer keeps the item or returns it to an address. Where no carrier can return it, or nothing is set, the buyer keeps it | `design-refunds.md` §8 |
| 17 | The buyer is refunded once the return is delivered, or 14 days after asking if the carrier has it by then; so sometimes before the merchant has the item | `design-refunds.md` §8 |
| 41 | A return the buyer does not send within 30 days of getting the label is closed: nothing is refunded and it no longer holds up the payout. We may open it again when the buyer contacts us | `design-refunds.md` §8 |
| 42 | A return parcel the carrier loses or destroys is still refunded, and the merchant bears it as in 9; 12 is only for the parcel to the buyer. What the carrier pays us for it goes to the merchant | `design-refunds.md` §8 |
| 40 | The merchant may set how many of a product the international storefront sells, and keeps those for it: we book the label as the buyer pays, and if the merchant cannot send, that is a cancellation it bears (11). For any other storefront order the merchant confirms stock in our app before we book the label, unless it chose that we book as soon as its shop took the goods (45). If it is out of stock, or the merchant does not answer within 2 days, the order is refunded in full, and the merchant bears that as a cancellation (11). What it said is out of stock we do not sell until it corrects its shop's stock | `design-storefront.md` §7 |
| 45 | Where the merchant turns it on, and its shop system allows it, we keep a copy of each storefront order in its shop, with the buyer's name and delivery address but not their email or phone, and cancel it there if the order is not sent. The merchant uses these only to send the order. The copy is a help: the order with us is the one that counts, whether or not its shop has the copy. An order it confirms goes ahead also where its shop's stock says that there are too few, and it then corrects that stock. Where its shop takes the goods of the copy off its own stock, the merchant may choose that we book the label once it did, without its word; if it then cannot send, that is a cancellation it bears (11). Its choice holds for orders made after it | `design-in-shop.md` §4 |

**Disputes with the buyer's bank**

| # | Term | From |
|---|---|---|
| 18 | We answer every dispute. The merchant gives us what we need for it | `design-disputes.md` §4 |
| 19 | A lost dispute for "not received" or "not as described" is the merchant's, with its fee, unless the carrier lost the parcel. Fraud and unrecognised charges are ours | `design-disputes.md` §3 |

**Paying the merchant** (built: 20 to 25, up to the transfer to the merchant, which
only a fake rail makes yet)

| # | Term | From |
|---|---|---|
| 20 | We pay out once a month. An order is in the first payout after the buyer's return window closed, if its money reached our bank, and not while a return or dispute is open | `design-architecture.md` §9 |
| 21 | We pay out only money that reached our bank | `design-payments.md` §7 |
| 22 | Deductions come off the balance, then off the reserve as far as it goes; past that the balance goes negative and the merchant owes us the rest | this page; `design-refunds.md` §4 |
| 23 | What the merchant bears is converted at the rate of the buyer's quote, never a later one. Currency moves are ours | `design-refunds.md` §5, `design-carrier-invoices.md` §5 |
| 24 | A deduction can be decided again; the old one is then reversed in full | `design-carrier-invoices.md` §6 |
| 25 | We hold back a rolling reserve of 0 to 10%, set per merchant by its risk, for 120 days. A chargeback that comes later (Xendit names up to 540 days for some reasons) is taken from the balance, and we carry the risk that there is none | this page |
| 26 | A merchant has 14 days to object to a deduction, from the monthly statement that shows it. We decide within 7 days of the objection; if we do not, the merchant is right and the deduction is reversed | this page |
| 27 | A negative balance is taken from the merchant's next sales first. Otherwise, when we choose to, we send an invoice or notice to pay, and in the last resort hand it to debt collection | this page |
| 28 | A merchant that leaves gets its last payout once its last return window closed. The reserve stays until its normal end, and what the merchant still owes comes out of it first | this page |
| 38 | We pay out in VND by local bank transfer, or in US dollars by SWIFT where VND is not possible. The minimum is about US$50 in VND, or US$500 by SWIFT. Less than that moves to the next month; after three months in a row, or when the merchant leaves, it is paid anyway, less the transfer fee. Otherwise we pay the transfer fee. The reserve and the unpaid balance are converted only when they are paid out, at the central banks' reference rate, at most 5 days old, on the day the payout is made up; without one it waits. A transfer that fails or is sent back is the merchant's balance again, in the currency we paid in, and goes with the next month's payout; a transfer fee already taken is not given back | `design-psp-integration.md` §7, `design-payouts.md` §3, §6 |
| 39 | The cost of converting to the merchant's currency is passed on in the buyer's price, as a fee of its own. It is not part of our margin | `design-psp-integration.md` §7 |

**Products and liability** (30 to 36: nothing built yet)

| # | Term | From |
|---|---|---|
| 29 | A merchant needs no liability insurance to start with, as we start with low-risk items. It still owes us what 31 says; we carry the risk that it cannot pay. Looked at again before we sell other categories | this page |
| 30 | The merchant warrants that its products are safe, lawful and correctly labelled in every country we sell them to, that the data it sends is right, and that nothing is counterfeit or made for children | this page |
| 31 | The merchant pays us back in full what its product or its data costs us: injury, damage, recalls, claims on brands and designs, fines and customs penalties. This outlives the contract, as EU product claims can come up to 10 years later | this page |
| 32 | We may set off anything the merchant owes us, 31 included, against its balance and reserve. It is shown and can be objected to as in 26 | this page |
| 33 | The maker's name and address are given before a product is sold. Asked for more, such as the batch, the merchant answers within 5 business days; without an answer we stop selling the product. The maker of goods we sold stays on record after the merchant leaves | `design-merchant-surfaces.md` §3 |
| 34 | We decide on a recall; the merchant helps and bears it, refunds as in 9 | this page |
| 35 | We may refuse or withdraw a product, everywhere or per country, and owe nothing for it. Orders already paid run to their end | this page |
| 36 | Our liability to the merchant is capped at our fees of the last 12 months. The cap never limits its payout and reserve, a parcel lost by the carrier (12) or our own tax mistakes | this page |
| 37 | Singapore law, with arbitration there. We may also claim an unpaid balance in the merchant's local court | this page |

The research behind 30 to 37 is in
`research/product-compliance/06-consumer-law-liability.md`, part B3.

## 2. Still open

For us to decide:

- our own liability insurance, as 31 is worth only what the merchant can pay. No law
  makes a Dutch BV take out general liability insurance
  ([KVK](https://www.kvk.nl/starten/betalen-bij-schade-met-deze-verzekeringen-voorkom-je-dat/)),
  and a basic policy may leave out what we need: most insurers do not cover damage by
  products from outside the EU, says
  [Insify](https://support.insify.nl/hc/nl/articles/17816495784082-Wat-is-product-aansprakelijkheid).
  A broker's quote comes first, for a Dutch and a Singapore entity, with and without the
  US and Canada, and naming goods imported from Vietnam.

For counsel and advisers:

- whether each deduction in §1 may be taken from a merchant, 9, 14, 19 and 32 above
  all;
- whether arbitration and a claim in the merchant's local court (37) can stand together,
  and how reliably Vietnamese courts enforce a Singapore award;
- whether the cap (36) and paying back in full (31) hold in standard terms;
- whether holding and paying out this money needs a licence;
- whether a Vietnamese exporter may receive its proceeds in VND by local transfer from
  our payout provider (38), and what its bank must see of the sender;
- duty the buyer paid that the carrier never billed: whether we may keep it
  (`design-carrier-invoices.md` §10);
- which of our companies signs, and what the merchant needs from us for its own export
  VAT (`design-logistics.md` §6).

## 3. What the buyer's terms need from this

The buyer's contract is with us. From the same decisions it must say: the return window
and how to withdraw, who pays for sending an item back, when the money is returned, and
that a buyer may be told to keep the item. The legal minimum per country is in
`research/product-compliance/06-consumer-law-liability.md`.
