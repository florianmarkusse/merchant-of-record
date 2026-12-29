# Plan: the international storefront and the shop apps

What is left to build of `design-storefront.md` (S below), in order. One step per
session.

## Where this stands

Steps 1 to 11 are built and not deployed: `mor.catalog` and
`/staff/products`; `mor.shops` (port, registry, apps, store, inbound, renewing, syncing,
comparing, branding, redactions, forgetting),
`mor.shops.shopify` (both `signed_key` and `refresh_token` via token exchange with
expiring offline tokens), `mor.shops.magento` (read-only REST V1 over OAuth 1.0a
`HMAC-SHA256`, `static_credential` non-expiring per-shop credentials, `polling` hourly
comparison, MSI stock with legacy fallback, and `media_origin` per-storefront `img-src`
CSP; registered via `python -m mor.shops add-magento` and `connect-magento`),
`mor.shops.bigcommerce` (read-only, a store-level API token per shop on the same
`static_credential` and `polling`; registered via `add-bigcommerce` and
`connect-bigcommerce`; tried on no real store yet), `mor.web.shops` (the shell, and opening our app), `mor.web.shop_pages`
(the merchant's pages) with `mor.web.shop_storefront` (its storefront, and sharing it) and
`mor.web.shop_quantities` (how many it sells) and `mor.web.shop_orders` (its orders),
`mor.web.staff_merchants` (`/staff/merchants`), `mor.sealed`, the fake platform
`mor.dev_vendors.shop` (including the `static` polling-only flavour), `mor.storefront` (addresses, slugs, store, settings, approving,
carts, selling, showing, brands), how many it sells (`mor.catalog.quantities`, with one count shared by a product's
variants where its shop counts so),
orders that wait for their merchant (`mor.orders.confirmations`, `confirming`, `review`), its pages `mor.web.storefront` at hosts of their own (`mor.web.hosts`),
and migrations `0058`, `0061`, `0062`, `0065`, `0066`, `0070`, `0071`,
`0072`, `0078`, `0079`, `0084`, `0085`, `0086`, `0088`, `0089`, `0090` and the fakes' `0021`, `0022`, `0024`, `0025`, `0026`,
`0030`, `0031`, `0032`. Shopify's module was tried on
a development store on 27-Dec-2026, and its logo and color on 28-Dec-2026. A shop's products are read after its webhooks and compared every
night (or hourly for polling-only platforms). Connecting and the sync are fuzzed serially
(`tests/flow/test_connecting_flow_fuzz.py`, `test_catalog_flow_fuzz.py`) and together in
the concurrent run (`tests/concurrent/test_shop_runs.py`, covering the `static` flavour
too). Orders that wait for their
merchant are fuzzed in the catalog machine and in a concurrent run of their own
(`tests/concurrent/test_confirming_runs.py`). The seed puts no products in
the fake shops: `POST S/products` there does, and `POST S/taxes` says whether a shop's
prices include tax, and `POST S/brand` its logo and color.

**Next: step 12a**, stock pools. It depends on nothing and its design is agreed. Then WooCommerce
(12b), whose docs are read and which needs 12a, and Haravan (13), whose docs are still to be read,
also for whether trying it needs a test store the owner sets up. `static_credential`, `polling` and per-storefront `media_origin` CSP are already
built for self-hosted platforms, with registering, connecting and rotating a shop's token
(`add_static_app`, `connect_static_shop`).

Waiting on the owner, blocking no step: a BigCommerce test store to try step 11 on (its
docs do not list what `weight_units` may say, so look at that first); sending Shopify the questions in
`research/shopify-merchant-of-record.md` §4 and §8, and trying step 9's `refresh_token` mode
against a real custom-distribution app in a store outside the Partner organization
BorderTabby (the owner makes both, as an app's distribution cannot be changed later;
`bordertabby-dev` keeps `signed_key`).

Our example storefront is at `http://example.localhost:8741` once seeded. The Sandbox
Shop's goes live from our app in its fake shop's admin (Storefront, Go live), as
`tests_browser/test_storefront_smoke.py` does. In prod `live_blocker`
(`mor.storefront.settings`) answers `no_emails` until the notify slice of `README.md`
tells a merchant that an order waits for it: the owner's decision of 28-Dec-2026.
A label from the fake carrier was downloaded from our app in Shopify's admin, with Chrome on
a computer, on 28-Dec-2026. Not tried: Shopify's mobile app, where such downloads are
reported to do nothing (`design-storefront.md` §7), and other browsers.

**At Shopify** the Partner organization BorderTabby has the app BorderTabby and the
development store `bordertabby-dev.myshopify.com` (demo products, prices with tax, a
made-up logo and the color `#1d5fd1`), which has the app installed with all four
permissions. `mor_sandbox` holds the app as `bordertabby-dev`; its merchant is approved
there, its storefront live, and `sku-hosted-1` can be sold into Singapore (made-up maker,
weight and address, and a dress's HS code). The addresses
last deployed are of a closed tunnel, so opening the app in the store fails until one is
opened again and deployed (`design-test-setup.md` §2; ask the owner first). The Shopify
CLI is logged in with a passkey. Not tried there: a price abroad, a product with more than
25 variants, and Shopify's own `shop/redact`, which comes 48 hours after an uninstall.
The app is not published for now (S §12): the first merchants each get a custom app, after
step 9. The listing's draft is `shopify-listing.md`; submitting it and choosing an app's
distribution, which cannot be changed later, are the owner's.

Trying it in the sandbox needs `SECRET_KEYS` from `.env.sandbox`, a file the owner makes
once (`design-test-setup.md` §2; the hooks refuse an agent's write to it), and then the
seed, which installs our app in a fake shop per flavour. Tests have a key of their own
(`tests.helpers.KEYS`). Our app opens in the fake shop's admin, `GET S/admin` at the fake
(`design-test-setup.md` §3). A fake shop made before the fakes' migration `0026` knows no
address of our app until the seed runs again.

Before trying step 1 or 2 by hand: a database whose market data was loaded before
migration `0061` knows no HS prefixes, so no product gets a category from its code. Load
it again (`mor.markets.load --write`), then seed.

**Refunds, returns and disputes are built** (`design-refunds.md`, `design-disputes.md`).
An order that waits for its merchant is cancelled without a shipment
(`mor.orders.confirming.cancel_order`).

**Before a merchant can use the app**, published or not: a public server (Deploy) and staff
sign-in, slices of their own in `README.md`. They can be built beside this plan too. And
maybe a check of the label in Shopify's mobile app (`README.md`, Waiting until needed).

## How a step is done

- Read first: the design, `.ai/rules/commands-and-tests.md`, and the conventions'
  `testing.md`, `storage.md`, `postgresql.md` and `messaging.md`; with a fuzzer
  `fuzzing.md`, with pages `web.md`, for the port and fakes `vendors.md`.
- What a new thing has to join: a database enum `mor.db.enums`; an id `mor.ids`; a
  string code `ast-grep/rules/typed-domain-codes.yml`; a function that sends facts
  `tests/test_coverage_ledger.py`; a fact version its recorded schema; a page
  `tests/web/page_states.py`; a fuzzer `deploy/soak.toml`.
- A bug that the fuzzers miss when planted gets a pinned test: a late answer to a shop
  deleted meanwhile is `tests/storefront/test_brands.py`, on the effect's own steps.
- A migration takes the next free number after a rebase on `origin/main`, just before
  the commit; look again if the push has to rebase, as two files with one number do not
  conflict in git. It is applied to `mor_dev` and `mor_sandbox` once it is pushed.

To follow: `mor.carriers` (port,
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
seen to fail on a planted bug. The concurrent run covers connecting too.

Done.

### 5a. The Shopify module, and stock by item

Tier: heavy — the first real platform, and a change to how stock is matched.

S §4 (stock not counted) and §5 (stock by inventory item), against the fake: the module
`mor.shops.shopify`, a variant's item id, stock that a shop does not count, and the fake
with both.

Done.

### 5b. Deleting a shop's data

Tier: heavy — deleting from append-only tables, against opening, reading and renewing.

S §9 (what we delete, how, and the webhooks about customers), against the fake, which
learned the three privacy webhooks (`POST S/redact`, `POST S/customers`).
`checkout_session_line` has its `maker_id`, which step 6a fills.

Done.

### 5c. What the merchant answers and enters

Tier: heavy — how a price is read, and writes against a shop's deletion.

Everything the pages need below them, with no page yet:

- S §4 (a shop whose prices include tax): the setting read by both platform modules
  (`shop { taxesIncluded }`, checked against the 2026-10 schema) and offered by the fake,
  the answer per connection, the need it adds, and the merchant's price from it in
  `mor.catalog.prices`, with what else reads a variant's price for a buyer.
- S §9 (what the merchant enters): functions for a product's own origin, weight and maker,
  removing a type's weight, and the locks for these, the defaults (`mor.catalog.defaults`)
  and the boxes (`mor.catalog.boxes.set_boxes`), which take only the merchant's or none
  today. `mor.catalog.forgetting` deletes the answer with the shop.
- S §6: the limit of 100 paid asks a day before KYB is approved.
- What `mor.web.staff_products` reads of a merchant (`SellerCatalog`) and
  `mor.web.staff_prices.abroad` move to where the merchant's pages can use them too. The
  staff page shows the answer.

The new writes join `tests/flow/test_catalog_flow_fuzz.py` and
`tests/concurrent/test_shop_runs.py`, against deletion; each check seen to fail on a
planted bug.

Done.

### 5d. The app's first pages

Tier: heavy — the first merchant pages and their sign-in.

S §9 (sign-in, policy, the shell, the pages), tried against the fake shop, which has to
stand for the admin: a page that frames our app and gives its script tokens, for the
browser suite too. The boxes are entered here, as no platform gives them (S §4); the form
says that the size is the outside, packed. `abroad` prices only the first variant that
can be. The SKUs given twice come from `mor.catalog.needs.skus_given_twice`.

Done.

### 5e. On a development store, and the listing

Tier: standard — trying what 5a to 5d built, and writing the listing.

The app and a development store, our app registered with a key of its own
(`python -m mor.shops`), and connecting, sync, stock, uninstalling and the pages tried
there. What it showed is in S §5 and §9 and beside the code. The listing's text and review
notes: `shopify-listing.md`.

Done.

### 6a. The storefront and the cart, without pages

Tier: heavy — sessions made against a shop's changes, and paying against its uninstall.

S §3 and §6: `storefront` with its states, slug and `marketplace_listed`, `cart`, a session
made from a cart through `create_session` (its lines name each product's `maker_id`, S §9,
its own or the default), and paying refused once closed. The session checks `needs_of`
itself, as what may not be sold yet is priced too, and `needs_of` learns that a product's
shop is uninstalled. The new writes join the shop and catalog fuzzers, each check seen to
fail on a planted bug.

Done.

### 6b. The storefront's public pages

Tier: heavy — public pages, the first buyer cookie and a host per merchant.

S §6: a host per merchant, the template, paths by language and country, the cart and its
cookie, checkout, preview, `noindex`, every slug that was live kept, our example
storefront, and the browser smoke suite over it.

Done.

### 6c. The merchant's storefront page, its approval and the share guide

Tier: heavy — who may change a name or an address, and when, under the merchant's lock.

S §6 and §8: the merchant's page in our app (name until it is approved, support email,
going live and pausing, `marketplace_listed`), and the "Share your international store"
page (addresses, text to copy, guides for Shopify's announcement bar and menus and for
social bios). A staff form sets the slug and approves the merchant's KYB in one step. It
is the main way; `python -m mor.merchants kyb` calls the same function, to automate it
later. In prod a storefront stays in `preview` until step 7c: before that an order would
not wait for merchant confirmation.

Done.

### 6d. The shop's logo and colours

Tier: standard — one more read from the shop, with a fallback that exists.

S §6 (logo and color): `mor.shops.branding`, `mor.storefront.brands`,
`mor.web.brand_css`, with the fourth permission in `extensions/shopify/shopify.app.toml`.
On the development store the shop's Admin token opened the Storefront API once the
permission was approved, and the logo came from `shopify.IMAGE_ORIGIN`. How that API
refuses a token is beside `shopify.read_brand`.

Done.

### 7a. How many the storefront sells

Done.

S §7: what a payment takes under the variants' locks, the numbers a merchant sets
(without their page, step 7b), and the 30 minutes a buyer has to pay on any checkout of
ours (`design-payments.md` §4). Fuzzed in `test_catalog_flow_fuzz.py` and
`test_shop_runs.py`, with their checks in `tests/flow/taking_checks.py`.

### 7b. The merchant's page for how many it sells

Tier: standard — one page and its form over what step 7a built.

S §7, §9: `mor.web.shop_quantities`, "How many we sell" in our app. `Supply` says whether
a number is the variant's own and how much of what was taken is still being paid for.

Done.

### 7c. Orders that wait for the merchant

Tier: heavy — money, and concurrency with cancelling.

S §7: `order_confirmation` and its label waiting, the Orders page in our app, the reason
`out_of_stock`, the 2-day timeout, cancelling while it waits, and `stock_hold`.

Done.

### 8. The storefront's fuzzers

Tier: heavy — a flow machine and a concurrent run.

The rest of S §10: orders that wait for their merchant, in the catalog machine and in
`confirming-runs`, with their checks in `tests/flow/confirming_checks.py`. Each seen to
fail on a planted bug.

Done.

### 9. A custom app in a merchant's own Shopify store

Tier: heavy — a new way to get tokens, under the locks of the others.

S §9 (how we get a token) and §12 (not published): read Shopify's docs on token exchange
first: how long its tokens last, whether they renew, and what an uninstall does to them. Then
the mode for it, in `mor.shops.shopify` and the fake `mor.dev_vendors.shop`, or
`refresh_token` if that fits, joined to the fuzzers of connecting and the concurrent run; and
how staff set up a merchant's app (`python -m mor.shops`), the addresses we call from
included.

Done.

### 10. Magento

Tier: heavy — a new shop platform whose auth, catalog, inventory and webhook model are not
designed yet.

S §2: read Magento (Adobe Commerce / Magento 2) docs first on authentication (integration
tokens / OAuth), products, stock (MSI / inventory), tax-included pricing, webhooks or
polling, and how merchants open our app or portal; update S §12, then build the read-only
module. Whatever differs from existing modes or capabilities becomes a capability value the
fake offers and the fuzzers cover too.

Done.

### 11. BigCommerce

Tier: heavy — a new shop platform whose app install, signed sessions, tokens, catalog,
inventory and webhooks are not designed yet.

S §2: read BigCommerce's docs first on embedded app auth (OAuth / signed load payload),
token lifetime, products, variants, inventory, tax-included pricing and webhooks; update S
§12, then build the read-only module. Whatever differs becomes a capability value the fake
offers and the fuzzers cover too.

Done.

### 12a. Stock pools

Tier: heavy — how a payment takes goods, its locks, and a migration of the takings.

Today a product shares one count between all its variants (`product.shared_stock`) or none.
Decided with the owner: one generic model instead. Every variant draws on exactly one
`stock_pool`, and any number of variants may draw on the same one.

- `stock_pool`: id, connection_id (empty for goods made by hand), `platform_item_id` (what the shop
  counts, unique per connection), quantity (empty: not counted). `variant.stock_pool_id` replaces
  `variant.stock`, `variant.platform_item_id` and `product.shared_stock`. The port's `ShopProduct`
  lists its pools and each variant names one, so `shared_stock` goes there and in the fake too.
- `stock_taking` and `stock_hold` name the pool they drew on. What counts against a pool: takings
  from it, a deleted variant's included, and those of a variant that draws on it now but drew on
  another then, so a change of tracking frees nothing still being paid for (S §7).
- A payment locks the pools in the order of their ids, after the merchant's lock, shared, in place
  of products and then variants. A number the merchant set stays the variant's own.
- Everything moves to it, with no second way left: Shopify, Magento, BigCommerce, the fake, goods made
  by hand, the seed, the cart, the pages (which say which variants share a count) and the fuzzers.
- **A pool says nothing of SKUs**: variants of one pool may have the same SKU or different ones.
  `skus_given_twice` refuses a SKU only where more than one *product* carries it. Within a product it
  is harmless: the code is set per product (`carriers_of` counts products already), and an order's
  line names the options chosen (`line_name`). The needs, the list of such SKUs and S §4 follow.
- News of an item's stock finds its pool, and through it the product to read.
- The fake offers products whose variants mix shared and own pools. The catalog machine, `shop-runs`
  and `confirming-runs` cover it, each check seen to fail on a planted bug. The migration's backfill
  is tried as `commands-and-tests.md` says. S §3 and §7 are rewritten.
- Where it is today: `mor.catalog.quantities` (`supplies_of`, `available_for_line`, `hold_goods`,
  `take`, `_release`), `mor.catalog.synced`, `mor.catalog.store`, `mor.storefront.selling`,
  `mor.shops.syncing` (items), `stock_text` in `mor.web.staff_layout`, migrations `0070`, `0085`,
  `0086` and `0090`, and the checks in `tests/flow/taking_checks.py`.
- `stock_taking` is append-only by a trigger, which the backfill has to get past. A deleted
  variant's takings have no variant to find a pool by, and a shop's deletion (`mor.shops.forgetting`)
  has to take its pools too, while the takings stay.

### 12b. WooCommerce

Tier: heavy — a self-hosted platform, and variations that stand for several choices.

Docs and the source of 11.4.2 were read on 29-Dec-2026. Write this into S §12, then build the
read-only module:

- **Connecting**: a Read key made under a shop manager's account (settings need
  `manage_woocommerce`), as `static_credential`, with `connect-woocommerce`. HTTP Basic over HTTPS,
  never the key in the address. `/wc-auth/v1/authorize` waits for the merchant portal.
- **Refused** only by a 401 or 403 whose JSON `code` starts with `woocommerce_rest_`: a firewall's
  403 must not close a storefront. A 404 `woocommerce_rest_product_invalid_id` is a product gone.
- **Sync** by `polling`: a Read key cannot register webhooks.
- **Settings**: `system_status?_fields=environment.language,settings` gives the language, `currency`,
  `store_base_country` and `prices_include_tax` (already false where taxes are off). Without
  `_fields` it calls other sites. The unit is `settings/products/woocommerce_weight_unit`.
- **Products**: `products?orderby=id&order=asc`, pages counted by `X-WP-TotalPages`, and
  `products/{id}/variations` for each `variable` one. `simple` and `variable` only; active when
  published, not hidden, without a password, and not virtual. `price` is the current one.
- **Pools**: a variation's `manage_stock` is `true` (its own count), `"parent"` (the product's) or
  `false` (not counted: `instock` has no limit, `outofstock` and `onbackorder` are 0).
- **"Any" variations**: an attribute a variation leaves out stands for each of the product's
  options. It becomes one variant per choice, all drawing on that variation's pool, so buyers pick a
  size and the order names it. Its id is the variation's with the choices. Bound how many one
  product may become.
- **A choice given twice** (a "Red, M" beside a "Red, any size") is flagged, not resolved: both
  variants are kept and neither is sold, with a new `Need` that tells the merchant and staff which to
  mend in the shop. It is worked out from two variants of a product with the same option values, on
  every platform, and never stored. The product's other choices go on selling.
- **SKUs**: a variation without one of its own answers with its product's, so many share one. 12a's
  rule allows that.
- **Origin and HS code**: `customs_country_of_origin` and `customs_commodity_code` (from 11.3, 6 to
  14 digits; `reading.hs_code` takes 10 at most).
- **Not for now**: a shop in a subfolder (`shop_domain` has no path), and pictures on another host.

Then try it on a real WooCommerce in a throwaway Docker container with made-up goods, removed
afterwards (the owner agreed). It needs HTTPS there, as the module speaks nothing else.

### 13. Haravan

Tier: heavy — its docs left open how an app is installed and how it exposes products,
inventory and webhooks.

S §2: read its docs first and update S §12, then the read-only module. Whatever it
cannot do becomes a capability value the fake offers too.

Then the design describes what exists, `README.md` moves the slice to Built, and this plan
goes.
