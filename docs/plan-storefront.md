# Plan: the international storefront and the shop apps

What is left to build of `design-storefront.md` (S below), in order. One step per
session.

## Where this stands

Steps 1 to 5c are built and not deployed: `mor.catalog` and `/staff/products`;
`mor.shops` (port, registry, apps, store, inbound, renewing, syncing, comparing, redactions,
forgetting),
`mor.shops.shopify`, `mor.web.shops` (opening our app), `mor.sealed`, the fake platform
`mor.dev_vendors.shop`, and migrations `0058`, `0061`, `0062`, `0065`, `0066`, `0070`, `0071`,
`0072` and the fakes' `0021`, `0022`, `0024`, `0025`. Shopify's module has met no store yet, only answers
written from its docs (`tests/shops/test_shopify.py`). A shop's products are read after its webhooks and compared every
night. Connecting and the sync are fuzzed serially
(`tests/flow/test_connecting_flow_fuzz.py`, `test_catalog_flow_fuzz.py`) and together in
the concurrent run (`tests/concurrent/test_shop_runs.py`). The seed puts no products in
the fake shops: `POST S/products` there does, and `POST S/taxes` says whether a shop's
prices include tax. **Next: step 5d**, which needs no Shopify account. Its design is
agreed with the owner: S §9 (the shell, what the merchant enters, the pages).

**5e waits on the owner's login.** The Partner organization BorderTabby exists (its id is in
`npx -y @shopify/cli@latest organization list`; the organization "My Store" beside it is not
ours to use, as an app made in a store's organization gets no public distribution). There
is no store and no app in it yet. The Shopify CLI is logged in, but Shopify refuses to list
or create stores until the login uses a passkey or two-step authentication: the owner
adds one, signs out of Shopify in the browser, and runs `npx -y @shopify/cli@latest auth
login` again, choosing another account. Then, as the owner approved: `store create dev`
with the name "BorderTabby Dev", plan `basic`, country `VN` and demo data, and `app init`
with the name "BorderTabby" and template `none`. Terms are the owner's to accept.

Trying it in the sandbox needs `SECRET_KEYS` from `.env.sandbox`, a file the owner makes
once (`design-test-setup.md` §2; the hooks refuse an agent's write to it), and then the
seed, which installs our app in a fake shop per flavour. Tests have a key of their own
(`tests.helpers.KEYS`). Opening the app at the fake is by hand (`POST S/open` at the fake, then `POST /shops/{app_id}/open`
with the session as bearer), as no page does it before step 5d.

Before trying step 1 or 2 by hand: a database whose market data was loaded before
migration `0061` knows no HS prefixes, so no product gets a category from its code. Load
it again (`mor.markets.load --write`), then seed.

**Refunds, returns and disputes are built** (`design-refunds.md`, `design-disputes.md`).
Step 8 here builds on cancelling before pickup (`design-refunds.md` §7) and adds to the
refund reasons and who bears them, which returns share.

**Before the app can be listed** (after step 5e): a public server (Deploy) and staff
sign-in, slices of their own in `README.md`. They can be built beside this plan too.

## How a step is done

- Read first: the design, `.ai/rules/commands-and-tests.md`, and the conventions'
  `testing.md`, `storage.md`, `postgresql.md` and `messaging.md`; with a fuzzer
  `fuzzing.md`, with pages `web.md`, for the port and fakes `vendors.md`.
- What a new thing has to join: a database enum `mor.db.enums`; an id `mor.ids`; a
  string code `ast-grep/rules/typed-domain-codes.yml`; a function that sends facts
  `tests/test_coverage_ledger.py`; a fact version its recorded schema; a page
  `tests/web/page_states.py`; a fuzzer `deploy/soak.toml`.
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
`checkout_session_line` has its `maker_id`, which step 6 fills.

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

What 5c left for the pages to call. The four that only tests call are in
`vulture_whitelist.py`, and leave it here:

- `mor.catalog.entering.lock_entry` comes first in the transaction of every form, and
  answers `ShopLeft` for an uninstalled shop. Its `LockedEntry` goes to the writers:
  `mor.catalog.defaults` (`add_maker`, `set_shop_defaults`, `set_type_weight`,
  `remove_type_weight`, `set_own_facts`), `mor.catalog.boxes.set_boxes` and
  `mor.catalog.shop_prices.answer_prices`. A refusal after a write (a maker added, then
  `NoSuchProduct`) needs `tx.force_rollback`.
- The form about tax carries the `setting_number` it was shown (`ShopPrices`), and gets
  `SettingChanged` when it is not that any more. It parses the rate itself: `TaxTakenOut`
  raises on one that is not between 0 and 1.
- `mor.catalog.seller_catalog.read_seller_catalog` reads a merchant's products with what
  they need, and `mor.catalog.abroad.abroad` a product's price per country.
- The tests' forms are in `tests/flow/entering_actions.py`.

`mor.web.shops.open_app` connects the shop and answers JSON. `mor.web.csp.with_policy`
puts one policy on every response, so the shell needs its own. From Shopify's docs (read
27-Dec-2026): App Bridge is `https://cdn.shopify.com/shopifycloud/app-bridge.js` after a
`shopify-api-key` meta tag; it adds the token to a `fetch` to our own address that sets no
`Authorization`, and asks again with a new one after a 401 with
`X-Shopify-Retry-Invalid-Session-Request: 1`; a link into the admin has `target="_top"`.

