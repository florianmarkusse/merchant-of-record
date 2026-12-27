# The international storefront and the shop platforms

Status: decided, being built by `plan-storefront.md`. Platform facts were read in their docs on
26-Dec-2026; §12 lists what was not found there.

## 1. What this is

Most merchants we talk to sell on Shopify or Haravan, and do not consider us if they
have to build something. So a merchant installs our app in its shop, and gets a second,
international shop that we host:

```
merchant's shop (Shopify, Haravan …)            ours
┌───────────────────────────────┐   button   ┌──────────────────────────────┐
│ banner for visitors from a    │ ─────────▶ │ merchant.bordertabby.com     │
│ country we serve              │            │ catalog ▸ cart               │
│                               │  products, │      │                       │
│ products, stock               │ ─ stock ─▶ │      ▼                       │
│                               │            │ checkout session ▸ quote ▸   │
│ order, for the merchant to    │ ◀─ paid ── │ payment (exists today)       │
│ pack                          │   order    │                              │
└───────────────────────────────┘            └──────────────────────────────┘
```

The merchant's own checkout is never changed, replaced or redirected. A visitor who
stays in the merchant's shop buys there as before. One who chooses the international
shop buys from us, in our shop, by our terms.

It comes next to the two other ways in, and all three end in the same checkout session:

| Way in | For | Catalog | State |
|---|---|---|---|
| API | merchants with their own site | none, lines per session | built |
| Payment links | social selling | none, or saved products | not built |
| **Storefront** | merchants on a shop platform | synced from the platform | this document |

## 2. What is shared and what is per platform

| Shared, once | Per platform |
|---|---|
| products, variants, stock, what is sellable (§4) | reading a product or the whole catalog |
| the sync's inbox, order of events and full comparison (§5) | webhook signature and decoding |
| storefront, cart, checkout (§6) | nothing |
| the order's way back and an oversale (§7) | creating and cancelling an order |
| the banner's script and its country answer (§8) | the wrapper that loads the script, and its settings form |
| connection, settings, uninstall (§9) | sign-in and token refresh |

A platform is a **port** like a carrier or PSP (`design-architecture.md` §6): plain
functions over frozen records, one registry that matches on `ShopPlatform`, differences
as capability data on our app there (`shop_app`: one per platform and environment, as a
carrier account), and a fake platform over HTTP that offers every mode. The code is `src/mor/shops/` (port, registry, one module per platform) and
`src/mor/catalog/`; the storefront's pages are in `src/mor/web/`. The extension packages
live in `extensions/<platform>/` and hold only the wrapper.

## 3. Records

