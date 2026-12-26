# Plan: the international storefront and the shop apps

What is left to build of `design-storefront.md` (S below), in order. One step per
session.

## Where this stands

Steps 1, 2, 3a and 3b are built and not deployed: `mor.catalog` and `/staff/products`;
`mor.shops` (port, registry, apps, store, inbound, renewing), `mor.web.shops` (opening our
app), `mor.sealed`, the fake platform `mor.dev_vendors.shop`, and migrations `0058`,
`0061`, `0062`, `0065` and the fakes' `0021`. Products and boxes come from the seed and
tests only, and nothing reads a shop's products yet. Connecting is fuzzed
(`tests/flow/test_connecting_flow_fuzz.py`), serially: its concurrent run comes with
step 4. **Next: step 4**, which waits on nothing.

Trying it in the sandbox needs `SECRET_KEYS` from `.env.sandbox`, a file the owner makes
once (`design-test-setup.md` §2; the hooks refuse an agent's write to it), and then the
seed, which installs our app in a fake shop per flavour. Step 4 needs neither: tests
have a key of their own (`tests.helpers.KEYS`). Opening the app at the fake is by hand (`POST S/open` at the fake, then `POST /shops/{app_id}/open`
with the session as bearer), as no page does it before step 5.

Before trying step 1 or 2 by hand: a database whose market data was loaded before
migration `0061` knows no HS prefixes, so no product gets a category from its code. Load
it again (`mor.markets.load --write`), then seed.

**It runs beside `plan-refunds-disputes.md`**, each in its own worktree. What they share:

- Step 8 here builds on cancelling before pickup (`design-refunds.md` §7), which is built.
- Both add migrations. Take the next free number after a rebase on `origin/main`, just
  before the commit, and look again if the push has to rebase: two files with one
  number do not conflict in git.
- Both add to `mor.db.enums`, `mor.ids`, `mor.messaging.facts` and `routing`, the coverage
  ledger and `deploy/soak.toml`. Those merge line by line; run the full checks after a
  rebase.
- Step 8 here adds to the refund reasons and who bears them, which returns (step 8a
  there) also changed: build on `main` as it is then.

**Before the app can be listed** (after step 5): a public server (Deploy) and staff
sign-in, slices of their own in `README.md`. They can be built beside this plan too.

## How a step is done

As in `plan-refunds-disputes.md`, the same section. To follow: `mor.carriers` (port,
registry, capabilities), `mor.vendor_inbox` (inbox), `mor.shipments.flow` (an effect with
a guard), `mor.dev_vendors` (a fake), `mor.merchants.classifications`.

## Steps

### 1. Products, what is sellable, and classifying them

Tier: heavy — the plan's first step, with the records all others use.

S §3 and §4 without the platform: `product`, `product_text`, `variant`, the shop-wide
defaults, the maker, the pure function that says what a variant still needs, a code per
product applied to its SKUs, what a decision was made from, the suggestion rows with the
merchant's own code as first source, and the staff page showing them. Products come from
tests and the seed.

Done.

### 2. Boxes, and a price for a cart

Tier: standard — the design gives the rule, and the quote exists.

S §4 (the parcel) and §6 (what a price shows): the merchant's boxes, the pure choice of
one, the price of a product and of a cart per country through the quote's functions, with
the daily limit on paid asks. A variant's weight and origin come from
`mor.catalog.needs.customs_facts`, never from its own columns alone; a made-up product
for tests is in `tests/catalog/support.py`. Its category for the country rules is
`mor.catalog.needs.category_of`.

Done.

### 3a. The fake shop, the port and connecting

Tier: heavy — a new port, tokens and their refresh under a lock.

S §2, §9 (tokens, uninstalled) and §10: the fake with OAuth, products, stock and signed
webhooks in every mode; the registry; `shop_connection` and its states; credentials
encrypted; the refresh under the connection's lock. `product` and `variant` get the
platform's columns here (S §3), with their unique ids per connection.

Done.

### 3b. The state machine over connecting

Tier: heavy — a fuzzer over concurrency and lost answers.

A state machine over installing, opening, uninstalling, webhooks, renewing, faults and
crashes, holding S §10's invariant on connections, with its coverage ledger entries and
its soak and replay targets (`deploy/soak.toml`). The concurrent run comes with step
4's.

Done.

### 4. Sync and its fuzzers

Tier: heavy — concurrency between webhooks, reads and the full comparison.

S §5, and the first and last invariants of S §10 that concern the catalog. Each check
seen to fail on a planted bug.

The concurrent run covers connecting too. To build on: `tests/flow/connecting_checks.py`
(what holds after every action; `check_connections` ends in the advisory lock rule,
which a worker mid-call breaks), the model in `test_connecting_flow_fuzz.py`,
`tests/shops/support.py` (the merchant's and the platform's actions, for any shop) and
the three pinned races in `tests/shops/test_connecting.py`. Traps:

- Only `strict` shows an older token stored over a newer one: in `rotating` the tokens
  of a session and of a refresh live side by side.
- What happens while a call waits is where the bugs are. The serial machine has it by
  `wire`'s `answered`, and draws which call: a first opening makes two (a token, then
  the shop's name), and `shop_connected` without its consumer showed only when the shop
  removed our app during the last one.
- `drain` of the payments' tests never reaches a renewal, 50 minutes ahead: move the
  clock.
- The serial machine runs in rounds (`fuzz_check.rounds`). Its rarest milestone, a late
  notice at a connected shop, came in 2% of 450 runs: a new rule can thin it out, so time
  it again and set `most_examples` in `deploy/soak.toml`.

A read takes its token from `lock_connection`, and a shop's refusal of it appends
`shop_access_doubted`. `decode_inbox` (`mor.shops.inbound`) drops every topic but
`app/uninstalled`; the fake sends `products/create`, `products/update` and
`inventory/update`, and its products can still get fields. `shop_connected` also comes
when a shop connects again, so it can start the full comparison.

There is no update of a product yet, only `create_product`. What a sync writes takes
`lock_product`, then calls `suggest_merchant_code`, which adds a row only when the code
says something else. A SKU that joins a product we classified has to get the product's
code (`product_codes_in_force`): that takes the merchant's lock before the product's.
The staff pages read a merchant's whole catalog at once: time them on a large shop.

SKUs given twice (S §4): the staff Products page lists each with the products and
variants that carry it, from one function that step 5 uses too (`shared_skus` gives only
the SKUs today). When a sync ends the clash, the SKU gets the code of the product that
kept it, by the same rule as a SKU that joins one.

A synced product needs no category: it follows from our HS code, or from the staff's
choice (`category_of`, S §4).

### 5. Shopify, and the app's first pages

Tier: heavy — the first real platform, the first merchant pages and their sign-in.

S §9: the Shopify module, read against its docs that day (the `shopify-dev` MCP server
searches them, gives the schemas and validates GraphQL), tried on a development store;
its privacy webhooks; pages for what each product needs, prices per country and the
defaults. The defaults have their functions (`mor.catalog.defaults`); a product's own
origin, weight and maker have columns and no function that changes them. The merchant
enters its boxes here (`mor.catalog.boxes.set_boxes`), as no platform gives them (S §4);
the form says that the size is the outside, packed. `mor.web.staff_prices.abroad` prices
only the first variant that can be. The merchant
sees its SKUs given twice at the top, each with its products and a link to them in its
shop (S §4). Ends with the
listing's text and review notes. The user makes the Partner
account and the development store before this step.

### 6. The storefront

Tier: heavy — public pages, the first buyer cookie and a host per merchant.

S §6: the template with the merchant's look, cart, checkout, preview, `noindex`, paths by
language, the cookie, and the browser smoke suite over it. A cart is priced by
`mor.catalog.prices.cart_request` and `mor.quote.estimates` (`estimate` reads,
`ask_within_limit` asks); the page checks `needs_of` itself, as what may not be sold yet
is priced too. In prod a storefront stays in
`preview` until step 8: before that an order would not take the shop's stock.

### 7. The banner

Tier: standard — the design names its behaviour and settings.

S §8: the country endpoint, the shared script, the Shopify theme app extension (its
Liquid checked by `shopify-dev`'s `validate_theme`). The
country database is chosen first, with its licence.

### 8. The order's way back, and oversales

Tier: heavy — money, stock and concurrency with cancelling.

S §7: `channel_order`, its guard, the label waiting for it, `out_of_stock` with its
entries and credit note, `on_oversale` with the merchant's answer and the 2 days,
cancelling in both directions, tracking written back.

Settle first: a cancellation is one per shipment (`shipment_cancellation`), and an order
still waiting for the shop's answer, or for the merchant's after an oversale, has no
shipment. A buyer who cancels then needs a way that does not go through one.

### 9. The storefront's fuzzers

Tier: heavy — a flow machine and a concurrent run.

The rest of S §10. After step 8. Each check seen to fail on a planted bug.

### 10. Haravan

Tier: heavy — its docs left open how an app is installed, adds a script and refuses an
order without stock.

S §2: read its docs first and update S §12, then the module and the wrapper. Whatever it
cannot do becomes a capability value the fake offers too. Then the design describes what
exists, `README.md` moves the slice to Built, and this plan goes.
