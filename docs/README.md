# Where we are, where we are going

The one place for the build's status and what comes next. `design-*.md`
says how something is designed, `plan-*.md` has steps still to do. Both
describe the design as it is now: when something changes, the document it
changes is rewritten and the decisions it overturns are updated, never
amended by a newer page. Git holds the history.

Status as of 28-Dec-2026.

## Built

| Slice | What | Document |
|---|---|---|
| 1 | Skeleton: `money`, `db` and migrations, `ledger` | (no document of its own; `AGENTS.md`, Money and Ledger) |
| 2 | Messaging: outbox, deliveries, the worker, the consumer table, effect consumers, inbound on one path; the probe | `design-messaging.md` |
| 3 | The test setup on the laptop and the nightly soak | `design-test-setup.md` |
| 4 | Market data, the tax path, duty rates and carrier prices from switchable sources, `build_quote`, merchants and the API, the buyer's checkout up to a quote | `design-quote.md`, `design-markets-data.md` |
| 5a–5c-3 | Payments against the fake PSP in every mode, the order, the invoice, settlement with each payout reconciled, the bank: every entry booked, each payout matched to its credit; card fields, the CSP the app sends, the browser smoke suite | `design-payments.md` |
| 6a-1 | What checkout refuses: apparel only, our classification per SKU and its staff page, the merchant's ship-from address | `design-shipments.md` |
| 6a-2 | Booking a paid order's label against the fake carrier under each duplicate guard, quotes from the ship-from's country, the staff shipments page, the label through the orders API | `design-shipments.md` |
| 6b | The fake's tracking, the carrier inbox, each shipment's status from its events, its milestones and return window, polling until it is over or a person takes it, tracking on the order page and in the orders API, the staff page's checks of event dates and of events no shipment has, a person's corrections of a shipment's events, a changed rule run again over them | `design-shipments.md` |
| 7 | Carrier invoices: an uploaded file stored, read and booked as owed, its lines matched to shipments and what we held cleared, a person deciding who bears each difference, what was held and never billed | `design-carrier-invoices.md` |
| 8 | Refunds with their credit notes, an order cancelled before pickup, returns and parcels that never arrive, disputes with our answers and who bears a lost one: each through settlement, the API and the pages | `design-refunds.md`, `design-disputes.md` |
| 9 | Paying merchants against the fake rail: which orders are safe to pay, the monthly run, its approval, the conversions that gather its money, its transfers and what our bank shows of them, what is late or did not arrive, and the balance and payouts in the merchant's API | `design-payouts.md` |
| Layer 3 | Concurrent flow runs: shipments with tracking, carrier invoices with people deciding, settlement with the bank, payment, the order with its invoice, refunds with merchants asking and staff trying again, orders cancelled beside their booking, scan and bill, returns, disputes with staff answering and deciding, payouts with people approving and linking, shops connecting while their products are read, orders that wait for their merchant decided by several at once (up to eight workers, a driver and a monitor on the shared scheduler, so a finding replays) | `design-architecture.md` §10 |
| 6b-1, 6b-2 | The fake carrier's tracking; the carrier inbox: webhooks stored raw, decoded into our event kinds, an event before its label is ours matched once it is; every inbox on one shared shape, and a PSP event naming no payment kept as a row | `design-shipments.md`, `design-messaging.md` §7 |

The checks that run after every change (ruff, pyright strict, vulture,
`npx tsc`, the ast-grep rules, pytest with the fuzzers) are in
`AGENTS.md`, Checks.

## Next, in this order

Slices 5 to 9 are done. The first nightly soak after 28-Dec-2026 still has to be looked
at: it is the first with cancelling, parcels that never arrive, returns, carrier invoice
runs, disputes and payouts, whose budgets are from short runs.

Every race is on the scheduler for parallel runs
(`design-replay.md`) or pinned.

The **concurrent flow runs** (`design-architecture.md` §10, layer 3,
`tests/concurrent/`) are built, each with its soak target. They show what
the serial fuzzers cannot: a missing lock, a step reading rows it does not
lock, a deadlock, a webhook landing inside a worker's step.

Then the slices of the whole flow (`design-architecture.md` §2), each
designed first where it adds tables or message shapes:

10. The first real carrier module, once the quotes decide which
    (`plan-logistics-next.md`).

**Beside these, in a worktree of its own**: the international storefront with
the Shopify and Haravan apps (`design-storefront.md`), being built by
`plan-storefront.md`.

**Also beside these**: less code by sharing what the domains repeat
(`plan-simplify.md`).

Slices of their own, placed when needed:

- **A demo for possible customers**, after 13i of `plan-storefront.md` and before Apple Pay and
  Google Pay (the owner, 30-Dec-2026). Designed first: what it shows, to whom, and where it
  runs.
- **Staff sign-in** (the merchants' sign-in for staff too, the person recorded as
  actor; whether it needs an authenticator app, or staff pages stay off the public
  internet, is decided then: `design-sign-in.md` §6), before the first prod deploy; until then staff pages are mounted outside prod
  only.
- **Notify**: buyer emails and merchant webhooks together, with a fake
  mailbox, the email to a merchant whose shop gives a SKU twice
  (`design-storefront.md` §4), and those to a merchant with an order that waits for it, one
  that is about to time out, and stock to correct in its shop (§7 there): no storefront goes
  live in prod before these (`design-payments.md` §11, `design-psp-integration.md` §6).
