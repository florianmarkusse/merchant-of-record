# Plan: the international storefront and the shop apps

What is left to build of `design-storefront.md` (S below), in order. One step per
session.

## Where this stands

Steps 1 to 6c, and the code of 6d, are built and not deployed: `mor.catalog` and
`/staff/products`; `mor.shops` (port, registry, apps, store, inbound, renewing, syncing,
comparing, branding, redactions, forgetting),
`mor.shops.shopify`, `mor.web.shops` (the shell, and opening our app), `mor.web.shop_pages`
(the merchant's pages) with `mor.web.shop_storefront` (its storefront, and sharing it),
`mor.web.staff_merchants` (`/staff/merchants`), `mor.sealed`, the fake platform
`mor.dev_vendors.shop`, `mor.storefront` (addresses, slugs, store, settings, approving,
carts, selling, showing, brands), its pages `mor.web.storefront` at hosts of their own (`mor.web.hosts`),
and migrations `0058`, `0061`, `0062`, `0065`, `0066`, `0070`, `0071`,
`0072`, `0078`, `0079`, `0084` and the fakes' `0021`, `0022`, `0024`, `0025`, `0026`,
`0030`. Shopify's module was tried on
a development store on 27-Dec-2026. A shop's products are read after its webhooks and compared every
night. Connecting and the sync are fuzzed serially
(`tests/flow/test_connecting_flow_fuzz.py`, `test_catalog_flow_fuzz.py`) and together in
the concurrent run (`tests/concurrent/test_shop_runs.py`). The seed puts no products in
the fake shops: `POST S/products` there does, and `POST S/taxes` says whether a shop's
prices include tax, and `POST S/brand` its logo and color.

**Next: the end of step 6d**, the deploy at Shopify and the try there. It waits for the
owner's yes to the tunnel and the deploy, and for the owner to approve the permission in
the store. Step 7a needs nothing of it and can go first.

Our example storefront is at `http://example.localhost:8741` once seeded. The Sandbox
Shop's goes live from our app in its fake shop's admin (Storefront, Go live), as
`tests_browser/test_storefront_smoke.py` does. In prod `live_blocker`
(`mor.storefront.settings`) answers `not_yet` until step 7b, which takes that away.

**At Shopify** the Partner organization BorderTabby has the app BorderTabby and the
development store `bordertabby-dev.myshopify.com` (demo products, prices with tax), which
has the app installed. `mor_sandbox` holds the app as `bordertabby-dev`. The addresses
last deployed are of a closed tunnel, so opening the app in the store fails until one is
opened again and deployed (`design-test-setup.md` §2; ask the owner first). The Shopify
CLI is logged in with a passkey. Not tried there: a price abroad, a product with more than
25 variants, and Shopify's own `shop/redact`, which comes 48 hours after an uninstall.
The listing's draft is `shopify-listing.md`; submitting it and choosing public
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
Step 7b here builds on cancelling before pickup (`design-refunds.md` §7) and adds to the
refund reasons and who bears them, which returns share.

**Before the app can be listed**: a public server (Deploy) and staff
sign-in, slices of their own in `README.md`. They can be built beside this plan too.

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
later. In prod a storefront stays in `preview` until step 7b: before that an order would
not wait for merchant confirmation.

Done.

### 6d. The shop's logo and colours

Tier: standard — one more read from the shop, with a fallback that exists.

S §6 (logo and color): built (`mor.shops.branding`, `mor.storefront.brands`,
`mor.web.brand_css`), with the fourth permission in `extensions/shopify/shopify.app.toml`.

Left, on the development store (`design-test-setup.md` §2; ask the owner before the tunnel
and the deploy):

- Before the new permission is approved there, compare the shop and see how the Storefront
  API refuses our token. We take a 403 or `ACCESS_DENIED` for a missing permission, and a
  401 for a token no longer good, which doubts the connection. If a missing permission
  answers 401, `shopify.read_brand` has to change.
- Then give the store a logo and a color, approve, compare, and look at the preview: that
  the Admin token opens the Storefront API, and that the logo's address is one the pages'
  policy lets in (`shopify.IMAGE_ORIGIN`).

### 7a. How many the storefront sells

Tier: heavy — what a payment takes under a lock, and gives back.

S §7: the number a merchant sets, per variant or one for each variant of the shop, with
its page in our app, and what we sold taken off as a buyer pays, from that number or from
the shop's stock. Today stock is compared once, as a checkout starts
(`mor.storefront.selling.goods_of`), never at payment, and nothing takes off what our own
orders sold: two of our buyers can pay for the last one.

Settle first, in S §7: which lock a payment takes what it sells under, beside the
merchant's shared one that paying takes today; when a payment that ends without money
gives it back; and what becomes of the numbers as a shop leaves or is deleted (S §9). The
new writes join the shop and catalog fuzzers, with the invariant that we never sold more
than there was for us.

### 7b. Orders that wait for the merchant

Tier: heavy — money, and concurrency with cancelling.

S §7, for an order with a line that has no number: `order_confirmation`
(`awaiting_merchant`, `confirmed`, `out_of_stock`, `timed_out`, `cancelled`), its label
waiting, the Orders page in our app with "Confirm stock & get label" and "Out of stock —
refund buyer", `out_of_stock` with its entries and credit note, and the 2-day timeout under
the order's lock. An order whose every line has a number books its label at once, as API
orders do, and one the merchant cannot send is cancelled before pickup as it is today.
Then `live_blocker` lets prod go live.

Settle first: a cancellation is one per shipment (`shipment_cancellation`), and an order in
`awaiting_merchant` has none yet. A buyer who cancels then needs a way that transitions
`order_confirmation` to `cancelled` and refunds without going through a shipment.

### 8. The storefront's fuzzers

Tier: heavy — a flow machine and a concurrent run.

The rest of S §10. After step 7b. Each check seen to fail on a planted bug.

### 9. Haravan

Tier: heavy — its docs left open how an app is installed and how it exposes products,
inventory and webhooks.

S §2: read its docs first and update S §12, then the read-only module. Whatever it
cannot do becomes a capability value the fake offers too. Then the design describes what
exists, `README.md` moves the slice to Built, and this plan goes.