```
shop_app            id, platform, kind, name, address, how it gets tokens, client id,
                    client secret and signing key (encrypted)
shop_connection     id, app_id, merchant_id, shop_domain, state, the tokens in force
                    (encrypted), their number and when they end, connected_at,
                    forgotten_at (when its data was deleted; empty once it connects),
                    prices_include_tax (empty: not read yet) and tax_setting_number,
                    one more with each change of it
                    UNIQUE (app_id, shop_domain)
shop_connection_change
                    connection_id, number, state, who and when; append-only
shop_price_answer   connection_id, number, tax_setting_number (the one it was given
                    for), reading (as_listed, tax_taken_out), the rate as an exact
                    fraction, who and when; append-only, the newest in force
shop_link           app_id, shop_domain, number, merchant_id: whose shop it is, set by
                    staff before it installs
shop_inbox          app_id, delivery_id, shop_domain, topic, raw body (empty: about
                    a customer, or its shop was deleted)
                    UNIQUE (app_id, delivery_id)
shop_redaction      inbox_id (the webhook that asked), app_id, shop_domain, asked_at,
                    ended (deleted, still_installed), ended_at
shop_notice_unmatched
                    a notice for a shop that is no connection yet
shop_product        id, connection_id, platform_product_id, a digest of what was read
                    last (empty: the shop has none such), the run that saw it last
                    UNIQUE (connection_id, platform_product_id)
shop_stock_unmatched
                    news of the stock of an item no variant we know has
product             id (its shop_product's, if a shop has it), merchant_id,
                    connection_id (empty for one made by hand), state (active, inactive,
                    removed), product_type, material, options, images, and its own
                    origin_country, weight_g and maker_id, with who changed those last
                    and when
product_text        product_id, language, title, description
variant             id, product_id, platform_variant_id, position, option values,
                    merchant_sku, price_minor, currency, weight_g, origin_country,
                    merchant_hs_code, platform_item_id (what its stock is counted of),
                    stock (empty: the shop does not count it)
maker               id, merchant_id, name, address; a correction is a new row
catalog_defaults    merchant_id, origin_country, maker_id
product_type_weight merchant_id, product_type, weight_g
classification_suggestion
                    product_id, source, number, source_version, hs_code (empty when
                    the source has none any more), sureness_percent
product_category_choice
                    product_id, number, category (empty: as the code gives)
product_classification
                    product_id, number, hs_code, and what it was decided from;
                    beside it the suggestions that were shown
catalog_run         one full comparison of a shop: number, state, who asked, started,
                    ended, counts; one running per connection
storefront          merchant_id, slug UNIQUE, state, name, logo, accent colour,
                    support email
merchant_box_set    merchant_id, number: the boxes whole, the newest in force
merchant_box        box_set_id, position, name, outside size, own weight, most goods
                    weight
cart, cart_line     storefront_id, variant_id, quantity
channel_order       order_id UNIQUE, connection_id, state, platform_order_id
channel_request     one try to create or cancel it, as `carrier_request`
```

- **`Product` is the one `design-merchant-surfaces.md` §3 names**, so payment links use
  it too. A synced product belongs to the platform: our pages never edit what comes
  from there, only add what the platform lacks.
- **Built so far**: `shop_app` to `shop_stock_unmatched` and `catalog_run` (`mor.shops`),
  `product` to `product_classification` and the boxes (`mor.catalog`).
- **A sold line stays a snapshot** (`checkout_session_line`). No sync changes an order.

```
connection:   connected ⇄ needs_reconnect ─▶ uninstalled ─▶ connected (installed again)
storefront:   preview ─▶ live ⇄ paused ─▶ closed
channel_order: creating ─▶ created ─▶ cancelling ─▶ cancelled
                  ├─▶ refused_no_stock ─▶ creating (the merchant restocked) | refunded
                  └─▶ needs_person
```

## 4. What is sellable

A synced variant is shown to buyers only when we can sell and ship it. Until then the
merchant sees which of these is missing:

1. the merchant is approved (KYB) and has a ship-from address;
2. the category is one we offer (apparel only today);
3. weight and country of origin are known, and one of the merchant's boxes takes it;
4. **we have classified it** (`design-shipments.md` §4);
5. it has a `merchant_sku`, unique in the shop;
6. the maker's name and address are known (merchant contract, term 33);
7. its merchant said how to read its price, where the shop's prices include tax (below);
8. it is active in the shop and in stock. A variant whose stock the shop does not
   count is in stock. One that the shop goes on selling at zero is not: that is often a
   pre-order, which we do not ship abroad.

- Shopify has fields for origin and HS code, which many shops leave empty; Haravan's docs
  show neither where we looked. So the app has **shop-wide defaults** (origin, maker,
  weight per product type), each changeable per product. A variant's own value goes
  first, then its product's, then the shop's. They are kept per merchant, as its SKUs
  are, so two shops of one merchant share them.
- **The category follows from our HS code**: `categories.csv` names the HS prefixes of
  each category, and the longest one that fits decides, so nobody sets it for clothing.
  Staff may choose another for a product, or go back to the code's. A choice stays when
  the code changes. A code that settles no category (keycaps, lacquerware and wood have no
  prefixes) needs that choice. API lines go on naming their own.
- **A SKU left out or given twice is stored**, since a shop allows both, and is a thing
  the variant lacks. Twice counts over all the merchant's products, inactive ones too.
