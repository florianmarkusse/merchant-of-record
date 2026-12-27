# Plan: the international storefront and the shop apps

What is left to build of `design-storefront.md` (S below), in order. One step per
session.

## Where this stands

Steps 1 to 4 are built and not deployed: `mor.catalog` and `/staff/products`;
`mor.shops` (port, registry, apps, store, inbound, renewing, syncing, comparing),
`mor.web.shops` (opening our app), `mor.sealed`, the fake platform
`mor.dev_vendors.shop`, and migrations `0058`, `0061`, `0062`, `0065`, `0066` and the
fakes' `0021`, `0022`. A shop's products are read after its webhooks and compared every
night. Connecting and the sync are fuzzed serially
(`tests/flow/test_connecting_flow_fuzz.py`, `test_catalog_flow_fuzz.py`) and together in
the concurrent run (`tests/concurrent/test_shop_runs.py`). The seed puts no products in
the fake shops: `POST S/products` there does. **Next: step 5a**, which needs
no Shopify account. Its one question to the owner, what of the merchant's own entries is
deleted, blocks only its deletion part.

**5c waits on the owner's login.** The Partner organization BorderTabby exists (its id is in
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
with the session as bearer), as no page does it before step 5b.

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

**Before the app can be listed** (after step 5c): a public server (Deploy) and staff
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
seen to fail on a planted bug. The concurrent run covers connecting too.

Done.

### 5a. The Shopify module, and deleting a shop's data

Tier: heavy — the first real platform, a change to how stock is matched, and deleting
from append-only tables.

S §4 (stock not counted), §5 (stock by inventory item) and §9 (what we delete, the
webhooks about customers), against the fake; no Shopify account is needed.

- **The module** (`ShopPlatform` gets `shopify`, every `match` in `mor.shops.registry` a
  case): Admin GraphQL 2026-10, read against its docs that day (the `shopify-dev` MCP server
  searches them, gives the schemas and validates each query). Scopes: products, inventory
  and locales, all read-only. It gives a `ShopProduct` (`mor.shops.port`) through the pure
  readers in `mor.shops.reading`; a change to how a product is read raises
  `READING_VERSION` (`mor.shops.syncing`), and the next comparison reads all anew.
- **Tokens**: `grant_type=client_credentials` with `client_assertion` and
  `client_assertion_type=urn:ietf:params:oauth:client-assertion-type:jwt-bearer`, at
  `/admin/oauth/access_token` of the shop, which is also the assertion's `aud`. RS256,
  at most 300 seconds, each `jti` once. An app that is not installed answers
  `app_not_installed`; read which status that comes with.
- **The ID token**: HS256 with the client secret; check `exp`, `nbf`, `aud`, and that `dest`
  is the shop's `https://` origin and `iss` the same with `/admin`.
- **Traps.** A throttled GraphQL call answers 200 with `THROTTLED` in `errors`, not 429, and
  its cost and restore rate are in `extensions`: a comparison costs one call per page
  and one per product that differs. `Shop.billingAddress` is deprecated for `shopAddress`.
  Prices are decimal text in the shop's currency; ids are `gid://` texts, while a webhook
  also gives plain numbers. A product's variants come in pages. `inventoryItem.tracked` says
  whether stock is counted. `ShopVariant` has no way to say that it is not yet.
- **Webhooks**: `X-Shopify-Webhook-Id` is the delivery id (`X-Shopify-Event-Id` is shared by
  several), `X-Shopify-Hmac-Sha256` the signature, in base64.
- **The fake** learns stock news by item, stock not counted, and the three privacy
  webhooks; `test_connecting_flow_fuzz.py` and `test_catalog_flow_fuzz.py` cover them, with
  an invariant that nothing of a shop is left after its deletion.
- **To ask the owner before building the deletion**: whether the defaults, makers and boxes
  the merchant entered in our app go too. They are kept per merchant, so another shop of it
  may use them, and we may have to name the maker of goods we sold (merchant contract,
  term 33).

### 5b. The app's first pages

Tier: heavy — the first merchant pages and their sign-in.

S §9 (sign-in, policy, the pages), tried against the fake shop, which has to stand for the
admin: a page that frames our app and gives its script tokens. The defaults have their
functions (`mor.catalog.defaults`); a product's own origin, weight and maker have columns
and no function that changes them. The merchant enters its boxes here
(`mor.catalog.boxes.set_boxes`), as no platform gives them (S §4); the form says that the
size is the outside, packed. `mor.web.staff_prices.abroad` prices only the first variant
that can be. The SKUs given twice come from `mor.catalog.needs.skus_given_twice`, each with
its products and a link to them in the shop.

`mor.web.shops.open_app` connects the shop and answers JSON; the shell's script calls it
first. `mor.web.csp.with_policy` puts one policy on every response, so these pages need
their own. The shell knows its shop only from its address, which nothing vouches for: it may
show nothing but itself.

### 5c. On a development store, and the listing

Tier: standard — trying what 5a and 5b built, and writing the listing.

Waits on the owner (Where this stands). The app and store are made, the app's settings
(scopes, webhooks with their compliance topics) deployed from `shopify.app.toml`, our public
key added in the Dev Dashboard, and connecting, sync, stock, uninstalling and the pages
tried on the store. Measure there what a page of the comparison costs, and settle what the
docs left open: whether `products/update` also comes when only stock changes, and what
parameters the admin opens our app with. Ends with the listing's text and review notes.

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
