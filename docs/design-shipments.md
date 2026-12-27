# Shipments: booking, tracking and milestones (slice 6)

Status: built.

## 1. What this covers

Applies `design-architecture.md` §5, §6, §7 and §9 (booking, tracking) to
shipments against the fake carrier in every mode. Slice 5 left a paid
order (`order_paid`); this slice books its label, follows the parcel and
records its milestones.

Out of scope (later slices): the carrier invoice and its ledger entries
(slice 7), returns and refunds (slice 8; cancelling an order is in
`design-refunds.md` §7, and what it does to a shipment is said here),
releasing the merchant's money on delivery (slice 9), a real carrier module
(slice 10), the merchant dashboard (merchant surfaces).
Booking and tracking move no money, so this slice writes no journal
entries.

## 2. Accounts and capabilities

`carrier_account` gains the capability columns `psp_account` already has,
so feature code switches on the account's values, never on a provider:

- `book_guard duplicate_guard` (`design-architecture.md` §5). Booking may be
  `compensable`: a label never handed over costs nothing and is
  cancelled. Cancel needs no guard: cancelling a label twice leaves it
  cancelled.
- `cancel_mode`: `api`, or `by_hand` where the carrier has no call for it, so that a
  person asks it.
- `tracking_mode carrier_tracking_mode`: `push_fat`, `push_thin`, `poll`
  (DHL Express polls, FedEx pushes signed webhooks, `design-logistics.md`
  §1).
- `poll_interval_s`, `webhook_secret` and `credentials_ref`, with the same
  CHECK as `psp_account` (a fake account has no `credentials_ref`).

One account per carrier stays (`UNIQUE (carrier)`): the quote's service
names the carrier, the carrier names the account. The seed makes one for
every carrier a route names, and spreads the wirings over them in carrier
order (`CARRIER_WIRINGS` in `mor.seed`), printing which carrier has which,
so the test setup exercises every mode; the fuzzer makes its own account
with a drawn guard. A routing row per merchant (`psp_route`'s shape) comes
with the first vendor sandbox account, as `design-architecture.md` §6 says.

## 3. The fake carrier

`mor.dev_vendors.carrier` grows from the rate call into a carrier, in the
other fakes' shape (flavour in the path, state in `fake_vendor`, events
released only when told):

```
POST A/rates                a live price (design-quote.md §4)
POST A/shipments            book: label PDF, commercial invoice PDF,
                            tracking number, export declaration number
GET  A/shipments?reference  every label with our reference, live or
                            cancelled, with its documents
POST A/shipments/{tn}/cancel   not `plain`; 409 once the label is scanned
POST A/shipments/{tn}/cancel-by-phone   the same, for a person who calls
POST /_fake/carrier/faults  {"operation", "fault"}: script the next call
                            of `rate`, `book`, `find` or `cancel` to fail
POST A/webhooks             {"url", "secret", "payload": fat | thin}
POST A/events/release       {"tracking_number", "step"?, "all"?, "push"?,
                            "dated_ahead"?}:
                            the label's next event, a named later step
                            (out of order) or the rest of its script
                            (dev page, fuzzer), pushed at once if
                            subscribed
POST A/events/redeliver     push again the events whose push failed
GET  A/tracking?tracking_number   every released event of one label
                            (the poll, and what a thin push points at)
```

`A` is `/_fake/carrier/{flavour}/{account}`, the flavour one of `keyed`,
`cancellable` or `plain`, matching the account's `book_guard`. The
scenario comes from values in the request: a receiver whose first address
line starts with `REFUSE` is a refused address (a postcode is checked by
format at checkout, so it cannot carry the word), an item description
starting `REFUSE` is refused customs data. The first address line also
picks the label's tracking script: `LOST`, `FOUND` (lost, then delivered),
`DESTROY` (as it could not be delivered), `RETURN`, `WITHDRAW` (a delivery
corrected, then delivered again), anything else delivered
(`SCRIPTS` in `mor.dev_vendors.carrier`). The events carry the carrier's own
codes (`customs_hold`, `customs_released`, `delivery_corrected`, …),
which the provider module maps to our event kinds (§7). A step
occurred between booking and its release, in script order, so a step released
out of turn arrives out of order. `dated_ahead` dates a release 8 hours after
it occurred, as a time zone misread would. A fat push carries the event, a thin one its id and
tracking number; both are signed (HMAC-SHA256 over the body,
`Carrier-Signature`). Polling is per tracking number, as a shipment is
polled on its own, never through an account-wide cursor. Faults: a 500
before or after the work, a timeout after the work (`track` takes a 500
or a timeout); per release a push sent twice or with a bad signature, and
a step released out of turn. Its labels, numbered
from a sequence, are rows per reference: the fuzzer's proof that nothing
was booked twice. Its PDFs are one-page WeasyPrint renders of its own
markup.

