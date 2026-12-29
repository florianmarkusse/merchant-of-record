# Architecture: the whole flow, with logistics in detail

Status: design confirmed. Where the build stands and what
comes next is `docs/README.md`; each slice's detail is in its own plan.

This is the one design for the whole flow: checkout, tax and duty,
payment, shipment, carrier invoice, returns and payout. Logistics gets
the detail here (§7 to §9) because no slice plan covers it yet.

## 1. Three rules that shape everything

**1. A lock or a constraint guards; time only triggers.** Whether an
action is safe, whether work is already being done, and whether something
has already happened are answered by a database lock or a unique
constraint, never by comparing clocks. There are no leases, no "claimed
more than 5 minutes ago, so take it over", no "probably finished by now",
no keys that stop counting after a window. Time may do two things only:
start work (a retry, a poll, a deadline coming due), and be a business
fact we promised someone (a quote valid until 14:35, a 14-day return
window). Even then the decision is taken under the lock (§4).

**2. Every outside party sits behind a port with a fake.** Payment
providers, carriers, the duty source, the payout rail, email. One module
per provider, one registry per port that picks by name, and a fake that
behaves like a real vendor, including its faults (§6).

**3. The flow is fuzzed, not only unit-tested.** Decisions are pure
functions; every step that touches the outside is split so a test can stop
it between any two commits. Hypothesis drives random orders of buyer
actions, vendor events, duplicates, crashes and clock jumps against the
real database and the fakes, and checks money and state invariants after
every step (§10).

## 2. The whole flow

Each row is one aggregate: a record with a closed set of states, changed
only under its own lock. Aggregates talk to each other only through facts
in the outbox.

| # | Stage | Aggregate | Outside party | Fact that ends the stage |
|---|---|---|---|---|
| 1 | Merchant creates a session | `checkout_session` | none | `checkout_session_created` |
| 2 | Buyer gives the address; we price it | `checkout_session` + immutable `quote` | duty source (only for an unknown product, §8) | `quote_made` or `quote_refused` |
| 3 | Buyer pays | `payment_attempt` | PSP | `payment_captured` |
| 4 | Order exists, invoice issued | `order_`, `invoice` | none | `order_paid`, `invoice_issued` |
| 5 | Label booked | `shipment` | carrier | `shipment_label_booked` |
| 6 | Parcel travels | `shipment` (+ append-only events) | carrier | `shipment_delivered` (or `_lost`, `_returned_to_sender`) |
| 7 | Carrier bills us | `carrier_invoice` | carrier | `carrier_invoice_line_matched` |
| 8 | Return or refund, if any | `return_request`, `refund` | carrier, PSP | `return_received`, `refund_succeeded` |
| 9 | Merchant's money released and paid | `payout` | bank rail | `payout_paid` |
| 10 | Tax filed, where we collected it | `tax_filing` | authority or filing service | `tax_filing_paid` |

```
buyer ──▶ web handlers ──▶ one transaction: lock row · change state ·
merchant ─▶ (HTML, JSON)    ledger entry · facts into the outbox
                                    │
                                    ▼
                    workers: pick a due delivery (§5)
                    ├─ local consumer: one transaction, same shape
                    └─ effect consumer: prepare ▸ call ▸ complete
                                    │
              ┌──────────┬──────────┼──────────┬──────────┐
              ▼          ▼          ▼          ▼          ▼
            psp/      carriers/   duties/    rails/     notify/
          registry    registry    registry   registry   registry
              ▲          ▲
   webhooks, polled pages, report files ─▶ vendor inbox (raw, unique key)
                                           ─▶ decoded into our facts
```

The pure centre: pricing (`build_quote`), the tax path rule, every state
transition table, the shipment status derived from its events, and every
ledger posting are plain functions of their arguments. They read no clock,
no database and no environment; `now` is an argument.

## 3. Layout

Language: Python with pyright strict. The team is
fast in it, its libraries cover PSP crypto, JWE, PDF and PostgreSQL, and
pyright strict checks closed sets and exhaustive `match`. C was ruled out
because an internet-facing payment service parses untrusted input all day
and would need its HTTP, JSON, JWT and HTML layers built or vetted by
hand. Rust stays the alternative if Python's lack of runtime type checks
ever becomes the bottleneck.

`mor` stays the placeholder package name. Folders, not a list of every
file; the ones for slices not built yet are where their code will go:

```
src/mor/
  money/ db/ ledger/           the foundation
  messaging/    fact records with versions, the consumer table, the worker
  merchants/    merchant, users, API keys, KYB state
  checkout/     session, sold lines, quote (pure builder + store)
  markets/      country rows, the tax path rule (design-logistics.md §4)
  tax/          one module per jurisdiction, effective-dated rules
  duties/       port, registry, client per duty source
  payments/     attempt, refund, dispute (state machines)
  psp/          port, registry, client per PSP
  orders/       order, invoice
  settlement/   the PSP's settlement lines and payouts
  shipments/    shipment, events, derived status, returns
  carriers/     port, registry, client per carrier, rate cards
  payouts/      payout runs
  rails/        port, registry, client per payout rail
  web/          handlers and typed HTML pages; route table in main.py
  dev_vendors/  the fake vendor servers (§6), never imported by the rest
tests/          mirrors src/mor/, plus tests/flow/ for the fuzzed flow
```

Each provider folder has the same four parts: `port.py` (our records and
result unions, no provider words), `registry.py` (the one place that maps
a name to a module), one client module per provider, and the client for
the fake.

## 4. Locks: the concurrency design

PostgreSQL at READ COMMITTED with explicit locks. Four tools, each with
one job:

| Tool | Guards | Example |
|---|---|---|
| Row lock (`SELECT … FOR UPDATE` on the aggregate's row) | every read-then-write of a state | pay, cancel and expire on one session cannot interleave |
| Unique constraint | "this happened once" | one order per session; one ledger entry per idempotency key; one event per carrier event id |
| Session advisory lock on the aggregate | who is talking to a vendor about this aggregate right now | two workers never book the same label at once |
| Database triggers | invariants no code path may break | ledger lines sum to zero; an entry gets no lines after its commit; ledger and events are append-only |

A session advisory lock is a named lock PostgreSQL holds for a database
connection, across commits, until the connection releases it or dies. That
last part is the point: a crashed worker's lock disappears with its
connection, at once, with no timeout to tune. Workers therefore use
dedicated connections, not a transaction pooler.

Rules:

- **One step locks one aggregate.** Anything that must happen to another
  aggregate goes there as a fact. So lock order cannot cycle, and a
  deadlock PostgreSQL reports is a bug to fix, not something to retry.
  A foreign key locks too: PostgreSQL checks one when a row is inserted, and again when
  a row is updated twice in one transaction, and takes the row it names. So the order
  and the return, which steps lock before a shipment, are locked `FOR NO KEY UPDATE`,
  which such a check does not wait for.
  The one planned exception is a payout run, which decides on a merchant's
  balance: it locks the `merchant` row first, then its own row, always in
  that order. A refund needs no such lock: we owe it whatever the balance
  is, which may go negative (`design-refunds.md` §4).
- **A row that is changed was read under its lock, checked by type.** A
  function that changes a row takes it as its `Locked…` type, which only
  the row's `lock_*` function makes (`design-messaging.md` §5).
- **Handlers never wait on a vendor.** A handler takes the row lock,
  changes state, writes facts, commits. The advisory lock is taken only
  by workers, so a buyer cancelling is never blocked by a carrier call in
  flight; the cancel is recorded, and the call's `complete` finds it. The one
  exception is a merchant opening our app in its shop (`mor.web.shops`): the session
  it asks the shop's token with ends within a minute, so the handler asks itself, under
  the locks a worker would hold (`design-storefront.md` §9).
- **The ledger needs no lock to append** (the idempotency key is unique),
  but a decision that depends on a balance takes the merchant lock, so two
  payouts cannot both spend the same money.
- **Deadlines are decided under the lock.** "Pay" locks the session and
  compares the quote's `valid_until` with the `now` it was given; "expire"
  locks the same row. Whichever gets the lock first wins, and the other
  sees the new state. A payment captured for a stored quote is always
  honoured, even if the capture arrives after the quote's time: the buyer
  paid a price we showed.
- **No expiring keys of our own**. Merchant
  idempotency keys, vendor event keys and request keys are kept for good.
  A replay next year is still recognised.

What time is still used for, and only for:

| Use | Kind | How |
|---|---|---|
| Retry a failed call later | trigger | `not_before` on the delivery (§5) |
| Poll tracking; fetch reports | trigger | a scheduled fact (`shipment_poll_due`) |
| Quote validity, return window | business fact | stored on the record, compared under the row lock; a scheduled fact starts the step |
| HTTP client timeout | gives up waiting | the result is `OutcomeUnknown`, a value; it decides nothing |

## 5. Messaging and workers

Facts only: past tense, immutable, versioned, one record type per fact and
version. There are no command messages: "book the label" is the carrier
consumer reacting to `shipment_created`. How facts are stored, routed,
picked up and run is `design-messaging.md`; the shape in short:

- A fact is written to the `outbox` in the same transaction as the state
  change, with one `outbox_delivery` row per consumer. The worker picks
  due deliveries in any order; every consumer takes facts late, twice and
  out of order.
- **A local consumer** is one transaction: lock the aggregate row, decide
  with a pure function, write state, ledger entries and new facts, mark
  the delivery handled, commit.
- **An effect consumer** calls out, in three plain functions: `prepare`
  (one transaction: is a call still wanted; mark the vendor request
  `sent`; commit), the call (no transaction open, through the registry),
  and `complete` (one transaction: apply the result to the state as it is
  now, write facts, end or defer the delivery). The worker holds the
  aggregate's session advisory lock across all three.
- Why three functions and not one: a commit must separate "we are about
  to ask the vendor" from "the vendor answered", or a crash cannot be told
  from a call never made. And a test can stop between any two of them,
  which is exactly a crash (§10).

**After an unknown outcome: the duplicate guard.** A request was sent and
no answer came back. Looking it up at the vendor and sending again if
"not found" is check-then-act across two systems: the first request can
still be on its way when the lookup answers, and nothing we hold locks the
vendor. A lookup can prove a request arrived; it can never prove it did
not. Rule 1 applies to the vendor's side too: the only real guard is a
constraint in the vendor's own system. So each port operation, per
provider, declares which guard it has, as capability data:

| Guard | What the vendor promises | After a `sent` with no result |
|---|---|---|
| `vendor_constraint` | it refuses or replays a second request with our key or our reference, for good | send the same request again with the same key; the vendor's constraint decides. No lookup is needed to be safe |
| `compensable` | nothing, but a duplicate costs nothing and can be undone (a label that is never handed over) | send again; a duplicate shows up as two results for one reference, and the extra one is cancelled |
| `none` | nothing, and a duplicate moves money or cannot be undone | never send again automatically. Lookups only: found means complete it; still not found goes to the exceptions list for a person |

- `none` is the default where a provider promises nothing: a stuck request waits for a person.
- A key the vendor honours only for a window (1 hour at Mollie, 14 days
  at Adyen) counts as `none`, not as `vendor_constraint`: trusting it
  would put a clock comparison back in the guard. The cost is small: it
  only bites when a call timed out after being sent and the lookup keeps
  saying "not found".
- `Unavailable` (the request provably never left, such as a refused
  connection) is always safe to send again, whatever the guard. It says nothing of
  an earlier send that got no answer, which may have done the work: the request goes
  back to what it was before this call, so only one that never left is `not_sent`.
- Money-moving operations may never be classed `compensable`.
- The guard a provider offers for charging, paying out and booking is a
  selection criterion, checked in its current docs before we sign, never
  assumed.
- Lookup keeps one job: learning the result when the vendor refuses a
  duplicate instead of replaying the answer.
- The guard is one value per provider operation in that provider's
  capabilities. Changing it (a vendor adds a key, or we learn an unused
  label is billed after all) is a one-line change with its test.

Why our own locks cannot do this alone: they already do everything that
happens on our side. The advisory lock means only one worker ever talks to
the vendor about a shipment, and the committed `sent` mark means we always
know a call may have been made. What no lock of ours can do is make the
vendor's work and our commit one atomic step, because they are two
systems. So the provider's help is needed in exactly one case: the call
was sent and no answer came back.

**Inbound: one path for every mode.** Event-driven where the vendor
offers it, polling or files where it does not. The
mode (`push`, a thin push, `poll`, `file`) is capability data per provider
and channel, never a branch in feature code. Every mode stores the raw
body in that port's inbox, commits and stops; a consumer decodes it into
the same typed records whatever the mode and applies them under the
aggregate's row lock. The duplicate guard for anything a vendor sends is
the vendor's own id, never a hash of the bytes. Detail:
`design-messaging.md` §7.

## 6. Ports, provider choice and fakes

**Port.** Plain async functions over frozen records. Every result is a
union: ok, a typed refusal, `Unavailable`, or `OutcomeUnknown`. A provider
module never touches our database and never sees a transaction.

**Registry.** One function per port operation, each an exhaustive `match`
on the provider enum that calls the module's function directly:

```python
async def book(account: CarrierAccount, request: BookRequest) -> BookResult:
    match account.provider:
        case CarrierName.FAKE:
            return await carriers.fake.book(account, request)
        case CarrierName.DHL_EXPRESS:
            return await carriers.dhl_express.book(account, request)
```

No protocol class, no injection: jump-to-definition lands on the code that
runs, and pyright checks every module against the port's records and
refuses a missing case. Adding a provider is an enum member, a module and
one `case` per operation. The registry is the only place that matches on
a provider (an ast-grep rule); feature code switches on capability values
the account carries.

**Which account is used** comes from data: account rows per port
(`psp_account`, `carrier_account`, …) and effective-dated routing rows.
For carriers the routing key is lane (origin, destination), service level
and the order's tax paths (`design-logistics.md` §4: a border-paid order may
only use a duty-paid service). The routing version is stored on the quote
and the shipment. Feature code never names a provider.