- **A SKU given twice is told to both sides**, as only the merchant can mend it, in its
  shop. The staff page and the merchant's app list each such SKU with every product and
  variant that carries it. The list is worked out from the catalog, never stored, so it
  empties by itself once the shop is mended, and the SKU then gets the code of the
  product that kept it. The merchant also gets an email when a sync finds a new one
  (with the notify slice, `README.md`), one per sync and not one per SKU.
- **A shop whose prices include tax** (Shopify's `Shop.taxesIncluded`). We read a price as
  the merchant's own, without tax (`design-architecture.md` §8), so its buyers abroad
  would pay its home tax. We do not guess: the merchant is told on top of every page of
  our app, and answers for that shop. Until then its products show no price abroad and
  are not sellable.
  - `as_listed`: the listed price is its price without tax, and it is paid that in full.
  - `tax_taken_out`: the merchant names the rate its prices include, and its price is the
    listed one without it, rounded half up to the minor unit. One rate per shop.

  The setting is read with every page of the comparison and at the first opening, so a
  change shows by the next morning. A shop that staff linked is not asked for its profile
  as it opens, so its setting comes with the first page of its comparison. A setting not
  read yet leaves the products waiting as an unanswered one does. An answer holds for the
  setting it was given for: once the shop changes that, even to and fro, it is asked
  anew, and a form shown before the change is refused. The variant keeps the shop's own price, and one pure function gives the merchant's
  from it for everything that prices, so an answer changes no stored product. The page
  tells the merchant that what it owes at home on its sale to us is its own to find out.
  An email about it comes with the notify slice (`README.md`).
- **Classifying is our bottleneck**: a person does it per SKU today, and a shop brings
  hundreds. A code is set per product and applied to each of its SKUs, as sizes and
  colours share one. Each SKU still gets its own `sku_classification` row, so orders
  explain themselves as before. A SKU that another product carries too gets none, as the
  code would hold for that one as well.
- **A SKU's code follows its product.** One that joins a product we classified gets that
  code. One that ends up on a product we have not classified, while its code was decided
  for another, has none any more: a row without a code withdraws it, as we would else
  sell goods under a code set for others. A code set for the SKU by itself stays until
  the SKU joins a classified product.
- **A code is set on what the person saw.** The form brings back a digest of the
  evidence, the suggestions and the code in force; if one changed since, it is refused
  and the page shown again. Whoever changes a product, its texts or its variants takes
  the product's row lock (`mor.catalog.store.lock_product`), after the merchant's where
  a step takes both.
- **Built so that classifying can be automated.** Every decision is a labelled example:
  beside the code we store what it was decided from (title, description, type, material,
  the merchant's own code) as it read then, and who or what decided. A suggestion is its
  own row (source, its version, code, how sure), never the classification itself, and
  staff confirm or correct it. The merchant's own code is the first source: it suggests
  one only where the variants agree on it and it has at least 6 digits, and does not
  say how sure it is. So a new source (the merchant's code, the same maker's
  similar product, a vendor, an LLM) is one more writer of suggestions. A source may
  decide alone, per category and above a sureness set in data, only once it has proved
  itself on those examples.
- **The parcel.** A session needs one, and a cart has none. The merchant gives its boxes
  (outside size as packed, own weight, most goods weight): the outside is what a carrier
  measures and bills. A pure function takes the smallest box whose weight limit holds
  the cart. A cart that fits none is refused with "order fewer
  items". What a wrong box costs goes to the merchant, as wrong dimensions do today
  (term 7).
- **Where the boxes come from** (docs read 26-Dec-2026). The merchant enters them in our
  app: Shopify documents no query for a shop's saved packages, only changing them, and
  Haravan's variant has no size. Both give a variant's weight. From API version 2027-01
  Shopify also gives each item's packed size (`InventoryItemMeasurement.packedDimensions`,
  zeros when not set), which can later rule out a box that is too small for the goods.

## 5. Sync

- **A webhook only says that something changed.** Its raw body goes into the inbox
  (`design-messaging.md` §7, `push_thin`), and an effect reads the product as it is now.
  Shopify promises no order between webhooks and says not to rely on them alone.
- **One reader per product.** The effect holds the product's advisory lock from the read
  to the write, so an older answer never overwrites a newer one. A change during the read
  brings its own webhook, which runs after it.
- **The guard** is the platform's delivery id, which `shop_inbox` is unique on, and not
  on the body's hash as the other inboxes are: a shop uninstalled twice may send the
  same bytes, and the second must count. Where none is documented (Haravan), a
  repeated webhook only costs one more read, so nothing depends on it.
- **A change of stock alone** brings `inventory_levels/update` and, about 6 seconds
  later, `products/update` too (seen on a store, 27-Dec-2026). We take both: the first is
  sooner, and nothing says that the second always comes.
- **A stock webhook names only an item**, what a variant's stock is counted of, and not
  the variant (Shopify's `inventory_levels/update`). So a variant keeps its item's id.
  An item we do not know may be in a product that is being read at that moment, from
  before its stock changed. So the news is kept, and the match runs from both sides
  (`design-messaging.md` §7). Whether stock is counted at all is news of it too.
- **A product the shop deleted** becomes `removed`: it loses its variants and is shown
  nowhere, and its row and the decisions on it stay. Brought back, it is the same one.
- **A full comparison** (`catalog_run`) at connecting, then nightly (01:00 in Hanoi), and
  when a person asks. It finds what a lost webhook left out. It writes no product: one
  that differs from the digest of what we read, or that the shop did not list, is read
  by its id as after a webhook, so a page that is old by then does no harm and a product
  created during the run is never lost. Connecting again replaces a run under way.
- **A shop that is not connected is not read**, and news of its products is dropped, as
  connecting compares everything.
- **Rate limits** are the platform's answer: the read is asked for again at the moment
  the answer names, at most an hour later.
- **A read we cannot decode** (a currency we do not support, say) changes nothing and is
  tried again, its error kept on the delivery.
- **Descriptions are foreign HTML.** They are read into our own small set of blocks
  (paragraph, list, bold) and never passed on as markup.
- **Images** stay on the platform's image servers; the storefront's CSP names them.

## 6. The storefront

One template for all, server-rendered, mobile first, working without JavaScript. The
merchant sets name, logo, accent colour (checked for contrast) and support email.

Pages: home with the collection, product with its variants, cart, and the terms, returns
and contact pages. The cart's button makes a checkout session **through the same
function as the API**, and the buyer goes on at the existing checkout.

- **Prices come from our stored catalog**, never from the browser.
- **What a price shows.** The buyer picks a country (the banner fills it in). The page
  shows the goods price with our fees inside, in that country's currency, by the same
  functions as the quote. The cart shows the estimate for that country: shipping, duties,
  taxes and total. So a buyer knows the total before typing an address. The quote at
  checkout stays the only price that binds.
- **The cart** is a row, found by a random token in a host-only cookie. These are our
  first buyer cookies; it is strictly needed, so it asks for no consent, and nothing
  else is stored.
  A product's price needs no vendor. A merchant sees both before it may sell.
- **Asks that cost money** are limited per day, or a script could run up duty lookups:
  1,000 new ones per merchant (`DAILY_STOREFRONT_ASKS`), counted apart from its API
  estimates. A merchant whose KYB is not approved (pending or suspended) has 100, as anyone who installs the app
  becomes a merchant. Over the limit the cart says shipping is worked out at checkout, which has
  no such limit, so no buyer is stopped.
- **Address.** `{slug}.bordertabby.com`, the domain being configuration, with one wildcard
  certificate. The slug is approved with the merchant, so nobody takes another brand's
  name. A merchant's own domain comes later: the host is looked up in a table from the
  start. Staff and merchant pages live on another host, and no cookie is ever set for
  the parent domain, as every storefront shares it.
- **Checkout stays on one host of ours in v1**: wallets register each domain with the PSP.
- **Search engines.** Every storefront page is `noindex` by default, so it never competes
  with the merchant's own shop. Being found abroad, with `hreflang` between the two
  shops, is a later setting the merchant turns on.
- **Languages.** English first. Product text has a language on its row, our own words are
  a typed table per language, and paths begin with the language (`/en/…`) from day one.
  Adding a language then changes no address and no table.
- **Preview.** Before approval the merchant sees its storefront through a private link,
  with its real products and no way to pay.

## 7. The order's way back, and stock

```
order_paid ─▶ channel_order `creating` ─▶ created ─▶ book the label
                 ▲        └─ no stock ─▶ refused_no_stock
                 │                          ├─ setting `refund` ────────▶ refund in full
                 └── the merchant restocked ┴─ setting `ask_merchant` ──▶ refund in full
                                                 (it says so, or 2 days without an answer)
```

- **Stock is checked twice.** The pay step compares the cart with our stored stock,
  without a call. That copy can be seconds old, so the shop's own answer decides after
  payment: we create the order asking the platform to refuse it when stock is short.
- **The label waits for that answer.** Today `order_paid` books it at once. For an order
  from a storefront, `channel_order_created` does, so an oversold order never has a label
  to cancel. API orders do not change.
- **The merchant chooses what an oversale does** (`storefront.on_oversale`):
  - `refund`, the default: the buyer is refunded at once and in full.
  - `ask_merchant`: the app shows the order, and the merchant answers "I have it, try
    again" or "refund". After 2 days without an answer we refund. Time only starts that
    step; the state under the order's lock decides, so a late answer meets a refund and
    is told so.

  Any missing line counts for the whole order in v1. Deferred: sending a part, or a
  replacement.
- **We bear what an oversale costs** (reason `out_of_stock`): the merchant is not paid for
  goods it did not send, our margin is given up and the PSP's fee is ours. It is a row of
  its own in `design-refunds.md` §4: `lost`, which we bear too, leaves the merchant its
  price.
  How often it happens is counted per merchant, so we see when this gets expensive.
- **What the merchant's order says must be true.** The merchant sells to us and we sell to
  the buyer (term 1). So the order in its shop has us as the customer, the merchant's own
  prices, no tax line, our order number, and payment `pending`, as we have not paid it
  yet. A tag names it as ours. It carries no buyer email: the platform would otherwise
  write to our buyer as if the merchant had sold.
- **The guard.** Shopify's page states no idempotency for creating an order. A second one
  moves no money and can be cancelled with its stock put back, so the operation is
  `compensable`: send again, find both by our order number, cancel the extra one. The
  merchant packs by our label, and there is one label.
- **Cancelled or refunded with us** before pickup cancels the order there and puts the
  stock back. Cancelled there by the merchant is a request to cancel with us
  (`design-refunds.md` §7), never a silent change.
- Tracking is written to the order there once the label exists.

## 8. The banner

A small bar in the merchant's shop: "Shopping from Singapore? See prices in SGD with
delivery and duties included", a button, and a close button.

- **Never a redirect and never blocking the page.** Nothing happens without a click, and
  a closed banner stays closed on that device. Crawlers see the shop unchanged, and the
  link is `nofollow`.
- It links to **the same product** in the storefront when that is sellable, else to its
  home page.
- **The country** comes from our own endpoint: it looks the address up in a country
  database on our server, answers "show this link" or "nothing", and stores nothing. So
  it is the same on every platform. Shopify's `localization.country` is the country
  *selected*, not where the visitor is.
- **It cannot hurt the shop**: it loads after the page, and with no answer in a short time
  nothing is shown.
- **The merchant's settings**: on or off, which of our open countries, text, position,
  colours. They are the platform's own settings form, on Shopify a theme app extension.
- One script in strict TypeScript for all platforms. It is an exception to "our pages work
  without JavaScript": it runs on the merchant's page, which works without it.

## 9. The app in the merchant's admin

- **First version: what is ready to sell, and what it would cost abroad.** After
  installing, the merchant sees its products, what each still needs (§4), the full price
  per country, and its storefront's preview. That is useful before any sale is possible,
  so **it is what we list in the app store first**. The listing promises only that.
- Then: the storefront's settings, go live or pause, and orders with their labels.
- Sign-in is the platform's own signed session, so no password of ours is needed. These
  are the first merchant pages, and later the dashboard's.
- **Each request carries that session** (Shopify's docs read 27-Dec-2026). Shopify wants
  its App Bridge script first on every page, and its token (an ID token) lasts a
  minute. So the page the admin opens is an empty shell without any data; a small script
  of ours fetches each page, which the server renders, and sends each form, with a fresh
  token as the bearer. The server checks it on every request. There is no cookie and no
  session of ours, and a request without the token is refused, so another site cannot
  forge one. These pages therefore need JavaScript, an exception (`AGENTS.md`).
- **Their security policy is their own**: only they allow the platform's script, and
  `frame-ancestors` names that shop and `https://admin.shopify.com`, never a wildcard,
  which Shopify's review refuses. Every other page keeps `'none'`.
- **The shell** gets the shop from its own address and uses it for `frame-ancestors`
  alone, once the platform's module took it for a shop's address. Its script calls the
  opening first, then fetches the pages. On every request the shop is the token's, never
  the address's, and a shop that is not connected is told to open the app again. The
  platform's module names its script and the origins that may frame us. The page in view
  is `page` in the shell's own address, so a reload and the browser's Back lead to it.
  The admin adds a session (`id_token`) to the shell's address, good for a minute: a
  server's log of addresses must leave it out.
- **A session that ended** is answered with 401 and the header the platform's module
  names, on which its script asks again with a new one.
- **A form** that did its work leads to a page, whose address says what was done as one of
  a closed set (`Said`), never as text. One we cannot read is a 422: the script shows why
  at the form and keeps what was typed.
- **What the merchant enters** is written under the connection's row lock, then the
  merchant's (`mor.catalog.entering.lock_entry`), and refused once the shop is uninstalled, so nothing is entered while its
  data is deleted. A product's own values keep who changed them last and when; a field
  left empty goes back to the shop's default.
- **The pages**: the products and what each still needs, the SKUs given twice on top, each
  with a link to its products in the shop (`shopify://admin/products/…`); one
  product with its prices per country and its own origin, weight and maker; the
  shop's defaults; its boxes. They use a stylesheet of ours, not Shopify's components.
  What a product needs is told apart by who has to do it, the merchant or we. While a
  shop's prices include tax and its merchant has not said how to read them, each page asks
  that first. A maker is added and never changed; at most 20 boxes, each known by its
  name. Asking for a missing price abroad is a button, under the daily limit (§6).
- **Whose shop it is.** A shop that installs the app becomes a new merchant with KYB
  pending, under the shop's name until KYB gives the legal one. For a merchant we have
  already, staff link the shop's address to it before it installs. Never by email.
- **How we get a token** is a capability of the app (`token_mode`; Shopify's docs read
  26-Dec-2026, Haravan's say nothing of how long its tokens last):
  - `signed_key` (Shopify): our server signs a request with our own key and gets a
    token of an hour for any shop that has the app installed. No secret per shop is kept
    for longer than that. Until the app has public distribution it works only for stores
    of our own organization, and a token lasts a day. We make the key ourselves
    (`python -m mor.shops`), so its private half is only ever in our database, sealed.
    The one key opens what merchants approved in every connected shop, so it is kept as
    below and revoked at Shopify if it leaks.
  - `refresh_token` (Haravan): the merchant's session gives the first token and a
    refresh token, which is replaced on every use.
- **Tokens are secrets**: encrypted (AES-256-GCM) and bound to their row, with a
  numbered key from `.env`, so that a new key can take over; never logged. Prod does
  not start without the key.
- **A token is renewed before it ends**, by a fact scheduled for that moment, so whatever
  else reads the shop only reads the token. Renewing holds the connection's advisory
  lock across the call, and opening the app takes the same one. A lost answer is asked
  again with what we hold, which Shopify allows. Only a refusal ends it:
  `needs_reconnect`, which asks the merchant to open the app.
- **Opening the app asks for a token every time**, in the request itself, as the
  merchant's session ends within a minute. Also while we hold one: the shop may have
  removed the app and installed it again, and what we hold would then be refused. A
  connected shop still opens when the platform gives no answer. Two openings of one shop
  wait for each other (a lock on our app and the shop's address, which linking takes
  too), so a shop never becomes two merchants.
- **A webhook that says "uninstalled" is not believed**: it makes us renew the token, and
  a refusal then means uninstalled. So one that comes late, after the shop installed the
  app again, disconnects nobody. One for a shop we do not know yet is kept and
  matched once it connects.
- **Uninstalled**: the storefront closes and open checkouts can no longer be paid. Paid
  orders run to their end from our own records.
- **What we delete after that.** Shopify sends `shop/redact` 48 hours after an uninstall
  and wants all data of the shop gone within 30 days of it, except what the law makes us
  keep. We delete its products with their texts and variants, the bodies of its
  webhooks, and the suggestions and texts our codes were decided from, though they are
  labelled examples (§4). We keep orders, invoices, the ledger and the codes of SKUs that
  a checkout line names.
- **What the merchant entered in our app** (the default origin and maker, the weight per
  product type, the makers, the boxes) goes with its last shop. It stays while another
  shop of the merchant is not uninstalled or not deleted yet, or while the merchant has
  products made by hand, which use the same defaults. **The maker of goods we sold
  stays**, as we may have to name it years later (merchant contract, term 33). So a
  checkout line of a storefront keeps its `maker_id`, which the product no longer tells.
  A merchant that comes back enters the rest again.
- **The codes of its SKUs.** A code that the shop's products decided goes with them,
  unless a checkout line names it: that one stays, without the decision, and holds no
  longer. An older code of the SKU does not hold again either. A code set for a SKU by
  itself is not the shop's and stays, and a SKU that a product of another shop carries
  gets that product's code.
- **What stays of the shop** is that it was here: its connection with every change, the
  counts of its comparisons, and each webhook's topic and delivery id. None of it tells
  what the shop sold.
- **How it is deleted.** The webhook becomes a `shop_redaction` row with its fact. It names
  our app and the shop's address, as a shop that never connected asks too.
  - The shop is uninstalled: all goes in one transaction (`mor.shops.forgetting`), under
    the connection's row lock, then the merchant's, which whoever connects the shop
    again or writes something of it takes too.
  - We think it connected, or waiting for its merchant: it is doubted first (above).
    Refused, the shop is uninstalled, and that change comes with a fact which runs the
    same step, so whichever commits second sees both (`design-messaging.md` §7). Granted,
    the shop has our app: the redaction ends without deleting, so an old one cannot act
    on a later uninstall. With no token left to ask with, the shop counts as uninstalled:
    it asked, and one that has our app is read anew when its merchant opens it.
  - **A token asked for before the shop asked proves nothing**, as it may be from before
    the app was removed. Whoever asks for one counts the shop's redactions first, and
    looks again under the lock. If one came meanwhile, a shop we hold for uninstalled, or
    do not know, is not connected (503, and opening again asks again). For another the
    token is kept, since the one before it may be used up, and the redaction stays open
    for its own doubt to settle.
  - The append-only tables let a row go only while its shop is uninstalled and has a
    redaction not ended. The database checks that by itself, with no switch to set.
  - A shop that never connected left only the bodies of its webhooks: those go, under
    our app's row lock, which its first connection takes too.
  - What comes later brings nothing back. A read or a comparison under way when the shop
    is deleted ends without writing, and a late webhook loses its body as it is read.
- **The two webhooks about customers** (`customers/data_request`, `customers/redact`) may
  carry an email address and a phone number. We hold no data of the shop's customers, so
  one is checked, answered with 200, and kept as its topic and delivery id without its
  body. A wrong signature on any of the three is answered with 401.

## 10. Testing

The fake shop runs under `/_fake/shop/`: products, stock, orders, signed webhooks, and
expiring tokens in every `token_mode`, one flavour where only the last refresh token
given works. It offers webhooks lost, twice, late and badly signed; order creation that
times out after doing the work; every guard; stock sold by the shop itself between our
check and our order.

The fuzzers' invariants, after draining with faults off:

- a shop that has the app is connected, or is once its merchant opens the app; one that
  has not is not;
- our catalog equals the shop's;
- each paid storefront order has exactly one live order in the shop, or none and a full
  refund;
- no label exists for an order the shop refused;
- the shop's stock is never taken twice for one order of ours;
- nothing unsellable was ever in a session;
- after an uninstall, no payment starts;
- nothing is left of a deleted shop but what §9 keeps, and one that asked is deleted
  unless it installed the app since;
- nothing is deleted of a connected shop, and what its merchant entered stays while one
  of its shops does;
- what a merchant enters is refused exactly when its shop is uninstalled;
- whether a shop's prices include tax is what the shop says, once it was compared.

## 11. Order of the work

| Part | What | Visible to a merchant |
|---|---|---|
| A | products, variants, what is sellable, classification per product, boxes | no |
| B | the port, the fake shop, connecting, sync, their fuzzers | no |
| C | the Shopify module and the app's first pages | **the first listing** |
| D | the banner and its country endpoint | with E |
| E | storefront pages, cart, preview | preview |
| F | the order's way back, stock, `out_of_stock`, their fuzzers | selling |
| G | the Haravan module and wrapper | Haravan's listing |

**Beside the refunds and disputes plan**, in a worktree of its own: A to E touch little of
what that plan changes. F builds on cancelling before
pickup, which is built. A listing also
needs a public server and staff sign-in, slices of their own. Payouts, a real PSP and a
real carrier are needed before the first real sale, not before the listing.

## 12. Open

**Decided: we do not wait for Shopify.** A separate shop beside the merchant's own
checkout is taken to be within its terms. The rules a reviewer would name are API Terms
2.3.18 and 2.3.24 and app store rule 1.1.2, so the listing's text and review notes say
plainly that the merchant's checkout is untouched, and that the international shop is
ours and takes its own payments. Creating the order in the shop is a
capability of the connection (`order_back`), so it can be switched off without a
deploy: the merchant then finds the order in our app.

**The app is free.** Our margin is in the buyer's price, so nothing goes through
Shopify's billing.

**Not answered: the home tax on the merchant's sale to us.** Whether it owes any on goods
that leave the country (§4, a shop whose prices include tax). It is asked with the
contract, per merchant country.

**To read in the docs when the part starts:** the exact inventory options of Shopify's
`orderCreate` and its webhook topics; how Haravan installs an app, lets it add a script,
refuses an order without stock, and its app rules; the country database's licence.

**Compliance, not answered:** showing prices before tax to buyers in countries that
require the full price; the information a seller must show before a sale; what we owe as
the publisher of product pages (`research/product-compliance/`); whether the
country lookup from an IP address needs a line in the merchant's privacy notice.

**Deferred by decision:** choosing products and countries, and other prices abroad;
sending part of an oversold order; other languages; the merchant's own domain; being
found in search engines; more templates.

## 13. Rules this applies

House rules: data-oriented records and closed sets, errors as values, one shared design
over per-platform copies. `messaging.md`: outbox, idempotent consumers, no ordering.
`vendors.md`: one module per vendor, offline stand-ins. `storage.md`: decisions under the
row lock. `AGENTS.md`: the duplicate guard decides, never a lookup or a clock; the
vendor's own id guards an inbox; the merchant receives exactly its price.