- **Deploy**, once a VPS exists (`design-test-setup.md` §6): the deploy
  script (with Pango for WeasyPrint), nginx with TLS and per-IP and
  per-key request limits, the heartbeat, a prod database role
  without `TRUNCATE` on ledger tables, and prod's own `SECRET_KEYS` with a copy apart
  from the backups (`design-test-setup.md` §2). Its `sql_checks` hold the alert for
  payouts that are late or did not arrive: the queries of `late_payouts` and `not_arrived`
  in `mor.payouts.review` (`design-payouts.md` §6).
  Merchants' own addresses (`design-in-shop.md` §3) ask of it: the wildcard
  `*.bordertabby.com` as A and AAAA records, since our look reads where a merchant's
  CNAME ends, and a wildcard that is itself a CNAME ends elsewhere; a certificate for each name that
  `GET /hosts/certificate?domain=` allows, asked for as it appears (a client beside
  nginx, or a server that does it itself), within the authority's limits on failed
  requests; that route closed to the outside; and a default server that refuses names
  nobody asked for, as the app answers those with our own pages.
- **Merchant surfaces**: payment links and products, the rest of the API,
  the dashboard (`design-merchant-surfaces.md`).
- **Market data in the database**, after staff sign-in, designed first: staff
  pages edit what we decide or what changes often (fees, return windows, fuel
  surcharges, exchange rates), instead of the CSVs in `docs/markets/`. It needs
  what git and the loader give today: who changed what and why, the whole set
  checked before it takes effect, and seed data for dev and tests. The research
  files (`facts.csv`, `questions.csv`) may stay in git.

## Waiting until needed

- The bank (`design-payments.md` §7, the bank statement): a real bank
  module once the bank is chosen; a camt.053 or MT940 file upload as a
  second statement mode if that bank needs it; matching a credit that
  carries no reference (Stripe's descriptor "STRIPE", its trace id) with
  the first PSP that needs it, never by amount alone.

- Whether a merchant can get a label in Shopify's mobile app (`design-storefront.md` §7):
  we may need to check it on a phone, before the app is listed at the latest, with a
  tunnel (`design-test-setup.md` §2). If nothing downloads there, the label needs a link
  of its own that works without our script, designed first, as the label is only given to
  a signed-in merchant.
- Whether a lost dispute lowers the tax we owe (`design-disputes.md` §6): with the
  first tax filing and a tax adviser. Until then we go on owing it.
- Messaging: the message's own uuid, version draining, replay
  (`design-messaging.md` §12).
- `src/mor/markets/source.py` decoded with msgspec structs instead of
  hand-parsed files with `isinstance` checks.

## Decisions waiting on people

- The legal entity, SG or Dutch BV: it blocks PSP contracts, carrier
  accounts, registrations and licensing (`design-psp-integration.md` §10).
- The bank: Airwallex is the planned payout provider
  (`design-psp-integration.md` §7), and used for as much else as it can do. Where
  the PSPs pay out to still follows the entity, and must hold the SEA currencies we
  settle in: a multi-currency account (Wise, Airwallex), local accounts,
  or both beside a Dutch one such as ABN AMRO (`design-payments.md` §7,
  the bank statement).
- Carrier quotes and accounts (`plan-logistics-next.md`), the v1 country
  list and the returns floor (`design-logistics.md` §11).
- Who bears the few cents of conversion fee that a refund after a partly lost dispute
  gives back beyond what was collected (`design-disputes.md` §5, Open).
- Advisers: customs, tax, VN export, payment licences, consumer law
  (the compliance sections of each document).

## The documents

**The design, current**:

- `design-architecture.md`: the whole flow, locks, messaging in short,
  ports and fakes, logistics in detail, testing and fuzzing.
- `design-messaging.md`: facts, deliveries, the worker, the consumer
  table, effect consumers, inbound.
- `design-replay.md`: fuzzing runs that replay, serial and parallel.

**Built slices**, each describing what exists:

- `design-test-setup.md`, `design-quote.md`, `design-markets-data.md`,
  `design-payments.md`, `design-shipments.md`, `design-carrier-invoices.md`,
  `design-refunds.md`, `design-disputes.md`, `design-payouts.md`.

**Input for slices not built yet**:

- `design-psp-integration.md`: choosing PSPs, stored cards, refunds and
  disputes, merchant webhooks, payouts, Shopify.
- `design-merchant-surfaces.md`: payment links, the rest of the API, buyer
  pages, the dashboard.
- `design-in-shop.md` (being built, 13a to 13i of the plan): selling inside the merchant's own shop, at its own
  address, with orders copied back.
- `design-wallets.md` (proposed, 13j of the plan): Apple Pay and Google Pay.
- `design-sign-in.md` (built, but for staff): how a merchant signs in to us, and its pages
  there.
- `design-storefront.md` (being built): the storefront we host for merchants on
  Shopify, Haravan and others, and the apps that feed it.
- `shopify-listing.md` (a draft, put off until we publish): the app's listing at Shopify, the notes for its
  review, and what stands in the way.
- `design-logistics.md`: countries, the tax path rule, carriers, returns,
  registrations, launch.
- `plan-logistics-next.md`: the carrier-sourcing worklist.

**For the contracts**: `merchant-contract.md`, every decision a merchant's contract
has to allow, and what is open.

**Research** (dated desk research, not decisions):
`research-logistics.md` and `research-product-compliance.md` with their
sources in `research/`, and their summaries `logistics.html` and
`product-compliance.html`. `markets/` holds the market and carrier data
(`design-markets-data.md`); `markets.html` is generated from it. `vendors/`
holds vendor API specs, contracts, and integration/contract question
trackers.

An explainer page with worked examples of the design was published as a
private artifact, "MoR Flow Architecture": a reading aid, possibly
behind the design; the documents are the source.