**Fakes are fake vendors, not stubs.** `mor.dev_vendors` is a small Starlette
app per port that speaks a made-up but realistic vendor API over HTTP:
idempotency keys, signed webhooks, tracking pages, invoice files. The
`fake` client module is an ordinary httpx client pointed at
`account.base_url`, the same shape as a real provider's module. The fake
keeps its own state in its own schema (`fake_vendor`) on its own
connection, as a real third party would.

- In pytest and in the fuzzer the fake is called in-process through
  httpx's ASGI transport: no sockets, offline, fast.
- Outside `prod` the fakes' routes are part of the web app itself, under
  `/_fake/` (so local development stays one web
  server and one worker, with no third process to start). The worker
  reaches them at the dev server's own address, and the fake posts its
  webhooks back to the same server. In `prod` the routes are not in the
  route table.
- Why HTTP and not plain in-process functions:
  1. Web and worker are two processes. A booking the worker makes must
     be visible when the web process shows tracking, so the fake's state
     cannot live in one process's memory.
  2. Push mode needs something that sends us a signed webhook. Writing
     the event straight into our inbox would skip signature checking and
     decoding, the code most likely to break on a real vendor.
  3. Timeouts, 500s and half-finished calls happen on the wire. A
     function call cannot time out after doing the work.
- It is scripted, not timed. Scenarios are chosen by values in the
  request (a ship-to postcode `LOST`, an amount ending in a known digit),
  and events are released by an explicit "next event" call from a dev-only
  page, a CLI or the fuzzer. An auto mode plays a whole script at once for
  a hands-free order.
- It injects faults on request: timeout after doing the work, 500, a
  duplicate webhook, events out of order, an invoice line that differs
  from the quote.
- It counts what it was asked to do per reference. That count is the
  fuzzer's proof that nothing was booked or charged twice.

**Environments.** `ENVIRONMENT` is `dev`, `test` or `prod`.

- Merchants test in a separate sandbox deployment (`ENVIRONMENT=test`,
  its own database), never with test keys on prod.
  Reasons: prod holds only live data, so no record needs a live/test
  flag and no test payment can reach a live report or payout; and the
  fakes never ship to prod. The cost: the sandbox is something merchants
  rely on, so it must stay up, and the long fuzz runs use a database of
  their own. The test setup is `design-test-setup.md`.
- Every account row says whether it is `fake`, `sandbox` (a vendor's own
  test API) or `live`, and the registry refuses an account whose kind the
  environment does not allow: `dev` takes fakes only, `test` fakes and
  vendor sandboxes, `prod` live accounts only. A
  CHECK makes a fake provider's account always `fake`, so the kind check
  alone keeps the fakes out of prod.
- A vendor sandbox account on the test setup is routed only to merchants
  we pick (a routing row per merchant), so a merchant, and we, can run an
  order end to end against the real API without real money or parcels;
  the default routes stay on the fakes. Built with the first real
  provider module of each port.
- The fakes remain what the fuzzer, the soak and `pytest` use: a vendor's
  sandbox has its own limits and outages, and only the fake can be
  scripted into every fault. Contract tests against a vendor's sandbox
  are run by hand with an explicit flag, never by `pytest`.

**Every integration mode has a fake** (the fakes and
the test setup must exercise every way a provider can be wired, not one
happy shape). A mode here is any capability value that changes which code
runs. The fake for each port offers all of them, each as its own account
or service row:

| Port | Modes the fake offers |
|---|---|
| Carrier | tracking by `push` and by `poll`; invoice by `file` and by API page; each duplicate guard; shipping price from our tables and from a live rate call (§8); duty-paid and not |
| PSP | fat and thin webhooks; sale, authorise-then-capture, and buyer action (redirect, QR); synchronous and pending refunds; each duplicate guard; settlement by `file` and by API |
| Duty source | our own tables and a vendor call (§8) |
| Payout rail | instruction file and API with status events |

The fuzzer draws the mode per run (§10), so every one is exercised.

## 7. Logistics: records and tables