## 4. What checkout refuses

A paid order must be shippable, so what a shipment needs is checked when
the session (or an estimate) is created, never after the buyer paid.

**Apparel only.** A line of any category but `apparel` is refused with
422 `category_not_offered`. The product gate and the other categories
wait until the whole flow is built (§12).

**Our classification.** Correct HS classification is the importer of
record's responsibility, and as merchant of record that is our side
(`design-quote.md` decision 2), so we decide a code before a line is sold:

```
sku_classification  id, merchant_id, merchant_sku, number, hs_code,
                    actor_kind, actor_id, created_at,
                    product_classification_id (empty for a SKU set on its own)
                    append-only; the highest number per (merchant_id,
                    merchant_sku) is in force
```

- The number is taken under the merchant's row lock (`lock_merchant`), so
  of two codes set at once the second to commit is in force.
- `merchant_sku` is required on every line; the merchant's `hs_code`
  stays optional and is only a hint.
- A line whose SKU has no classification is refused with 422
  `classification_needed`, naming the SKU. The session line stores the
  classification it used (`classification_id`) and our code (`hs_code`)
  beside the merchant's (`merchant_hs_code`), so a later
  reclassification never changes what was sold or declared.
- The quote, the estimate and the customs lines use our code, never the
  merchant's.
- Staff classify on `/staff/classifications`: a form for merchant, SKU
  and code, and the codes in force per merchant, each changeable. The
  person is recorded as the actor. A product's code is set on
  `/staff/products` and goes to each of its SKUs (`design-storefront.md`
  §4). Until the merchant surfaces, a
  merchant sends its new SKUs to us by hand; a list of refused SKUs
  comes with the dashboard. The seed classifies the Sandbox Shop's
  SKUs.