### 5e. On a development store, and the listing

Tier: standard — trying what 5a to 5d built, and writing the listing.

Waits on the owner (Where this stands). The app and store are made, the app's settings
(scopes, webhooks with their compliance topics) deployed from `shopify.app.toml`, our
public key added in the Dev Dashboard, and connecting, sync, stock, uninstalling and the
pages tried on the store. Measure there what a page of the comparison costs, and settle
what the docs left open: whether `products/update` also comes when only stock changes,
and what parameters the admin opens our app with. Ends with the listing's text and
review notes.

What to know of `mor.shops.shopify`:

- Our `shop_app` row has the platform `shopify`, `signed_key`, and as its address
  `https://admin.shopify.com`; a call goes to the shop's own address.
- A page asks for 5 products with 25 variants each, a product alone for 100 variants a
  time (`PRODUCTS_PER_PAGE`, `VARIANTS_LISTED`, `VARIANTS_ALONE`), a guess to be set by the
  cost measured. A Standard shop's bucket holds 2,000 points and gets 100 a second.
- A product with so many variants that reading it takes more points than the bucket holds
  is throttled halfway each time, starts over, and is never read. See from the cost how
  many that is, and if a shop can have it, wait inside the read or keep where it was.
- Only the token error `app_not_installed` counts as uninstalled: see the real answer.
- The webhooks to subscribe to are `app/uninstalled`, `products/create`, `products/update`,
  `products/delete`, `inventory_levels/update` and `inventory_items/update`, beside the
  privacy topics. A price that is no whole number of our minor units is not read.

Ask the owner each time before: choosing public distribution (it cannot be changed
later), opening a tunnel, submitting the listing. A tunnel may forward only `/shops/` and
`/webhooks/shop/` and the pages' own files, as the staff pages and the fakes have no login.
The client secret and private key go into the ignored env file by the owner's hand, never
into a chat.

### 6. The storefront

Tier: heavy — public pages, the first buyer cookie and a host per merchant.

S §6: the template with the merchant's look, cart, checkout, preview, `noindex`, paths by
language, the cookie, and the browser smoke suite over it. A cart is priced by
`mor.catalog.prices.cart_request` and `mor.quote.estimates` (`estimate` reads,
`ask_within_limit` asks); the page checks `needs_of` itself, as what may not be sold yet
is priced too. The session's lines name each product's maker (`maker_id`, S §9), its
own or the default. In prod a storefront stays in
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