```
CarrierAccount   { id, carrier, provider, kind, base_url, credentials_ref,
                   book_guard: vendor_constraint | compensable | none,
                   tracking: push_fat | push_thin | poll, invoice: file | api,
                   billing_currency }
                 # one per carrier; capabilities as data (§5)
CarrierService   { code, carrier, origin, tier, duties_paid,
                   carries_scheme_number }   # market data (design-quote.md §4)
RateCard         effective-dated: zones, weight breaks, fuel, surcharges
                 (the shape docs/markets/ already has, loaded into tables)

Parcel           { weight_g, dims_mm }                 # billed weight is derived
CustomsSnapshot  { lines[{ description, hs_code, origin, quantity, value }],
                   incoterm: ddp, scheme_numbers[], shipper, exporter }
                 # frozen at booking: what we told customs, for good

Shipment         { id, order_id, carrier_account_id, service_code, parcels[],
                   customs: CustomsSnapshot, routing_version, state,
                   tracking_number?, export_declaration_no? }
ShipmentEvent    { shipment_id, carrier_event_id, kind, occurred_at,
                   received_at, raw_ref }              # append-only
ReturnRequest    { id, order_id, number, reason, state }   # its shipment names it
CarrierInvoice   { id, account_id, vendor_invoice_no, invoiced_on, due_on }
CarrierInvoiceLine { id, invoice_id, line_no, tracking_number?, charges[{ group:
                   carriage | duty_paid_fee | border | other, amount: Money }] }
                 # design-carrier-invoices.md §3
```

Tables and the constraint that does each guarding job:

| Table | Unique on | What it prevents |
|---|---|---|
| `shipment` | `(order_id, sequence)` | a second shipment for the same order step |
| `carrier_request` | `(shipment_id, operation, number)`, and the idempotency key | a second booking after a crash |
| `carrier_inbox` | `(account_id, body_sha256)` | the same bytes stored twice (the event's guard is `shipment_event`) |
| `carrier_event_unmatched` | `(account_id, carrier_event_id)` | an event for a label not yet ours kept twice |
| `shipment_event` | `(shipment_id, carrier_event_id)` | an event applied twice |
| `shipment_milestone` | `(shipment_id, milestone, number)` | one delivery's `shipment_delivered` emitted twice |
| `shipment_correction` | `(shipment_id, number)`, the number in the form | a person's correction sent twice |
| `shipment_event_reading` | `(shipment_id, carrier_event_id, correction_number)` | an event read twice by one run of a changed rule |
| `carrier_invoice_inbox` | `(account_id, body_sha256)` | the same file stored twice (the invoice's guard is `carrier_invoice`) |
| `carrier_invoice` | `(account_id, vendor_invoice_no)` | an invoice booked twice |
| `carrier_invoice_line` | `(invoice_id, line_no)` | a bill line booked twice |
| `carrier_invoice_line_match` | `(line_id)` | a bill line matched and booked out of suspense twice |
| `carrier_invoice_line_taken` | `(line_id)` | a line of no shipment taken as ours twice |
| `carrier_invoice_clearing` | `(shipment_id, charge_group)` | what we held for a shipment cleared twice |
| `variance_case` | `(line_id, charge_group)` | one difference opened twice |
| `variance_decision` | `(case_id, number)` | two people deciding one difference |
| `return_request` | `(order_id, number)` | a double return on a double click |

One table per thing, typed columns, enum types for every closed set. The
customs snapshot is real columns plus a `shipment_customs_line` table, not
a serialized blob.

**One shipment per order in v1**. Several boxes on
one waybill can come later; true splits are out: a split needs the boxes
known before payment, can change the tax owed, pays the duty-paid minimum
twice, and needs "partly delivered" rules for status, payout and returns.

**Port operations** (`carriers/port.py`): `book` (label, commercial
invoice, duties billed to us), `find_by_reference`, `cancel`,
`book_pickup`, `book_return`, `quote_rate` (a live price, §8),
`fetch_tracking` (one page), `verify_webhook`, `decode_events` (a webhook
body or a polled page into the same `CarrierEvent` records),
`fetch_invoice_page`, `decode_invoice` (a file or a page into invoice
lines). We always send our shipment id as the carrier's shipper
reference, so `find_by_reference` works wherever the carrier offers a
search by it. A provider that lacks an operation says so in its
capabilities, and routing never picks it for a job that needs it.

## 8. Logistics: pricing at checkout

The quote is one pure function:

```
build_quote(lines, ship_to, country_row, registrations, services,
            shipping_prices, duty_rates, fx_rate, now)
    -> Quote | QuoteRefusal
```

`QuoteRefusal` is a closed set: country closed (with the reason shown),
line restricted for the country, no service for the lane, a required
buyer field missing (KR customs code), parcel over a service's limits.

`build_quote` only ever sees prices and rates as plain inputs. Where each
input comes from is routing data, switchable per lane without a deploy
(shipping price and duty rates are swappable like
any provider).

**Shipping price: a source per service and lane.**

| Source | What it is | When it fits |
|---|---|---|
| `own_table` | our rate tables: zone × billed weight + fuel + listed surcharges, loaded from the carrier's rate card (the shape `docs/markets/` already has) | contract rates that are a published table; nothing to call, nothing to pay per view |
| `carrier_api` | the carrier's own rate call (`quote_rate`) on our account | carriers with no usable table, or prices that move daily |
| later: another vendor | a rate aggregator behind the same result record | if one ever sells VN rates |

All three return the same `ShippingPrice` record (amount, the parts it is
made of, source, version, and a `valid_until` if the vendor gives one).
A live price is fetched by a worker, never by the handler, and stored as
a row the quote points at. What the carrier later bills is compared with
the quoted price at invoice import (§9) whatever the source; a steady
difference shows a wrong table or a wrong source.

**Duty and import tax: stored rates, filled from a source.**

- Rates are stored per (HS code, origin, destination), effective-dated
  and append-only: an update is a new row that supersedes the old one
  from a date, and every row names its source and version. Quotes made
  earlier keep pointing at the row they used.
- A row is filled by the source routing names for that destination:
  `own_table` (a tariff file we load, or a rate a person enters on an
  admin page with its legal reference) or a duty vendor through
  `duties/registry.py`. Changing the source for a country is a routing
  row.
- Three ways a rate gets updated, all producing a new row: loading a new
  file; a scheduled refresh that asks the source again
  (`duty_rate_refresh_due`, per source, at a period set in routing data);
  a person correcting it. A refresh that returns a different rate also
  emits `duty_rate_changed`, so someone sees it.
- A vendor is asked once per new combination, when a product or line is
  first seen (`duty_rate_needed`), not on every quote. Vendors bill per
  call, so this keeps the cost per order near zero.

**Waiting.** When every input is already stored, the handler builds the
quote in its own transaction. When one is missing (a live shipping price,
a duty rate for a new product in a new country), the handler records
`quote_requested`, the workers fetch what is missing, and the buyer's
page refreshes itself until `quote_made` or `quote_refused` exists. So no
handler calls a vendor.

A buyer may wait a little for a fresh landed price.
The same wait happens whenever a stored input can no longer be used: a
rate row was superseded, a live price's `valid_until` passed, or routing
changed the source. Later, popular products can be kept warm in the
background so their buyers rarely wait: the scheduled refresh above, run
per product and destination instead of per source.

**How the buyer's price is built** (the merchant
names the price it wants for the product and receives exactly that; we
add everything else on top, openly):

```
  merchant's price for the goods      → merchant_payable, in full
+ estimated PSP fee                   → psp_fee_collected
+ estimated conversion fee            → fx_fee_collected
+ our margin                          → revenue_mor_margin
+ shipping for this country           → shipping_payable, at the quoted cost
+ tax and duty for this country       → tax_payable / duties_payable
= the one total the buyer pays
```

- The merchant's payout does not depend on our fee or on the destination.
- Our fee is part of what the buyer pays us for the goods, so by default
  it is inside the taxable amount and the customs value. Whether any
  country lets it sit outside is an adviser question, not assumed.
- **The fee is a rule in data** (a percentage at
  the start, with a fixed amount or both possible per merchant without a
  code change):

  ```
  FeeRule { merchant_id?, percent: Fraction, fixed: Money?, effective_from }
  ```

  A row without a merchant is the default; a row with one overrides it
  for that merchant from its date. Rows are append-only and the version
  used is stored on the quote. The percentage is exact (numerator and
  denominator), its rounding mode is named and the remainder booked. A
  fixed amount in another currency than the quote's is converted with
  the quote's stored FX rate. Changing a merchant's fee is one new row,
  entered on an admin page.
- **The fee is several named components, not one "MoR fee"** (costs we pass through are shown as what they are, so the
  merchant can see how a price came to be). A closed set, each with its
  own rule row and its own ledger account:

  ```
  FeeComponent = psp_fee | fx | mor_margin      # more are added as members
  ```

  The merchant's build-up lists each one per country. The buyer still
  sees them inside the item price.
- **A pass-through cost is an estimate at the quote** (on top for the buyer, so the merchant still receives
  exactly its price). The buyer's total is fixed when the quote is made, but
  the PSP's real fee is only known at settlement and depends on the
  payment method, which the buyer picks after the quote. So the quote
  charges an estimated PSP fee from a rule per buyer country and
  currency, and settlement compares it with the real fee: the collected
  amount sits in `psp_fee_collected`, the real fee clears it, and the
  difference is ours, like any cost we could have priced in. Pricing per
  method instead would change the total after the quote, and charging a
  buyer extra for a payment method is restricted in several countries
  (to be checked per country, not assumed).
- **Merchant prices are tax-exclusive in v1** (simplest for the merchant, which names one price and gets it). There is
  no tax-inclusive option.
- **What the buyer sees**: four lines only, items,
  shipping, duties and taxes, and the total, with our fee inside the item
  price. The fee is stored as its own amount on the quote whatever is
  shown, so showing it as a line later is a change to one page. Reasons
  for folding it in: a buyer gains nothing from the split, and in law we
  are the seller, so our margin is part of the goods' price like any
  shop's, not a separate service. A merchant whose own site shows its
  bare price will show a lower figure than our checkout; that is
  accepted, since we aim to be the merchant's main integration and
  payment links show our price from the start. The merchant sees the full
  build-up per country in the dashboard and through the `estimates`
  endpoint, and uses that all-in figure if it wants its own site to match
  checkout.

**Indirect tax we collect ourselves** comes from the jurisdiction module
(`tax/gb.py` and so on), chosen by the tax path rule.

The quote stores every input's source and version: country row,
registrations, routing, shipping price row, duty rate rows, tax rule, FX
rate. It is immutable; a changed address makes a new one.

## 9. Logistics: the shipment, end to end

**Booking** (`design-shipments.md` §6 has the detail). `order_paid` → a
local consumer creates the `shipment` (state `booking`, customs snapshot
frozen, service taken from the quote, `carrier_request #1`) and emits
`shipment_created`. The carrier effect consumer handles that:

- `prepare`: still `booking`? Mark the open request `sent`.
- `call`: `book`. After a recorded send with no result, the account's
  `book_guard` decides (§5): send again, send again and cancel an extra
  label later, or look up only and hand a persistent "not found" to a
  person.
- `complete`: `Booked` → state `labelled`, label and commercial invoice
  stored, tracking number and export declaration number saved,
  `shipment_label_booked` emitted. A typed refusal (address not
  serviceable, customs data rejected) → `label_failed` with the reason,
  which a person books again once fixed (request #2).
  `Unavailable` or `OutcomeUnknown` → the delivery stays unhandled with a
  later `not_before`; state stays `booking`.

**Cancel and refund before pickup** are facts on the same shipment
(`design-refunds.md` §7). `complete` applies the result to the state as it is
then: a label that comes back for an order being cancelled leads straight to
the `cancel` call.
Pickup is its own request and state.

**Tracking.** Shipment status is a pure function of the whole set of
events, not of the order they arrived in:

```
derive_status(events: frozenset[ShipmentEvent]) -> TrackingStatus
```

So duplicates and out-of-order delivery cannot corrupt it, and a webhook
carrier and a polled carrier behave the same. Each time the derived status
enters a milestone (picked up, held at customs, delivered, lost,
returning, returned) or leaves a delivery or a return, a row in `shipment_milestone` is inserted with the
next number and the fact emitted with it, under the shipment lock.
Polling is a scheduled fact per shipment that fetches one page and
schedules the next; it stops at a final status.

A carrier correcting itself (a "delivered" scan withdrawn) is a new event
and a milestone of its own, `delivery_withdrawn`; a parcel delivered again
sends `shipment_delivered` again (`design-shipments.md` §7). A person can put
the events right too: the status is then derived from the events in force
(`shipment_correction`), and the same facts are sent. So can a better rule, run
again over the stored bytes (`mor.shipments.rule_run`). If the
merchant's money was not released yet, it stays held; if it was, the amount becomes a deduction
like any other.

**Carrier invoice** (`design-carrier-invoices.md` has the detail). A file a
person uploads is stored raw and decoded into invoices with their lines. The
whole invoice is booked at once as owed, so a line we cannot explain never hides
a debt. Each line is then matched to a shipment by tracking number under that
shipment's lock, with an entry of its own:

```
at capture (from the quote):
  Dr psp_clearing            gross
  Cr tax_payable:{country}   tax we collected ourselves
  Cr duties_payable:{carrier}    duty + import tax + duty-paid fee, estimated
  Cr shipping_payable:{carrier}  shipping charged
  Cr merchant_payable        the merchant's price for the goods, in full
  Cr psp_fee_collected       estimated PSP fee, charged on top (§8)
  Cr fx_fee_collected        estimated conversion fee, passed on (§8)
  Cr revenue_mor_margin      our margin, charged on top (§8)
at settlement (real PSP fee known):
  Dr psp_fee_collected       the estimate
  Dr/Cr psp_fee_variance     the gap, ours
  Cr psp_clearing            the real fee the PSP kept
per carrier invoice:
  Dr carrier_suspense:{carrier}           what the carrier bills
  Cr carrier_payable:{carrier}
per matched invoice line:
  Dr duties_payable or shipping_payable   what we held for it
  Cr carrier_suspense:{carrier}           what the line bills
  Dr/Cr carrier_variance:{carrier}        any difference, ours until attributed
when a person attributes a difference to the merchant:
  Dr merchant_payable
  Cr carrier_variance:{carrier}
```

The carrier bills in its own currency (DHL VN in VND). What we held is converted
through `fx_position` at the quote's rate, stored as an exact fraction with its
source and a named rounding, so a currency move stays ours and is no part of the
difference. A line that matches no shipment stays in `carrier_suspense` until a
person links it or takes it as ours. A second bill for a shipment already cleared
(carriers re-bill weeks later) clears nothing and is a difference in full.

**Who bears a difference**. The carrier account is
ours, so we always pay the bill. Each difference between quote and bill, per line
and charge group, then opens a `variance_case`:

```
VarianceCase     { id, line_id, group, shipment_id, difference: Money }
VarianceDecision { case_id, number, bearer: ours | merchant, cause }
                 # append-only; the highest number is in force
  cause: merchant_weight | merchant_dimensions | merchant_hs_code
       | merchant_description | merchant_address
       | our_rate_table | our_duty_rate | unlisted_surcharge
       | carrier_error | other
```

- It starts as our cost. We eat what we could have priced in (a wrong
  table, a surcharge we did not list). What comes from the
  merchant's data (wrong weight or box size, a wrong HS code, an address
  the carrier had to correct) falls on the merchant.
- Deciding is manual for now: a person picks the cause on an admin page.
  A merchant cause writes the second entry above, and the merchant's
  statement shows it with the shipment and the invoice line. Rules that
  attribute obvious causes by themselves can come later, per cause.
- A difference in our favour (we collected more than the carrier billed)
  stays in the same account and is reviewed the same way.
- Mistakes are covered per case, by deducting a merchant-caused
  difference from that merchant's balance. No buffer percentage on every
  shipment: it would make careful merchants pay for careless ones, remove
  the reason to enter correct data, and save no work. The rolling reserve
  covers a merchant whose balance cannot absorb a deduction.
- The merchant contract must allow these deductions and say how a
  merchant disputes one: named for counsel, not assumed.

**Returns and refunds** (`design-refunds.md`). A parcel goes back only where the
carrier can and the merchant wants it; otherwise the buyer keeps it. The return
label is a second shipment row through the same consumer and port. The refund is an
aggregate of its own, its amount and who bears it computed from the reason by pure
functions. Disputes are in `design-disputes.md`.

**Payout** (`design-payouts.md`). Nothing is scheduled per order. Once a month a run per
merchant asks, for each order, whether anything can still take its money back: the parcel's
story is over and the return window closed, no return or dispute is open, and the buyer's
money is in our bank. The orders where nothing can are paid together, less a rolling
reserve of 0 to 10% set per merchant and held for 120 days (`merchant-contract.md`). The run
locks the merchant, reads the balance from the ledger, and writes the payout and its entry
in one transaction. A person approves it before anything is sent. Its currency is
bought at the rail where the account lacks it, and what that costs beyond our reference rate
is ours, less the conversion fee buyers paid (`fx_variance`). What does not arrive is the
merchant's balance again. A delivery withdrawn before the run keeps its order held; after
it, what follows is a deduction like any other.

**Only our margin is revenue.** The ledger has no account for gross sales: the
goods' price is owed to the merchant from the capture on. Registration thresholds
and tax returns still count the full sale, taken from the orders and invoices.
We are the seller in law, so an accountant confirms that the statutory accounts may
show the margin alone.

## 10. Testing and fuzzing

Three layers. The first two are Hypothesis tests, so they run in plain
`pytest`, with a small budget in the normal check and a large one in the
soak.

**Layer 1: properties of pure functions** (no database).

- `money`: `allocate` sums to the total; `divide` result plus remainder is
  exact.
- `build_quote`: the total equals the sum of its parts in one currency;
  never a negative line; the merchant's part equals its price exactly; a
  border-paid order never gets a service that is not duty-paid; every
  input yields a `Quote` or a `QuoteRefusal`, never an exception.
- Transition tables: every (state, event) pair has an answer: a new state
  or `Stale`.
- `derive_status`: the same for every order and duplication of the events.
- Decoders: any bytes give a typed record or a typed error. Provider
  amount conversion round-trips or reports `not_representable`.
- Posting builders: every entry balances per currency for any input.

**Layer 2: the flow as state machines** (`tests/flow/`), using
Hypothesis's stateful testing against the real test database and the
in-process fakes. One machine per stage of the flow: probe, quote,
duty lookup, shipping price, payment (up to the capture), order (from
approved payments to the invoice), settlement, shipment and connecting a shop
(what happens while its platform answers is one more drawn action there: the worker
runs, or the shop removes our app). Hypothesis picks the next action from:

- merchant and buyer: create a session, enter an address, pay, cancel,
  double-submit, approve or decline at the PSP;
- fake vendors: release the next event, send it twice, send an older one,
  send everything again, fail the next call, time out after doing the
  work;
- worker: run a due delivery, crash inside a local step, or crash around
  an effect's call (before the request is sent, or after its answer came
  back, as a fault of the test network: `design-messaging.md` §10); meet a
  handled fact again past the inbox, as a broker's redelivery could;
