# Plan: the international storefront and the shop apps

What is left to build of `design-storefront.md` (S below) and `design-in-shop.md` (I below),
in order. One step per session.

## Where this stands

Steps 1 to 13i are built and not deployed: `mor.catalog` and
`/staff/products`; `mor.shops` (port, registry, apps, store, inbound, renewing, syncing,
comparing, branding, redactions, forgetting),
`mor.shops.shopify` (both `signed_key` and `refresh_token` via token exchange with
expiring offline tokens), `mor.shops.magento` (read-only REST V1 over OAuth 1.0a
`HMAC-SHA256`, `static_credential` non-expiring per-shop credentials, `polling` hourly
comparison, MSI stock with legacy fallback, and `media_origin` per-storefront `img-src`
CSP, plus order copies via `mor.shops.extension_copies` and its Magento 2 PHP extension in
`extensions/magento/`; registered via `python -m mor.shops add-magento` and
`connect-magento`; tried on no real store yet),
`mor.shops.bigcommerce` (catalog sync on the same `static_credential` and `polling`, plus
`RECORDS_ONLY` + `COMPENSABLE` order copies over Orders V2 REST; in-shop checkout held
off like Shopify per I §6; registered via `add-bigcommerce` and `connect-bigcommerce`;
tried on no real store yet),
`mor.shops.woocommerce` (read-only catalog sync on the same two, plus order copies via
`mor.shops.extension_copies` and its PHP plugin in `extensions/woocommerce/`; registered via
`add-woocommerce` and `connect-woocommerce`; its reads and extension were tried on a real 11.4.2, connecting
one from the command line was not), `mor.web.shops` (the shell, and opening our app), `mor.web.shop_pages`
(the merchant's pages) with `mor.web.shop_storefront` (its storefront, and sharing it) and
`mor.web.shop_quantities` (how many it sells) and `mor.web.shop_orders` (its orders),
`mor.web.staff_merchants` (`/staff/merchants`), `mor.sealed`, the fake platform
`mor.dev_vendors.shop` (including the `static` polling-only flavour), `mor.storefront` (addresses, slugs, store, settings, approving,
carts, selling, showing, brands), copies of our orders in a shop (`mor.order_copies`, on the
fake alone; the merchant's page is `mor.web.shop_keeping`), selling inside the merchant's own shop (`mor.extension`, its requests in `mor.web.extension`, the merchant's page `mor.web.shop_selling`; on the fake alone), how many it sells (`mor.catalog.quantities`, from the stock pool each variant draws on,
alone or with others),
orders that wait for their merchant (`mor.orders.confirmations`, `confirming`, `review`), its pages `mor.web.storefront` at hosts of their own (`mor.web.hosts`),
and migrations `0058`, `0061`, `0062`, `0065`, `0066`, `0070`, `0071`,
`0072`, `0078`, `0079`, `0084`, `0085`, `0086`, `0088`, `0089`, `0090`, `0091`, `0092`, `0095`, `0096`, `0097`, `0098` and the fakes' `0021`, `0022`, `0024`, `0025`, `0026`,
`0030`, `0031`, `0032`, `0033`, `0034`, `0035`, `0036`. Shopify's module was tried on
a development store on 27-Dec-2026, and its logo and color on 28-Dec-2026. A shop's products are read after its webhooks and compared every
night (or hourly for polling-only platforms). Connecting and the sync are fuzzed serially
(`tests/flow/test_connecting_flow_fuzz.py`, `test_catalog_flow_fuzz.py`) and together in
the concurrent run (`tests/concurrent/test_shop_runs.py`, covering the `static` flavour
too). Orders that wait for their
merchant are fuzzed in the catalog machine and in a concurrent run of their own
(`tests/concurrent/test_confirming_runs.py`), and the copies of them in both. The seed puts no products in
the fake shops: `POST S/products` there does, and `POST S/taxes` says whether a shop's
prices include tax, and `POST S/brand` its logo and color.

**Next: step 13j**, Apple Pay and Google Pay (after the demo and Stripe's answer per
`design-wallets.md` §5), or **step 14**, Haravan. 13i is done:
- `mor.shops.bigcommerce` implements `create_copy`, `cancel_copy` and `find_copies` over
  Orders V2 REST (`POST /v2/orders` with custom line items, `PUT /v2/orders/{id}` with
  `status_id=5`, `GET /v2/orders?email=orders@bordertabby.com` scanning `external_id`).
- `mor.shops.registry.order_copies` returns `OrderCopies(stock=CopyStock.RECORDS_ONLY,
  guard=DuplicateGuard.COMPENSABLE)` for BigCommerce; `has_extension` stays `False`
  (treated like Shopify until BigCommerce answers I §6 and a test store is available).
- Still to verify once a real BigCommerce test store is opened: `weight_units` values,
  `POST /v2/orders` address/country validation, `GET /v2/orders?email=…` pagination/204,
  and zero customer emails on Orders V2 creation.

A merchant's own address is `mor.hosts` with its page `mor.web.shop_address`, and
`mor.web.hosts` picks the app that answers at a host. A new link to a buyer's checkout or order starts from
`mor.hosts.serving.checkout_address`, never from `self_url`, so the extension's answer does
too; a new page of a buyer's joins `buyer_pages` in `mor.web.main` and is then also served
at merchants' checkouts. On a laptop an address below `localhost` works by itself
(`shop.fruit.localhost`). What the server must do for these is in `README.md`, Deploy.
Apple Pay and Google Pay are 13j, after 13i and the demo (`README.md`).

What a shop may choose about copies, and why
not, is `mor.order_copies.settings`, for the page and the command line; a later platform
gets both by its entry in `mor.shops.registry` alone. The sandbox's shops that were seeded
before 13c take no copies: only apps the seed makes from then on do. A merchant signs in to us and has its
pages there (13a, 13b; `design-sign-in.md` §5): `mor.people`, `mor.emails`,
`mor.web.sign_in`, `mor.web.shop_session` (who asks, at either address),
`mor.web.shop_people`, migrations `0093` and `0094`. A new page of a merchant's joins
`merchant_pages` in `mor.web.main` once and is served at both addresses; its refused form
is the page again, through `NotRead` and `Refused`.
To check before starting 13g: the newest logs in `~/.local/state/soak/mor/logs`. The first
soak of 13c to 13f is the first one on their commits or later; `catalog-flow` failing on
`3834246` was fixed in `2b356e7`. In `catalog-flow` "waits though its merchant wants its
label at once" is reached in 1 to 2% of runs (with 13f 3 of 329, before it 7 of 338, too few to tell
apart), so its next soak may fall short of 100.
13a to 13i build I: selling inside the merchant's own shop, at its own address,
with orders copied back. Haravan (14) comes after them. `static_credential`, `polling` and per-storefront
`media_origin` CSP are already built for self-hosted platforms, with registering,
connecting and rotating a shop's token (`add_static_app`, `connect_static_shop`). A
platform that lists one good several times gives each listing a variant id of its own and
all of them one pool id (S §4); in tests, `tests.shops.catalog.one_listing` makes such a
product.

To look at once there is a real Magento store, found while reading its source for 12c and
tried nowhere: a configurable's disabled options (`status` 2) are not left out, so we may
sell them; and its product lists seem to leave out `stock_item`, so goods it does not
count (`manage_stock` off) may be read as counted.

Open, blocking no step: a merchant whose shop uninstalled our app sees none of its pages, so
neither the orders nor the labels it still has, in the shop's admin or signed in to us.
Until that is designed it writes to us.

Open, blocking no step: a merchant whose order was booked as its shop took the goods, and
that then finds none on the shelf, can only cancel it. The shop puts the goods back on its
count, and nothing is held back as after "out of stock" (S §7), so the next buyer may pay
for the same missing one until the merchant corrects its count, as its page asks. The same
holds for an order it confirmed itself and then cancels.

Waiting on the owner, blocking no step: asking BigCommerce whether we may send buyers
abroad to our own checkout (also from a private app, I §6) if we ever enable in-shop
checkout there; a BigCommerce test store to try steps 11 and 13i on (its docs do not list
what `weight_units` may say, so look at that first); sending Shopify the questions in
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
- A new milestone of a fuzzer is measured before the commit: a full soak wants 100 of
  each within `most_examples`. Runs side by side need a copy of the tree each, as those of
  one checkout wait for its test database, and each begins with the same first example, so
  it counts once. In `shop-runs` "opened while it was removed" is reached in about 3% of
  runs (30-Dec-2026), so its next soak may fall short.
- In the catalog fuzzer a scene goes on from a change at a shop only through
  `_read_the_change`: a comparison that waits to be retried keeps a new one from
  starting. A check that wants something of a shop asks that its connection is
  `connected`, as one that left without telling us keeps its `write_key`. A scene can be
  pinned by calling the machine's rules in order, as the tests at the end of
  `test_catalog_flow_fuzz.py` do.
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

One generic model, decided with the owner: every variant draws on exactly one `stock_pool`, and any
number may draw on the same one, in place of a count per variant or one for a whole product
(S §3, §7). A SKU is refused only where more than one product carries it (S §4).

Done.

### 12b. WooCommerce

Tier: heavy — a self-hosted platform, and variations that stand for several choices.

S §12 says how it is read, and S §4 that a choice given twice is not sold.

Done.

### 12c. One Magento product in several listings

Tier: heavy — it changes which SKUs may be sold, on every platform.

Decided with the owner: both listings may be sold. One physical good that a shop lists as
several products is one stock pool, so its SKU is not given twice, and it has an HS code
only while all of them were classified with the same one (S §4, §5, §7, §12).

Done.

### 13a. A merchant signs in to us

Tier: heavy — authentication of people outside.

`design-sign-in.md` §1 to §4: people, whom staff give a merchant's pages, the code by
email, the session, and the page that says which merchants a person has.

Done.

### 13b. The merchant's pages, signed in

Tier: heavy — who may enter what of a shop, with a second way to be known.

`design-sign-in.md` §5: the pages of `mor.web.shop_pages`, `shop_storefront`,
`shop_quantities` and `shop_orders` under `/merchant/…`, without JavaScript, and a person
inviting colleagues. Who is asking comes from `mor.web.shop_session`: from Shopify's
script alone now. A merchant may have several shops, and one of a hosted storefront only
has none. The numbers it sets aside need this too.

Done.

### 13c. Order copies, on the fake shop

Tier: heavy — a flow with a vendor call, how stock is counted, and when a label is booked.

I §1, §4: what a platform allows, the copy with its guard, cancelling it, and how what is
taken is counted. What is sold from a number set aside only records. The fake offers each
kind; the fuzzers draw them. Turned on from the command line.

Done.

### 13d. Labels once taken, and the pages of order copies

Tier: heavy — a second way to confirm an order, in a flow that moves money.

I §4: the setting `once_taken`, where the copies confirm the order through
`mor.orders.confirming`; the merchant's page for both settings; the copy on its Orders page
(which now tells it to take the goods off by hand, also where the copy did) and on staff's,
with trying again; asking it to correct its count where the shop had too few.

Done.

### 13e. The merchant's own address

Tier: heavy — hosts, certificates and cookies. I §3.

Done.

### 13f. The extension's protocol, on the fake shop

Tier: heavy — a signed contract that every extension keeps.

I §2, §5: from the shop's cart to our checkout. The shop's pages keep its own prices; ours on
them are postponed (I §2, Later).

Done.

### 13g. WooCommerce's extension

Tier: heavy — the first PHP here. I §2, §4, §6; tried on a real install.

Done.

### 13h. Magento's extension

Tier: heavy — a second extension, whose stock is reserved in Magento's own way.

As 13g. I §2, §4, §6.

Done.

### 13i. BigCommerce

Tier: heavy — its rules on checkouts, and orders without a guard known.

`RECORDS_ONLY` + `COMPENSABLE` order copies over Orders V2 REST; in-shop checkout held
off like Shopify (`has_extension = False`) per I §6.

Done.

### 13j. Apple Pay and Google Pay

Tier: heavy — a payment method, and names registered at a vendor.

`docs/design-wallets.md`, at our own host first. After 13i and the demo for possible customers
(`README.md`), and once Stripe has answered its §5: the first answer may be that we cannot
have them. The port, the fake and the page can be built without a real PSP; the real buttons
cannot.

### 14. Haravan

Postponed by the owner on 30-Dec-2026, until after 13a to 13i.

Tier: heavy — its docs left open how an app is installed and how it exposes products,
inventory and webhooks.

S §2: read its docs first and update S §12, then the read-only module. Whatever it
cannot do becomes a capability value the fake offers too.

Then the design describes what exists, `README.md` moves the slice to Built, and this plan
goes.