**The merchant's ship-from address.** The label needs one (the pickup
and the shipper field, `design-logistics.md` §6). A `merchant_ship_from` row
per change, append-only, the highest number in force (taken under the
merchant's row lock); set by
`python -m mor.merchants ship-from mer_… …` and by the seed. The shipment
names the row in force at its creation, so a later change never alters a
booked waybill. Its country must be the origin of a service we offer: the
CLI checks that against the market data in force when it is set. The
quote and the estimate offer only services whose origin is the
ship-from's country (`routes_from` in `mor.quote.shipping`). The
shipment checks it once more when it is created (§6), since the address
can change between the quote and the payment.

A merchant without one cannot open a checkout session or ask for an
estimate: either answers 422 `ship_from_missing`. An order we cannot
ship is a refund waiting to happen, so it is refused before the buyer
pays, not held after.

## 5. The shipment

```
shipment               id, order_id, sequence (0 to the buyer, returns
                       from 1), carrier, carrier_account_id, service,
                       market_load_id (the routing version), parcel
                       columns, ship_from_id, receiver_address_id; of a
                       return in their place return_id UNIQUE,
                       shipper_address_id, receiver_choice_id;
                       incoterm, booking_state, failure, detail,
                       tracking_status, polling_state, polling_since,
                       poll_number, tracking_number,
                       export_declaration_no, created_at, updated_at
                       UNIQUE (order_id, sequence)
shipment_customs_line  shipment_id, line_no, description, hs_code,
                       origin, quantity, value_minor, currency
                       (from checkout_session_line, frozen; append-only)
carrier_request        shipment_id, operation (book | cancel), number,
                       idempotency_key UNIQUE, state, sends,
                       target_tracking_number (a cancel's label), result
                       UNIQUE (shipment_id, operation, number)
shipment_document      shipment_id, kind (label | commercial_invoice),
                       content_type, body bytea; once per kind,
                       append-only
```

- The ship-from and the receiver are referenced, not copied: both tables
  are append-only, so the row in force when the shipment was made is its
  copy, and a later change never alters a booked waybill. A return goes from the
  buyer's address to the one in the merchant's return choice
  (`design-refunds.md` §8): a CHECK keeps the two journeys apart, and in code they
  are `ToBuyer` and `OfReturn`.
- `carrier_account_id` is empty only on a shipment that failed for want
  of an account (`no_carrier_account`); a person books it again once the
  account exists.
- `incoterm` is `ddp` when the chosen option charged the buyer something
  the border collects (the quote offers that only on a duty-paid service,
  whose carrier pays it and bills us), else `dap`: nothing is due.
- A customs line's value is the sold line's unit price times its
  quantity, in its currency, under our HS code.

Two closed sets, not one, because they are two machines that change
independently (a scan can arrive while we deduplicate labels):

- **Booking state**, which we drive: `booking → labelled`, with
  `deduplicating` (a `compensable` resend may have made extra labels),
  `label_failed` (a typed refusal, its reason stored) and `needs_person`
  (no answer on a `none` guard and the carrier does not find it). An order that is
  cancelled takes it to `cancelling`, and from there to `cancelled` or, too late, back
  to `labelled` (`design-refunds.md` §7).
- **Tracking status**, derived from events (§7): `none`, `picked_up`,
  `in_transit`, `held_at_customs`, `delivered`, `returning`, `returned`,
  `lost`, `destroyed`.

## 6. Booking

```
order_paid ─▶ shipment_create (local, order lock): shipment `booking`,
              customs lines, request #1 not sent; shipment_created
shipment_created ┐
shipment_booking_retried ┴▶ carrier_book (effect, shipment lock)
    prepare:  still `booking`? mark the open request `sent`
    call:     book, with our shipment id as the shipper reference and
              the request id as the idempotency key
    complete: Booked → `labelled`, documents and numbers stored,
              shipment_label_booked
              Refused → `label_failed`, shipment_label_failed
              Unavailable / OutcomeUnknown → deferred, stays `booking`
```

If the ship-from in force at `shipment_create` is not in the chosen
service's origin country (`ship_from_elsewhere`), or the service's carrier
has no account (`no_carrier_account`), the shipment is created
`label_failed` with that reason and no request, and a person takes it
from there as below. An answer that is not what the carrier documents,
on a booking, a lookup or a cancel, also goes to a person
(`needs_person`, with the answer in `detail`).

After a `sent` with no result, the account's `book_guard` decides, as in
the payment attempt: send again with the same key; send again and move
to `deduplicating`; or look up by reference only, found → `labelled`,
not found → `needs_person` and `shipment_needs_person`. In
`deduplicating`, `find_by_reference` lists every label for the shipment;
the one we recorded stays, each other gets a `cancel` request, then back
to `labelled`. The carrier refuses for a label it has scanned: the parcel goes by that
one, so it is kept and the other cancelled. Two scanned labels are for a person.

A person on `/staff/shipments` can book again a `label_failed` or
`needs_person` shipment (request number + 1, `shipment_booking_retried`,
the person as actor), unless its ship-from is still outside the service's
origin (it never changes: that one is booked with the carrier by hand) or
its carrier still has no account. Correcting the merchant's data waits
for the merchant surfaces; until then the fix is made with the carrier
and the merchant by hand, then booked again. On a `none` guard after a
lost answer the person checks with the carrier first: it may hold a label
already.

The merchant gets the label from `GET /v1/orders/{id}/label` (PDF, 404
until labelled), and the order in the API has a `shipment` object (id,
booking state, tracking status, carrier, service, tracking number,
`label_url` once labelled).

## 7. Tracking

```
webhook (fat or thin) or poll page ─▶ carrier_inbox (raw, per account)
    + carrier_inbox_stored
carrier_inbox_decode (local, per account): each event to the shipment
    whose label has its tracking number, as carrier_event_received; a
    thin webhook → shipment_events_wanted; a tracking number no shipment
    has yet → a carrier_event_unmatched row (once per carrier event id)
    and its fact
carrier_event_unmatched ┐
shipment_label_booked   ┴▶ carrier_event_match (local): the stored
    unmatched events of the tracking number, once a shipment has it,
    sent on as the decoder would have
shipment_event_apply (local, shipment lock): the event once
    (UNIQUE (shipment_id, carrier_event_id)), status = derive_status(all
    events), each milestone its change reaches inserted
    (UNIQUE (shipment_id, milestone, number)) with its fact
shipment_label_booked ─▶ shipment_tracking_start: on a `poll` account,
    the first shipment_poll_due
shipment_poll_due ┐
shipment_events_wanted ┴▶ carrier_poll (effect): fetch the shipment's
    events by its tracking number into the inbox; a poll schedules the
    next, or ends the polling
```

**The inbox.** `carrier_inbox` has `psp_inbox`'s shape, and what every
inbox shares is in `mor.vendor_inbox` (`design-messaging.md` §7): the body
hash only says "these bytes are stored", which saves a stored row and a
decode for every unchanged poll page; the guard against a duplicate
event is the carrier's event id. `mode` is the account's tracking mode
the bytes came by. The webhook route is `/webhooks/carrier/{account}`: an
unknown or polling account is 404, a bad signature 401, anything else is
stored raw and answered 200. The seed subscribes each pushing account at
the fake, fat or thin by its mode.

**Our event kinds.** Each provider module maps its carrier's codes onto
one closed set, `ShipmentEventKind`: `picked_up`, `in_transit`,
`held_at_customs`, `customs_released`, `delivered`,
`delivery_withdrawn`, `returning`, `returned`, `lost`, `destroyed` (by the
carrier, as it could not be delivered), and `other` for a code it does not
know, kept with the carrier's own code (`carrier_code`), so a carrier adding
a code never stops the events beside it. `derive_status` ignores `other`.

**Matching.** An event names its label by tracking number, never by our
reference: an extra label a `compensable` resend made carries our
reference too, and its events are not the shipment's. Only a shipment that has its
label is matched, one being cancelled or cancelled included: one still sorting out
extra labels has the number it means to keep, but a person may yet book another in its
place. An event can name
a label before we know it is ours: the booking's answer was lost, or
extra labels are being sorted out. As a bank credit and its payout do
(`design-payments.md` §7, the bank statement), both sides run the match:
the unmatched row is committed with `carrier_event_unmatched`, the
tracking number with `shipment_label_booked`, and each fact runs
`carrier_event_match`, so whichever commits second sees both. Neither
side locks: an event matched by both is sent on twice, and its id
records it once. The match decodes the stored body again (the raw bytes
stay the only source); a thin notice becomes one `shipment_events_wanted`.
An unmatched row is never updated: whether its label became ours is read
from `shipment`, and the staff page lists those still naming no
shipment, such as a cancelled extra label's.

**The status.** `derive_status(events: frozenset[ShipmentEvent]) ->
TrackingStatus` (`mor.shipments.tracking`), pure, over the events recorded for
the shipment, so it depends on the set alone:

- A journey's end wins over any scan: `returned`, then `destroyed`, then
  `delivered`, then `lost`, as a lost parcel may turn up and be delivered. The buyer
  of a destroyed one has nothing, whatever a scan said. A delivery with a
  `delivery_withdrawn` at or after it is void; at one date with it, void too,
  which holds the merchant's money rather than releasing it.
- Otherwise the latest event decides, so a second hold shows after a release.
  `customs_released` and `delivery_withdrawn` mean `in_transit`; `other` is
  skipped.
- "Latest" goes by the date an event counts from, then the carrier's own date,
  then how far along its journey the parcel was: never by the event id, which
  says nothing of order.

**An event dated ahead** of its receipt counts from when we received it, so no
return window stays open too long and no wrong date holds a status. The
carrier's own date is stored beside it. The likely cause is ours, a time zone
misread, so the staff shipments page counts such events per carrier, and by how
much. When a whole page is hours ahead its events all count from one moment, and
the carrier's own dates still order them. Dates hours too early look like any
others: the first real carrier's module checks its time zone against events
whose moment we know (slice 10).

Milestones: `picked_up`, `held_at_customs`, `delivered`,
`delivery_withdrawn`, `returning`, `returned`, `lost`, `destroyed`, one fact type each
(`shipment_delivered`, …), so a consumer subscribes to the one it needs
(slice 9 takes `shipment_delivered`). They follow from the change of the
derived status (`milestones_reached`), never from an event alone:

- A milestone is reached each time the status enters it, numbered from 1 per
  shipment and milestone; its fact carries the number, and a consumer that
  wants only the first takes 1. Were each sent once, a parcel delivered again
  after a withdrawal would wake nobody, and the merchant's money would stay
  held; a second withdrawal after the payout would never be deducted.
- `delivery_withdrawn` is reached when the status leaves `delivered` for
  anything but `returned`, before the milestone of the new status, if any. So
  deliveries and withdrawals take turns, and a parcel destroyed after a delivery
  holds the merchant's money again. A withdrawal that arrives after the
  next delivery changes no status and reaches nothing.
- A status that late events passed over is never reached: a delivery scan that
  comes after `returned` releases no money.
- The facts may arrive in any order, so a payout reads the status itself
  (`design-payouts.md` §1). A milestone is never removed.

**Polling** (`mor.shipments.polling`), of a labelled shipment on a `poll`
account. How long it has had no news decides when it is polled next. News is an
event not recorded before; the time runs from the latest one's receipt, or from
when polling started:

| Without news for | Polled every |
|---|---|
| under 3 days | the account's `poll_interval_s` |
| 3 to 14 days | 12 hours, or the account's interval if longer |
| 14 to 45 days | a day, or the account's interval if longer |
| 45 days | no more: the staff list |

- `polling_state` is `not_polled`, `polling`, `over` or `stopped`. A shipment has
  one poll due at a time, the one that carries its `poll_number`; any other does
  nothing, so a fact met again starts no second chain. A return opened again is asked
  anew at once: the poll that was due, or whose page is on its way, schedules none.
- The page just fetched is not applied yet when the next poll is scheduled. An
  event in it not recorded yet counts as news, so the next poll comes after the
  account's interval and decides with it. By the events, not the bytes: a
  carrier may put the time on every page.
- `over`: at `returned` or `destroyed`, or when the return window closes. The
  window can move with no new milestone, so each poll reads it under the lock. A
  delivered parcel has no news to expect, so it never stops for want of it, however
  long the window. Its last poll is at the close itself: a delivery withdrawn after the
  merchant's money is released costs us. So slice 9 waits for `over` on a polled
  account before it releases any.
- `stopped`: a parcel whose scans just cease reaches no end. It goes on the staff
  list, and a person who has asked the carrier polls it again, from the top of
  the table. `lost` ends nothing, as a lost parcel may turn up.
- A failed fetch is tried again and is not silence: only an answered one ends the
  polling. What a thin webhook announced is always fetched, and schedules nothing.
- A return is a shipment of its own, followed by its own polls. Its delivery is
  its end, and one never scanned is `over` after 45 days, not `stopped`: its buyer
  may never send it. A person who opens the return again starts its polls again. Time
  only starts a poll; what follows is decided under the shipment's lock.

The window's length per buyer country is legal input not yet given
(`design-merchant-surfaces.md` §9, question 1), so it is market data,
`return_windows.csv`: 14 days everywhere, `placeholder` until answered. Slices 8
and 9 read the same end as the polls.

**The return window.**
- `build_quote` picks the window (`mor.quote.return_windows`): the country's, else
  the longest of its groups', else the default. The quote stores its days, so
  what was sold never changes with the data. Prod refuses a placeholder at the
  quote, as for fees, and no quote is given without a window.
- `shipment.return_window_ends_at` is derived from the recorded events
  (`derive_return_window_end`), never set by a milestone: it counts from the
  latest delivery that no withdrawal follows, and is empty without one. A second
  delivery heard of before the withdrawal between them reaches no milestone, yet
  the window has to run from it. A parcel returned after a delivery keeps it, and so
  does a destroyed one. The delivery of a buyer's return opens none.
- It ends one day after `days` whole days: a period in law runs to the end of its
  last calendar day where the buyer is, and we do not know the buyer's time zone.
  So it may close up to a day late, never early.

**The pages.**
- The order page says in one sentence where the parcel is, then its tracking
  number and its milestones. A booking that failed or waits on a person reads as
  a parcel being prepared: that is ours to solve. The tracking number shows once
  labelled, and not of a label that is cancelled or to be. No refund is promised for
  a lost, returned or destroyed parcel, as a person confirms each
  (`design-refunds.md` §8). The page waits for the invoice only, never for tracking.
- The API's `shipment.milestones` has each with its number and `occurred_at`.
- A milestone's date is its event's, never after its receipt (`counted_at`), not
  when we processed it. They are listed in the order reached (`place`): the
  worker's batch shares one `reached_at`, so that does not tell them apart.
- The staff page lists the tracking numbers no labelled shipment has, those we
  cannot explain before the extra labels we cancel; and per carrier the events
  dated ahead beside its shortest delay between an event's date and its receipt.
  A push comes within minutes, so a shortest delay of whole hours means its dates
  are read too early. Only the last 30 days count, or older events would hide a
  mistake that starts later. A polled event also waited for its poll, so a
  polling carrier has no such figure.

**Corrections.** No rule fits every carrier, so a person can put a status right
(`mor.shipments.corrections`). A correction is about events, never about the
status: a pinned status would have to say what the carrier's next scan does to it.

```
shipment_correction    shipment_id, number (PK together), action,
                       kind + occurred_at (state), or the event it is about:
                       carrier_event_id | stated_number,
                       reason, actor_kind, actor_id, created_at; append-only
```

- A person may `state` an event (any kind but `other`, `customs_released` and
  `delivery_withdrawn`, which the other actions cover), `disregard` one, the
  carrier's or a stated one, and `count_again` one disregarded. A stated moment
  lies between the shipment's making and now: a wrong year would close the return
  window and release the merchant's money.
- `derive_status` and the return window read the *events in force*
  (`events_in_force`): the carrier's but for those disregarded, and the stated.
  The carrier's own rows never change, and its next event counts as ever. A page
  fetched again brings a disregarded event under its own id, so it stays so.
- The staff page of one shipment, `/staff/shipments/{id}`, has every event, the
  bytes it came from, the corrections and the milestones. A correction is first
  shown with what it would change; confirming it takes the shipment's lock and is
  refused if the outcome is no longer the one shown. That holds the next number
  too, so a form sent twice corrects once.
- One person is enough, with a reason. Whether a stated delivery, which starts the
  clock that releases money, needs a second one is decided with staff sign-in.
- It sends the milestones its change reaches, as a carrier's event does, so no
  consumer knows a correction. A milestone already sent stays: facts only wake a
  consumer, which reads the status under the lock.
- `return_withdrawn` is reached when the status leaves `returned`, which no
  carrier event can do; slice 8 may have refunded by then. `delivered` may be
  reached again after it. A `lost` or `destroyed` corrected away sends nothing of its
  own.
- A milestone row names its cause, a carrier event or a correction, and stores
  its own date and its place among the shipment's milestones. The date is that of
  the event that gives the status, and for a withdrawal that of what withdrew it.
- After a correction, a shipment whose polling is `over` or `stopped` is polled at
  once, and that poll decides what follows. A stopped parcel stated as delivered so
  still reaches `over`, which slice 9 waits for.
- The buyer and the merchant see the milestones, never the reason or the person.

**A changed rule** (`mor.shipments.rule_run`). The likelier mistakes are in how we
read a carrier's events (a code we did not know, a time zone), so running a rule
again decodes the stored bytes again:

```
uv run python -m mor.shipments rule-run                      # what it would change
uv run python -m mor.shipments rule-run --write --reason …   # change it

shipment_event_reading   shipment_id, carrier_event_id, correction_number (PK
                         together), kind, occurred_at; append-only
```

- The run is a row in `shipment_correction` (`rule_run`, about no one event), so
  every milestone keeps a cause. An event read otherwise gets a row in
  `shipment_event_reading`; the last run's counts, and what was first read stays in
  `shipment_event`. An event a person disregarded stays so.
- An event read otherwise is written even when the status, the window and the
  milestones stay as they are; the list counts those apart. Left as it was, it
  would stand beside events the new rule read: a hold misdated seven hours late
  outlasts the scan that ended it.
- Each shipment is decided again under its lock, in a transaction of its own, and
  one the rule leaves as it is gets no row. So a run that was stopped is run again,
  and does the rest. It runs once every worker has the new rule.
- It sends milestones and polls again as a person's correction does. A run that
  moves many finished parcels asks their carriers once for each.
- A rule that no longer finds an event in the bytes it came from is wrong about
  them: the shipment is named and left as it is, and the command exits 1.
- The staff page of a shipment shows the run among its corrections and which run
  reads an event so; its carriers' dates are counted as last read.

## 8. Facts and consumers

Facts: `shipment_created`, `shipment_label_booked`,
`shipment_label_failed`, `shipment_needs_person`,
`shipment_booking_retried`, `carrier_inbox_stored`,
`carrier_event_received`, `carrier_event_unmatched`,
`shipment_events_wanted`, `shipment_poll_due`, `shipment_cancel_wanted`,
`shipment_cancelled`, `shipment_cancel_refused` and the nine milestone
facts. Consumers: `shipment_create`, `carrier_book`,
`carrier_inbox_decode`, `carrier_event_match`, `shipment_event_apply`,
`shipment_tracking_start`, `carrier_poll`, `carrier_cancel`,
`shipment_cancel_refund`. `carrier_inbox_stored` and
`carrier_event_unmatched` belong to the carrier account, the rest to the
shipment. Ids are typed (`ShipmentId`, `CarrierRequestId`,
`CarrierInboxId`, `CarrierEventId`).

## 9. Testing and fuzzing

- Properties: `derive_status` gives the same status for every order and
  duplication of a set of events, and for a page whose dates are all hours
  ahead, and takes each of the fake's scripts through its known statuses; the decoders give a typed record or a
  typed error for any bytes.
- Booking tests (`tests/shipments/test_booking.py`): the customs lines
  carry every sold line at its value, a lost answer under each guard, a
  refusal, a ship-from moved after the quote, a carrier without an
  account, book again, the label through the API.
- A flow machine, `tests/flow/test_shipment_flow_fuzz.py`, starting deep:
  one to three paid orders, nothing shipped. Built for booking: a drawn
  guard, buyers whose address the carrier refuses, faults planned per
  run, crashes around a booking or inside a local step, lost answers, a
  person booking again. After every action: a `keyed` or `plain` carrier
  never holds two labels for a shipment, a `cancellable` one only while
  it books or sorts them out; a labelled shipment's label is live with
  both documents stored; a failed or stuck one has none live. After
  draining, and a person booking every stuck one again: each shipment
  labelled with exactly one live label, or its address refused. Reach
  milestones: labelled under each guard, an extra label cancelled,
  `needs_person`, `label_failed`, booked again. Its soak target is
  `shipment-flow`.
- Cancelling in the machine, in one run in two (`design-refunds.md` §11): an order is
  cancelled wherever its shipment is, once a booking's answer was lost, or after a scan
  we have not heard of; a person asks the carrier; a cancelled label is scanned; the
  worker dies in the step that refunds; units were refunded before. One parcel goes by
  one label, so the fake scans at most one live label of a shipment.
- Tracking in the machine: setup draws the account's
  tracking mode too; actions release a live label's next events, the
  rest of its script or a later step out of turn, pushed once, twice or
  badly signed; failed pushes are redelivered; a booking's answer is lost and the
  carrier pushes the label's first event before we know it, then either
  nothing, the event decoded (its match still due), decoded and its
  match run before the label, or decoded and the booking sent again
  (both sides' matches due), then perhaps both matches run. That action
  is drawn only while the booking would reach the carrier and make a
  label, and in one run in three the deep start ends with it, the
  shipments made first, so its orders come in many runs. After every
  action an event reaches a shipment only if it is its kept label's
  (`tests/flow/tracking_checks.py`).
  After draining, failed pushes redelivered and every stopped shipment polled
  again: every event the fake released for a kept label reached its
  shipment, and under pushes every other label's event is kept
  unmatched. Reach milestones: each tracking mode, an event pushed
  before its label was ours, matched, a match before the label, both
  sides matching, an extra label's event kept unmatched, the push
  faults, and crashes and redelivery in both new consumers.
  The match has three cases, by when the decoder looks up the tracking
  number and when each side commits: it looks after the label committed
  (it matches directly); it looks and commits before the label (the
  label's match takes the event); it looks before the label commits and
  commits after (only the stored event's own match takes it). The
  fuzzer runs one transaction at a time, so it reaches the first two
  only; `tests/shipments/test_carrier_inbox.py` holds the decoder's
  transaction open on a second connection for the third. A planted bug
  on each side fails the test for its case.
- Statuses, in the machine and the concurrent run: after
  every action each status is `derive_status` of the recorded events; after
  draining, every event the fake released for a kept label is recorded and the
  status is the one the fake's own rows give. Buyers' addresses draw every
  script, and in one run in four the carrier may date events ahead. The
  concurrent run also hands one due event to two tasks. A dropped shipment lock
  fails it.
- Milestones, in the machine and the concurrent run, after
  every action and after draining (`check_milestones`): each row has one fact,
  numbers have no gap, deliveries and withdrawals take turns, the event that
  brought a shipment to a milestone is one that can have, and the status is the
  milestone it entered last. Reach: each but the withdrawal of a return, and a
  parcel delivered again. The properties of the decoders and of `derive_status` are in the
  `properties` soak target.
- Polling, in the machine and the concurrent run, after every
  action (`tests/flow/polling_checks.py`, the times written out again there): a
  polled shipment has one poll due, its numbers used once each, no later than its
  quiet time allows, and any other has none; `over` and `stopped` are only
  reached for their reason. Hours to weeks pass in one action. After draining,
  46 more days without news end every polling. What the carrier released once the
  polling was over or stopped is the only event that may never reach us, so an end a
  person stated stands though the carrier then says otherwise. One rule walks a
  delivery withdrawn as its window closes, and one has a polled label's booking met
  again: alone, their steps hardly ever line up, and a planted second chain of
  polls went unseen for 65 runs.
  The concurrent run lets the weeks pass once every label is booked, or the quotes
  would lapse, and hands one booked label to two tasks: without the lock, the start
  of polling makes two chains.
- The pages: `tests/web/test_tracking_pages.py`, and the browser
  smoke suite follows a parcel to its delivery on the order page.
- Corrections, in the machine and the concurrent run
  (`tests/flow/correction_actions.py`): a person states an event, turns one that
  counts into one that does not or back, or undoes the event that gives the status,
  which by chance is hardly ever drawn. What was shown is what happens. In the
  concurrent run it is confirmed some turns later, and refused if an event came
  between. Polling that ended was polled since the last correction.
- A changed rule, in the machine and the concurrent run
  (`tests/flow/rule_run_actions.py`): after every action, running the rule again
  changes nothing. The rule never changes within a run, so an older one is played: a
  run that reads one event as its bytes do not say, then the rule as it is, which
  puts that event right and leaves the status as it was. In the concurrent run it
  goes over every shipment some turns later, workers beside it. A dropped shipment
  lock went unseen there for 60 runs, so `tests/shipments/test_rule_run.py` pins a
  run beside a delivery, and two runs at once.

## 10. Compliance touchpoints (named, not answered)

- Whose names go in the shipper, exporter and seller fields, and whether
  our entity may hold the account for exports from VN
  (`design-logistics.md` §6, adviser and carrier).
- The merchant's HS code is a hint; classification is ours (§4), and
  ours is the declared code.
- The buyer's address goes to the carrier: the privacy notice names
  carriers as recipients (consumer law adviser).
- The export declaration number is kept on every shipment for the duty
  free re-import of a return (`design-logistics.md` §5).

## 11. Rules this applies

Facts only, consumers that take facts late, twice and out of order; a row
lock around every read-then-write; the vendor's own id as the inbound
guard; the duplicate guard after a call with no answer, never a clock;
capabilities as account data and the registry as the only place that
matches on a provider; fakes over HTTP in every mode; typed ids;
expected failures returned, a vendor's mistake never a raise.

## 12. Scope

- **Pickup** is not an operation of its own in this slice: the booking
  asks for a pickup at the ship-from address, and the fake accepts it. A
  separate `book_pickup` comes if the chosen carrier needs one (checked
  in its current API docs when slice 10 starts).
- **Apparel only.** Checkout takes the `apparel` category alone; a line
  of any other category is refused at session creation with 422
  `category_not_offered`. The product gate (`design-logistics.md` §2, §7:
  `product_category` against the destination, `food_contact`,
  `wood_species`) and the other categories wait until the whole flow is
  built and we expand. The other categories stay in
  `docs/markets/categories.csv` and their research stays.