- clock: move `now` forward past a deadline.

A small in-memory model (what should be owed to whom, which state each
aggregate may be in) runs beside it. After every action: no step raised
(a raise is a bug by our own rule); every journal entry balances; every
aggregate is in a state the model allows; no advisory lock is left held.
After draining with faults off: the fake PSP charged each paid order
once, for exactly the quote total; each paid order has one invoice, with
no gap in the numbers; each milestone has one fact; nothing is left
unhandled; clearing accounts are zero where every bill has arrived. The
rules the payment, order and settlement machines share live in
`tests/flow/payment_checks.py`.

What serial orders cover: a step that is one transaction under its
aggregate's lock, reading only what that lock guards, runs the same
concurrently as in some serial order, so the fuzzer explores the orders
and shrinking gives the shortest failing one. They cannot show what
depends on transactions overlapping, and layer 3 is for that:

- a missing lock, or one taken on the wrong row or after the read (the
  `Locked…` types and their ast-grep rule catch most of these statically,
  not all);
- a step that reads rows it does not lock (the decoders, the carrier and
  bank matches, settlement looking up its attempt, the webhook routes):
  what it sees depends on when the others commit (the carrier match's
  third case, `design-shipments.md` §9);
- deadlocks between steps that lock two things (`settle_pending`: the
  attempt, then its lines; the bank match: the account, then payouts; a
  payout's approval: the merchant, then the payout; gathering its money: those
  two, then the rail account);
