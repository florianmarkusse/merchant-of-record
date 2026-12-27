# Disputes (slice 8d)

Status: built. The dispute, its money, who bears it and our answers are in
`mor.disputes` (§2 to §4), its settlement lines in `mor.settlement.dispute_lines`, its staff pages in
`mor.web.staff_disputes` and its API in `mor.web.api`.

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

## 4. Answers, the pages and the API

**An answer** (`dispute_answer`) is evidence or, without any, that we accept the
dispute: the buyer keeps the money. A person decides on it, and what they sent is kept as
it was (`dispute_evidence`, append-only).

- One effect consumer sends both (`psp_dispute_answer`), under the account's
  `evidence_guard`. It moves no money, yet at some PSPs it happens once and it cannot be
  taken back. So a lost reply is asked again with the same key on `vendor_constraint`,
  and on `none` waits for a person (`needs_person`), who looks at the PSP and may answer
  again. A PSP that could not be reached is asked again either way.
- **The PSP's reply ends the answer, never moves the dispute**: the state follows its
  events alone (§2). Each answer that ended asks for them, so a polled account
  hears at once.
- An inquiry and the dispute it becomes are answered once each: the answer keeps which
  of them the PSP took it for.
- Refused before anything is sent (`answer_blocker`): while one is on its way, once the
  dispute is over or answered, at the deadline, and accepting an inquiry, which took no
  money. The form names the number of the answer it is, so one sent twice answers once.

**The staff pages.** The list has what waits for a person first: to answer, by deadline,
and lost with nobody bearing it. Below it stands what disputes left undone elsewhere:
returns and cancelled orders whose refund no longer fits (`taken_by_dispute`), and
settlement lines whose money the PSP never told of. A dispute's page has its events,
answers, decisions, settlement lines and the merchant's words, and three forms:

- **Evidence**, with the invoice, the parcel's carrier, tracking and delivery, the
  delivery address and any refund filled in. A person can change all of it, and writes
  why the payment is right.
- **Accept**, with a box to tick.
- **Who bears it** (§3), once it is lost.

**The merchant's API.** `GET /v1/disputes` (by `state`, 100 at a time), `GET
/v1/disputes/{id}`, and `disputes` on the order. A merchant sees the decision, not our note
on it, and no dispute of a second capture, whose money was never its own. `POST
/v1/disputes/{id}/statements` sends us text for the evidence (`dispute_statement`), for as
long as evidence can still be sent. We submit, as the dispute is against us.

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

- The transition table is total; money entries balance
  (`tests/disputes/test_dispute_properties.py`).
- The flow machine (`dispute-flow` in `tests/flow/test_dispute_flow_fuzz.py`) and the
  concurrent runs (`dispute-runs` in `tests/concurrent/test_dispute_runs.py`) share their
  actions and checks (`tests/flow/dispute_actions.py`, `dispute_checks.py`), beside those
  of refunds and settlement.
- After every action: each dispute stands where all its events put it; `dispute_held` is
  what was taken, less what came back or was lost; a loss is borne by exactly one side, as
  the newest decision on it says; a settlement line is booked only for a move we heard of;
  an answer the PSP took is there as we wrote it, for the inquiry or the dispute as we
  say, and never reaches it twice without a key; and no refund starts while a dispute is
  open, nor for more than a lost one left. Why an answer, a decision or a refund is
  refused is worked out beside the code.
- After draining, each dispute ended by its bank: ours stand as the PSP's do, with all
  their news; no answer is on its way; and what a dispute held up was refunded, unless it
  took the money.
- A concurrent run starts at a scene where people and steps that must not both win meet
  over one dispute, such as a decision beside the win that ends its loss: each is a
  milestone.
- Left out of both is a return beside a dispute, which has a test by hand
  (`test_a_return_that_came_back_meanwhile_is_refunded_after`).

**Open**: a decision takes no more of the conversion fee than refunds and other disputes
left, but a refund made after a decision takes its units' whole share of it. Where a
partly disputed payment is refunded later, the two can come to a few percent more than
the buyer paid of it (56% lost, then one of two units refunded: SGD 1.06 of 1.00), which
we bear. Whether the merchant bears that, or we go on doing so, is for the owner.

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
