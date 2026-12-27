# Disputes (slice 8d)

Status: the dispute, its money and who bears it are built (§2, §3) in `mor.disputes`,
with its settlement lines in `mor.settlement.dispute_lines`, and so are the fake PSP's
disputes and the port (§5). Not yet: evidence, the pages and the API (§4), so a decision
is made from tests only, and the fuzzers (§5). The steps are in
`plan-refunds-disputes.md`.

## 1. What real PSPs do

Read 26 and 27-Dec-2026:

- **Before the money moves** there may be an inquiry (Stripe `warning_*`, Adyen
  `REQUEST_FOR_INFORMATION`). A full refund can settle it.
- **A dispute takes the money when it opens** at Stripe, a few days after the notice
  at Adyen, with a fee that is mostly not returned.
- **Its amount can differ** from the payment's, and a payment can have more than
  one.
- **No separate refund while it is open** (Stripe).
- **Evidence has a deadline**: 7 to 21 days at Stripe, 7 at Xendit for cards. After
  Adyen's `defendDispute` nothing can be added.
- **Accepting is for good**, and evidence is refused once the time is over or it was
  sent (Adyen's `Dispute defense period has ended`, `Dispute already defended`).
- **One id for all news of a dispute** at Adyen. Stripe does not say whether an
  inquiry keeps its id when it becomes a dispute.
- **A result can change**: Stripe has late wins and appeals, Adyen second
  chargebacks and pre-arbitration.

Sources: [Stripe disputes](https://docs.stripe.com/disputes/how-disputes-work),
[Stripe dispute object](https://docs.stripe.com/api/disputes/object),
[Adyen dispute flow](https://docs.adyen.com/risk-management/understanding-disputes/dispute-process-and-flow),
[Adyen disputes API](https://docs.adyen.com/risk-management/disputes-api),
[Adyen dispute webhooks](https://docs.adyen.com/risk-management/disputes-api/dispute-notifications),
[Xendit disputes](https://docs.xendit.co/docs/dispute-chargeback-basics.md).

## 2. The dispute

One aggregate per dispute, by the PSP's own id, child of a captured attempt.

```
inquiry ─▶ needs_response ─▶ under_review ─▶ won | lost
   └▶ closed        └▶ accepted           won ◀─▶ lost (a later round)
```

- Opened only by the PSP's event. One naming no payment of ours is a
  `psp_event_unmatched` row, and so is one that does not fit the payment it names:
  another currency, another PSP payment, no amount, or a dispute we know of another
  payment.
- **Where it stands and where the money is are two things**, as the notice and the
  debit come apart: the state follows the status events, the ledger follows
  `funds_taken` and `funds_returned`, each once by the PSP's event id.
- **The state is worked out from all its events**, in the order the PSP says they
  happened and by their ids within one moment, so it is the same whichever came first.
  News of the money alone says that it is a dispute and no more. `accepted` is final, and
  a closed inquiry can still become a dispute. The amount, reason and deadline are the
  newest event's.
- Our clock never closes one. The deadline is shown and sorts the staff list.
- **Locks**: a dispute is made, changed and decided on under its attempt's lock, then its
  own. Asking a refund takes the attempt's after the order's, so one of the two sees the
  other. A refund already on its way when a dispute opens goes on, and is shown beside it:
  money returned twice is for a person, and evidence that wins the dispute.
- **Hearing of one**: a thin webhook, the list of a polled account and a settlement line
  each ask for the dispute's events (`dispute_events_wanted`). The list is asked once per
  settlement interval, from the last id we have, and so is each dispute until it ends, as
  one takes weeks where a payment takes seconds. A result that changes later is learned at
  a polled account from the settlement line of the money it moves.

**Refunds beside a dispute.** Open is `needs_response` or `under_review`; an inquiry
is not.

- While one is open no refund is asked for (`disputed`), and a failed one is not
  tried again.
- What a lost or accepted one took counts as given back: a refund that no longer fits
  beside it is refused (`taken_by_dispute`).
- Refunds that start by themselves, a cancelled order's and a return's, wait: each time
  a dispute ends (`dispute_ended`) they are asked for again if they are still owed. So a
  win after a loss refunds a cancelled order then.
- A second capture is owed back whatever a dispute says. The PSP refuses it while one is
  open, and a person tries it again.

## 3. The entries

```
funds taken:     Dr dispute_held:{psp account}    Cr psp_clearing:{psp account}
funds returned:  the reverse
lost:            Dr dispute_borne                 Cr dispute_held:{psp account}
won after all:   the reverse
the merchant's:  Dr merchant_payable              the rest, in its currency
                 Dr fx_fee_collected              the conversion fee in it
                 Cr dispute_borne                 what was lost
                 Cr psp_fee_variance:{psp account}  the PSP's fee
```

`dispute_held` (per PSP account) is what disputes hold and nobody bears yet;
`dispute_borne` is what lost ones cost us. A loss stands while the dispute is `lost` or
`accepted` **and** its money is gone: the two are told apart, so whichever comes second
books it, and whichever ends it takes it back. Each loss has its number.

**The settlement lines** (`dispute`, `dispute_returned`) book only the fee, to
`psp_fee_variance`. A line names the payment and the PSP's dispute, and is booked once an
event says that its money moved, one line for each move. Until then it waits, and
asks for the dispute's events once. One of another amount than the move it could be of is
an `amount_differs` exception.

**A lost dispute is ours until a person decides**, as with a carrier's difference:
`dispute_decision` (append-only, the highest number in force) names the bearer, cause
and note, for the loss it was made on.

| Cause | Borne by |
|---|---|
| `not_received`, `not_as_described` | the merchant; ours if the carrier lost it |
| `fraud`, `unrecognised`, `other` | us |

A person may always say that it is ours. The merchant's is refused for the causes that
are ours, for `not_received` when the carrier lost the parcel, for a second capture, whose
money was never the merchant's, and until each debit was in the settlement, as the fee is
known only then. `other` needs a note.

The merchant's part is what was lost and the dispute's fee, less the conversion fee, in
its currency at the quote's rate, rounded half-even. The conversion fee in it is the part
of what the capture collected that the loss is of the payment, never more than refunds
and other disputes left of it; it comes from `fx_fee_collected` as on a refund
(`design-refunds.md` §4). A changed decision reverses the one before, and a late win
reverses the decision and the loss. Lost again, it is ours until a person decides anew.

**The tax we owe does not fall with a lost dispute**, and no credit note is issued:
see §6.

## 4. Evidence

Staff write it on the dispute's page, with the invoice, the tracking and milestones,
the delivery address and any refund filled in. Submitting is an effect
consumer with a guard of its own (`evidence_guard`): it moves no money, yet at some
PSPs it happens once, so a lost answer on `none` waits for a person. Accepting is a
second one, under the same guard, as neither can be taken back. The merchant reads its
disputes through the API and sends us text; we submit, as the dispute is against us.

## 5. The fake and testing

**The port** (`mor.psp.port`):

- An event names the PSP's dispute, the payment and our attempt, and carries the amount,
  the reason and the deadline, as any of them may be the first we hear. Seven kinds say
  where the dispute stands, `funds_taken` and `funds_returned` where its money is.
- The reason is one of ours with the PSP's own word beside it. It is what the buyer's
  bank says, not the cause a person decides on (§3).
- `submit_evidence` and `accept_dispute` answer with the dispute or a refusal:
  `not_open`, `already_submitted`, `past_deadline`. Evidence is typed fields; files are
  not sent yet, and a refund already made is told in the explanation.
- `list_disputes` gives the disputes after one we name, for an account that is polled: a
  dispute opens months after its payment, which nobody asks about any more.
  `fetch_dispute_events` is the poll of one, and what a thin webhook leads to.

**The fake** (`mor.dev_vendors.psp`):

- It opens an inquiry or a dispute, for all or part, and a second one on the same
  payment, together for no more than the payment. The notice comes with the debit, after
  it or before it. A person of the bank then decides: won, lost, and either turned around
  in a later round. Events come twice and out of order.
- An inquiry that becomes a dispute keeps its id, and gets a new deadline of 7 days and
  room for evidence once more. An answered inquiry stays an inquiry, without news of it.
- It refuses a refund while a dispute is open (`disputed`), not during an inquiry, and
  counts what a lost one took as given back.
- The settlement has a row each time money moved, `dispute` and `dispute_returned`. The
  fee is on the first, and stays with the PSP on a win.

**Testing**:

- The transition table is total; money entries balance; the flow machine and the
  concurrent run check after every action that `dispute_held` equals what open
  disputes took, that a loss is borne by exactly one side, and that no refund starts
  while one is open.

## 6. Tax on a lost dispute: later

We go on owing the tax we collected, so we may pay too much and never too little.

Looked into on 26-Dec-2026: no tax authority's page found says how to treat a card
chargeback. The general rules differ per country:

- **UK**: a credit note is for returned goods or wrong prices, not for a debt written
  off; bad debt relief waits at least 6 months
  ([HMRC manual](https://www.gov.uk/hmrc-internal-manuals/vat-bad-debt-relief)).
- **SG**: bad debt relief has its own conditions and a limit of 5 years
  ([IRAS](https://www.iras.gov.sg/taxes/goods-services-tax-(gst)/charging-gst-(output-tax)/common-scenarios---do-i-charge-gst/bad-debt-relief)).
- **EU**: the taxable amount falls on cancellation or non-payment, on conditions each
  member state sets ([Article 90](https://www.legislation.gov.uk/eudr/2006/112/article/90/data.html)).

It likely depends on the cause: goods that came back or never arrived look like a
cancelled sale, a buyer who kept them like a bad debt. It matters only where we
collect the tax ourselves, not where the carrier pays it at the border. It comes back
with the first tax filing: the disputes keep their cause, amount and country, so
relief can be worked out afterwards.

## 7. Compliance touchpoints (named, not answered)

- The merchant contract must allow the deduction and its fee.
- The buyer's data in evidence goes to the PSP and the card issuer (privacy notice).

## 8. Rules this applies

As `design-refunds.md` §13.