- web requests (webhooks, a person's Book again, a buyer paying) during
  a worker's step, which the fuzzer runs as one action between steps;
- two statements of one step seeing different commits.

**Reach: deep enough to matter.** A green fuzzer says little about states
its runs never reach, and one random machine for a whole flow rarely
reaches the deep ones. Depth comes from structure, not search:

- Machines split by stage, the later one starting deep: the order machine
  starts from one to three payments the buyer approved, with everything
  after still to run, so its actions are the delivery machinery's own
  faults.
- Actions that do a useful whole: "pay and answer" pays, has the worker
  make the payment, and has the buyer approve, decline, let it expire,
  choose another way or leave.
- Clock jumps past a quote's hold or a session's life wait for a first
  attempt; early, they left nothing payable.
- Faults planned per run at setup (up to two PSP faults for the whole
  run, as FoundationDB's `BUGGIFY` sites are on or off per run), so a
  fault on the one call that matters is common.
- A rule for a short moment (a crash around a capture) has a precondition
  that the moment is now: Hypothesis draws only among rules whose
  preconditions hold.
- Swarm testing stays on (Hypothesis's `FeatureFlags`): runs differ in
  kind, not only in order.

Reach is measured (`tests/flow/reach.py`): a machine lists its milestones
(fact types in the outbox before the final drain, plus what its actions
met) and writes a reach table to `.hypothesis/reach/`, which the soak
appends to its log. Serial machines run in rounds (`fuzz_check.rounds`)
until every milestone was reached 100 times or `most_examples` have run,
and a milestone still short fails the target so a drop in reach alerts
like a bug.

`hypothesis.target()` is not used: one score makes each run climb toward
whatever it finds first and starves the rest, and one label per milestone
does no better. Structure reaches every milestone without it.

**Layer 3: overlapping steps.** Worker tasks and handlers on separate
connections against the same rows. Two parts:

- *Scenarios* (built, `tests/flow/test_concurrent_workers.py`): many
  workers number invoices without a gap, and
  apply a webhook while a capture call is out; two workers
  never hold one aggregate, and a killed connection frees its lock at
  once. Pinned interleavings that matter, held open on a second
  connection, sit beside their flow's tests
  (`tests/shipments/test_carrier_inbox.py`, the match's third case).
- *Concurrent flow runs* (`tests/concurrent/`): one run per flow that
  has a layer 2 machine with money or a vendor in it. Shipments with
  tracking (`test_shipment_runs.py`), settlement with the bank
  (`test_settlement_runs.py`), payment (`test_payment_runs.py`), the order
  with its invoice (`test_order_runs.py`), refunds (`test_refund_runs.py`: two
  people asking units back and trying again at once), returns (`test_return_runs.py`),
  disputes (`test_dispute_runs.py`: staff answering them and deciding who bears them as
  the bank goes on) and payouts (`test_payout_runs.py`: monthly runs, approvals and the
  rail beside refunds, and staff at what the bank shows). A shipment run starts with four
  quoted sessions over two carriers, each account in its own guard and
  tracking mode, some of them paid and waiting for their label to be
  booked. Then up to eight workers, each its own connection running the
  real `drain_once`, and a driver task that does the vendors' and people's
  actions meanwhile: a buyer paying, the PSP releasing, the carrier
  releasing events pushed once, twice or badly signed, redelivery, pages,
  faults, a refused connection, a worker dying at its call (it is
  replaced), a local step crashing before its commit, a handled fact met
  again beside the workers, book again, the clock moving; the settlement
  run starts with two to four payments each paid out on its own, in half the
  runs with every booking and match due at once, and adds cuts, bank days,
  failing reads and a person linking a credit; the payment run starts with two to
  four attempts, each to be made at the PSP, waiting or answered, and adds
  buyers' requests to our pages (two tabs at once among them), an answer at the
  PSP before our books know the payment, another way chosen, and an earlier
  attempt's end met again while a later one is open; the order run starts with
  six to ten payments approved, one step up to the invoice held back for all of
  them, and adds a fact not handled yet met beside the worker that runs it, and
  the order's pages. Pushes reach the app over HTTP, so a
  webhook's transaction overlaps a worker's. A monitor task runs layer 2's
  after-every-action checks (`check_every_moment`, without the advisory
  lock rule, which a worker mid-call breaks) inside one `REPEATABLE READ`
  transaction at a time, so each sees one moment. After the driver stops:
  every buyer pays and every payment is released, drain with faults off,
  then layer 2's drained checks (`payment_checks.py`, the label and
  tracking checks per carrier account, the settlement and bank checks), and
  also no delivery `Failed` (a serialization failure or an unexpected
  unique violation raises, and a raise is a bug), no deadlock, no advisory
  lock held, nothing due left unhandled.

  One statement runs at a time, ours or a fake's, on the shared scheduler,
  in an order drawn from the run's seed: a finding prints its seed and
  replays (`design-replay.md`, Parallel runs, says how a turn is chosen).
  `uv run pytest` and the soak target run it as they do the serial
  fuzzers, and each run records its reach like them (`tests/flow/reach.py`).

  Checked by planting bugs the serial fuzzers miss. For shipments:
  `carrier_event_unmatched` routed to nothing (the serial fuzzer passed
  300 examples with it; the concurrent run finds an event that never
  reaches its kept label, in 3% of its runs), and the
  effect's advisory lock dropped (found in the first run). For settlement: two
  locks taken in the opposite order, which the scheduler reports as a
  deadlock, and the bank account's lock dropped. For payment: the attempt's lock
  dropped, and the session's. For the order: the invoice series' lock dropped,
  and the order's (`design-replay.md`, Checks).

**Running it.**

- `uv run pytest` (the normal check): each property with a small budget on
  a fixed seed (`design-replay.md`), so the same commit draws the same
  examples. Fast and repeatable.
- `HYPOTHESIS_PROFILE=soak uv run pytest`: the same tests with a large
  budget, nightly on the test setup (`design-test-setup.md` §5), each night
  on a seed of its own, or on the laptop on demand
  (`--hypothesis-seed=<seed>` for another than the fixed one). A failure
  prints its blob, which replays it. A found failure is then pinned as an
  `@example` in the test, a concurrent run's seed in `pinned`, and committed.
- Plain Hypothesis (MPL-2.0) is the fuzzer (HypoFuzz allows non-commercial use only, and "any use within a
  commercial organization, including internal tooling or testing" needs a
  paid licence). Hypothesis is random rather than coverage-guided, so it
  finds less per hour; the tests need no change if a coverage-guided
  runner is added later.
- Browser tests: pages are tested at the HTTP edge (request in, page and rows out), and the checkout, the first page with
  a PSP's JavaScript and where a broken browser path loses a payment,
  also in a Playwright smoke suite (`tests_browser/`): its own database,
  server and worker; card fields approved, declined then paid again, 3-D
  Secure, the hosted page without JavaScript, QR, and the staff pages;
  all under the CSP the app sends, failing on any "Refused to" in the
  console or a page error (`design-payments.md` §4, card fields). It runs
  nightly beside the soak, not in every `uv run pytest`. A new page
  elsewhere is still driven once by hand with Playwright before review.

**Modes.** Each layer 2 run first draws its wiring: for every port, which
of the fake's modes this run uses (§6). The invariants are the same for
every wiring, which is the point: the money and the states must not
depend on how a provider happens to deliver. With guard `none`, the
allowed end state also includes "waiting on the exceptions list", and the
invariant becomes: never charged or booked twice, and never silently
stuck.

Notes on the rules:

- Hypothesis's stateful API is a class that inherits from
  `RuleBasedStateMachine`. That breaks "no inheritance", in test code
  only, because the library offers no other form.
- Hypothesis test functions are synchronous. Each test owns one event
  loop and runs our async steps on it.
- A step's outcome depends only on the draws, never on the wall clock:
  Hypothesis replays a prefix of draws and expects
  the same states. The fakes' "timed out after the work" is a `hang` they
  are given (`mor.dev_vendors.hang`): served, a real one-minute sleep; in the
  in-process wiring (`tests/helpers.py` `wire`), a transport timeout at
  once. Vendor accounts there get a 30 s timeout no answer comes near, so
  a stalled event loop cannot turn a slow answer into a timeout.
- Every time a run stores comes from its own clock, which starts in 2043
  (`tests/run_clock.py`): after every action (the concurrent runs: at the
  end) every stored moment, a fact's included, lies between the run's start
  and its clock. The columns are read from the database's catalog; one whose
  moment rightly lies outside (a deadline, a date a market file names) is
  listed there. About 25 ms an example (01-Dec-2026).

## 11. Compliance touchpoints (named, not answered)

- Whose name is shipper, exporter and seller on the waybill, and which
  entity holds the carrier account (`design-logistics.md` §6): the customs
  snapshot has a field for each and assumes no answer.
- Buyer identifiers some countries want on the waybill (KR customs code)
  are personal data under local law: stored on the shipment only, never
  logged, retention to be decided.
- The fakes and every fixture use synthetic people and addresses.

## 12. Rules this design applies

Data-oriented records and plain functions (§2, §6); closed sets matched
exhaustively (§5, §6, §8); errors as values from every port (§6);
explicit over clever: registry by `match`, no injection, no reflection
(§6); transactional outbox, idempotent consumers, facts in the past tense,
facts taken in any order, state machines that commit before the next
message (§5); a table per thing with enum types and unique keys (§7);
money as minor units with currency, exact FX, named rounding, booked
remainders, append-only double-entry ledger (§9); tax rules per
jurisdiction, effective-dated, version stored on the quote (§8); one
module per provider, one place that picks, fake by default (§6); no real
personal data in fixtures (§11); verify on realistic synthetic data (§10).

## 13. To check in current docs when the slice that needs it starts

Never from memory:

- The duplicate guard each real provider offers for booking, charging
  and paying out (§5), when its module is built.
- Whether a carrier's API takes several boxes on one waybill, if a
  merchant needs it (§7).
- Whether charging a buyer extra per payment method is allowed, per
  country, before any per-method pricing (§8).

Names that are placeholders: the package `mor`; the fee percentages and
shipping prices used in examples anywhere.
