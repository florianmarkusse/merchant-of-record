# Where we are, where we are going

The one place for the build's status and what comes next. `design-*.md`
says how something is designed, `plan-*.md` has steps still to do. Both
describe the design as it is now: when something changes, the document it
changes is rewritten and the decisions it overturns are updated, never
amended by a newer page. Git holds the history.

Status as of 24-Dec-2026.

## Built

| Slice | What | Document |
|---|---|---|
| 1 | Skeleton: `money`, `db` and migrations, `ledger` | (no document of its own; `AGENTS.md`, Money and Ledger) |
| 2 | Messaging: outbox, deliveries, the worker, the consumer table, effect consumers, inbound on one path; the probe and the echo flow | `design-messaging.md` |
| 3 | The test setup on the laptop and the nightly soak | `design-test-setup.md` |
| 4 | Market data, the tax path, duty rates and carrier prices from switchable sources, `build_quote`, merchants and the API, the buyer's checkout up to a quote | `design-quote.md`, `design-markets-data.md` |
| 5a–5c-3 | Payments against the fake PSP in every mode, the order, the invoice, settlement with each payout reconciled, the bank: every entry booked, each payout matched to its credit; card fields, the CSP the app sends, the browser smoke suite | `design-payments.md` |
| 6a-1 | What checkout refuses: apparel only, our classification per SKU and its staff page, the merchant's ship-from address | `plan-shipments.md` |
| 6a-2 | Booking a paid order's label against the fake carrier under each duplicate guard, quotes from the ship-from's country, the staff shipments page, the label through the orders API | `plan-shipments.md` |
| 6b, steps 1–9a | The fake's tracking, the carrier inbox, each shipment's status from its events, its milestones and return window, polling until it is over or a person takes it, tracking on the order page and in the orders API, the staff page's checks of event dates and of events no shipment has, a person's corrections of a shipment's events | `plan-shipments.md` |
| Layer 3 | Concurrent flow runs: shipments with tracking, settlement with the bank, payment, the order with its invoice (up to eight workers, a driver and a monitor on the shared scheduler, so a finding replays) | `design-architecture.md` §10 |
| 6b-1, 6b-2 | The fake carrier's tracking; the carrier inbox: webhooks stored raw, decoded into our event kinds, an event before its label is ours matched once it is; every inbox on one shared shape, and a PSP event naming no payment kept as a row | `plan-shipments.md`, `design-messaging.md` §7 |

The checks that run after every change (ruff, pyright strict, vulture,
`npx tsc`, the ast-grep rules, pytest with the fuzzers) are in
`AGENTS.md`, Checks.

## Next, in this order

Slice 5 is done, 6a is built and 6b is being built.

Beside the slices: **the shared conventions** (`plan-conventions.md`), of
which only the close-out is left, after 6c and `plan-row-order-complete.md`.
Every race but echo's is on the scheduler for parallel runs
(`design-replay.md`) or pinned.

The **concurrent flow runs** (`design-architecture.md` §10, layer 3,
`tests/concurrent/`) are built, each with its soak target. They show what
the serial fuzzers cannot: a missing lock, a step reading rows it does not
lock, a deadlock, a webhook landing inside a worker's step. So the next step is
6b step 9b (`plan-shipments.md`), its design confirmed.

Then the slices of the whole flow (`design-architecture.md` §2), each
designed first where it adds tables or message shapes:

6. Shipments against the fake carrier in every mode
   (`plan-shipments.md`, Steps): 6a, what checkout refuses and booking a
   label on `order_paid`, is built; 6b, tracking and milestones, is
   being built (its steps are in `plan-shipments.md`; steps 1 to 9a,
   the fake's tracking, the carrier inbox, the status from its events, its
   milestones, polling, the return window, tracking on the pages and in the API,
   the fuzzers' checks, and looking into a status and correcting it, are
   done; step 9b, a changed rule run again, is next);
   then 6c, the echo flow
   retired, and with it the echo ignores of the `typed-ids` ast-grep
   rule.
7. Carrier invoice import and its ledger entries.
8. Returns and refunds, chargebacks (`design-psp-integration.md` §5).
9. Payout release and payout runs against the fake rail
   (`design-psp-integration.md` §7).
10. The first real carrier module, once the quotes decide which
    (`plan-logistics-next.md`).

Slices of their own, placed when needed:

- **Staff sign-in** (staff accounts, password plus a second factor,
  sessions with a SameSite cookie, the person recorded as actor), before
  the first prod deploy; until then staff pages are mounted outside prod
  only.
- **Notify**: buyer emails and merchant webhooks together, with a fake
  mailbox (`design-payments.md` §11, `design-psp-integration.md` §6).
- **Deploy**, once a VPS exists (`design-test-setup.md` §6): the deploy
  script (with Pango for WeasyPrint), nginx with TLS and per-IP and
  per-key request limits, the heartbeat, and a prod database role
  without `TRUNCATE` on ledger tables.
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

- Messaging: the message's own uuid, version draining, replay
  (`design-messaging.md` §12).
- `src/mor/markets/source.py` decoded with msgspec structs instead of
  hand-parsed files with `isinstance` checks.

## Decisions waiting on people

- The legal entity, SG or Dutch BV: it blocks PSP contracts, carrier
  accounts, registrations and licensing (`design-psp-integration.md` §10).
- The bank: it follows the entity and must hold the SEA currencies we
  settle in: a multi-currency account (Wise, Airwallex), local accounts,
  or both beside a Dutch one such as ABN AMRO (`design-payments.md` §7,
  the bank statement).
- Carrier quotes and accounts (`plan-logistics-next.md`), the v1 country
  list and the returns floor (`design-logistics.md` §11).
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
  `design-payments.md`.

**Designed, being built**:

- `plan-shipments.md`: slice 6, what checkout refuses, booking,
  tracking and milestones.
- `plan-conventions.md`: what still differs from the shared conventions,
  and the order it is changed in.
- `plan-row-order-complete.md`: eliminating all `UNREADABLE` SQL exemptions
  by extending `row_order` (PostgreSQL migrations, safe `EXECUTE` DDL, and
  view verification).

**Input for slices not built yet**:

- `design-psp-integration.md`: choosing PSPs, stored cards, refunds and
  disputes, merchant webhooks, payouts, Shopify.
- `design-merchant-surfaces.md`: payment links, the rest of the API, buyer
  pages, the dashboard, other channels.
- `design-logistics.md`: countries, the tax path rule, carriers, returns,
  registrations, launch.
- `plan-logistics-next.md`: the carrier-sourcing worklist.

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
