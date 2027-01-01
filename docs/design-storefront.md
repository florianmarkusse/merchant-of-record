# The international storefront and the shop platforms

Status: built (Shopify, Magento, BigCommerce, WooCommerce; Haravan deferred). Platform
facts were read in their docs on 26-Dec-2026; §12 lists what was not found there.

## 1. What this is

Most merchants we talk to sell on Shopify or Haravan, and do not consider us if they
have to build something. So a merchant installs our app in its shop, and gets a second,
international shop that we host:

```
merchant's shop (Shopify, Haravan …)            ours
┌───────────────────────────────┐  merchant's  ┌──────────────────────────────┐
│ merchant's own link (menu,    │  own link    │ merchant.bordertabby.com     │
│ announcement bar, social bio) │ ───────────▶ │ (and optional marketplace)   │
│                               │              │ catalog ▸ cart               │
│ products, stock (read-only)   │ ─ read-only ▶│      │                       │
│                               │              │      ▼                       │
│ (untouched: no banner, no     │              │ checkout session ▸ quote ▸   │
│  orders written back)         │              │ payment (exists today)       │
└───────────────────────────────┘              │      │                       │
                                               │      ▼                       │
                                               │ merchant confirms stock ▸    │
                                               │ carrier label in our portal  │
                                               └──────────────────────────────┘
```

The merchant's own checkout is never changed or replaced, and our shop app is strictly
read-only for products and stock. On a platform that allows it, never on Shopify, a merchant
may have its shop keep a copy of each of our orders (`design-in-shop.md` §4), and may put an
extension of ours in its shop, whose cart then sends buyers abroad to our checkout (§2
there). A visitor who stays in the merchant's shop buys there as before. One who follows
the merchant's link to our international shop (or finds the brand on our optional
multi-merchant marketplace) buys from us, in our shop, by our terms.

It comes next to the other ways in, and all end in the same checkout session:

| Way in | For | Catalog | State |
|---|---|---|---|
| API | merchants with their own site | none, lines per session | built |
| Payment links | social selling | none, or saved products | not built |
| **Storefront** | merchants on a shop platform | synced from the platform | this document |
| The merchant's own shop | the same, where the platform allows it | the same | `design-in-shop.md` §2 (WooCommerce, Magento) |

## 2. What is shared and what is per platform

| Shared, once | Per platform |
|---|---|
| products, variants, stock, what is sellable (§4) | reading a product or the whole catalog |
| the sync's inbox, order of events and full comparison (§5) | webhook signature and decoding |
| storefront, cart, checkout (§6) | nothing |
| merchant order confirmation and oversales (§7) | nothing |
| sharing links and setup guides (§8) | nothing |
| connection, settings, uninstall (§9) | sign-in and token refresh |

A platform is a **port** like a carrier or PSP (`design-architecture.md` §6): plain
functions over frozen records, one registry that matches on `ShopPlatform`, differences
as capability data on our app there (`shop_app`: one per platform and environment, as a
carrier account, and one per merchant while Shopify's is not published, §12), and a fake platform over HTTP that offers every mode. The code is `src/mor/shops/` (port, registry, one module per platform) and
`src/mor/catalog/`; the storefront's pages are in `src/mor/web/`. No theme extension
package is needed.

## 3. Records

```
shop_app            id, platform, kind, name, address, how it gets tokens, client id,
                    client secret and signing key (encrypted)
shop_connection     id, app_id, merchant_id, shop_domain, state, the tokens in force
                    (encrypted), their number and when they end, connected_at,
                    forgotten_at (when its data was deleted; empty once it connects),
                    prices_include_tax (empty: not read yet) and tax_setting_number,
                    one more with each change of it; the shop's logo and color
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
                    news of the stock of an item no variant we know is counted by
product             id (its shop_product's, if a shop has it), merchant_id,
                    connection_id (empty for one made by hand), state (active, inactive,
                    removed), product_type, material, options, images, and its own
                    origin_country, weight_g and maker_id, with who changed those last
                    and when
product_text        product_id, language, title, description
variant             id, product_id, platform_variant_id, position, option values,
                    merchant_sku, price_minor, currency, weight_g, origin_country,
                    merchant_hs_code, stock_pool_id
stock_pool          id, connection_id (empty for goods made by hand), platform_item_id
                    (what the shop counts), quantity (empty: the shop does not count it);
                    each variant draws on one, and several may on the same, of one
                    product or of several (§7); counted_to: up to which copy of our
                    orders that count sees
                    UNIQUE (connection_id, platform_item_id)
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
storefront          id, merchant_id UNIQUE, slug UNIQUE, state, the preview link's token,
                    marketplace_listed (whether its sellable catalog may also appear on
                    our shared marketplace; default off), example (ours, below)
storefront_slug     slug UNIQUE, storefront_id, live_at: the one in force, and each it
                    was live under
storefront_change   storefront_id, number, state, who and when; append-only
merchant_box_set    merchant_id, number: the boxes whole, the newest in force
merchant_box        box_set_id, position, name, outside size, own weight, most goods
                    weight
cart, cart_line     storefront_id, a digest of its token, the newest session made from
                    it, when it changed last; variant_id, quantity
shop_variant        id, connection_id, platform_variant_id: the id a variant has whenever
                    its shop has it
storefront_quantity id, connection_id, variant_id (empty: each variant without a number of
                    its own), number, quantity (empty: none from now), who and when;
                    append-only, the newest in force (§7)
stock_taking        attempt_id, variant_id, number, quantity, and what it was taken from,
                    quantity_id or stock_pool_id, and how many there were; append-only
order_confirmation  order_id UNIQUE, state, expires_at (2 days from payment), who decided
                    and when; no row for an order that waits for nobody
stock_hold          order_id, variant_id, stock_pool_id, held_at, who released it and when:
                    what the merchant said it does not have (§7)
shop_order_setting  connection_id, number, copies: whether the shop gets copies of our
                    orders, the newest in force; append-only
order_copy          order_id, connection_id UNIQUE together, state, whether it takes
                    stock, the shop's own order; its lines and its requests to the shop
                    beside it (`design-in-shop.md` §4)
shop_extension_change  connection_id, number, selling, who and when: each key made for our
                    extension there or taken away; append-only. The key is on the
                    connection
shop_checkout       connection_id and request_id together, session_id: what the extension
                    asked, for good (`design-in-shop.md` §2)
```

- **`Product` is the one `design-merchant-surfaces.md` §3 names**, so payment links use
  it too. A synced product belongs to the platform: our pages never edit what comes
  from there, only add what the platform lacks.
- **Built so far**: `shop_app` to `shop_stock_unmatched` and `catalog_run` (`mor.shops`),
  `product` to `product_classification`, the boxes, `shop_variant`, `storefront_quantity`,
  `stock_taking` and `stock_hold` (`mor.catalog`), `order_confirmation` (`mor.orders`),
  the order copies (`mor.order_copies`), the extension's two (`mor.extension`).
- **A sold line stays a snapshot** (`checkout_session_line`). No sync changes an order. It
  names its variant for what a payment takes (§7), without a foreign key, as the variant
  may go. A variant its shop took away and brings back has the id it had.

```
connection:         connected ⇄ needs_reconnect ─▶ uninstalled ─▶ connected (installed again)
storefront:         preview ─▶ live ⇄ paused; each ─▶ closed (its last shop uninstalled)
                    closed ─▶ preview (installed again)
order_confirmation: awaiting_merchant ─▶ confirmed ─▶ book the label
                                     ├─▶ out_of_stock ─▶ refund in full
                                     ├─▶ timed_out (2 days) ─▶ refund in full
                                     └─▶ cancelled (by buyer or merchant, before that)
```

## 4. What is sellable

A synced variant is shown to buyers only when we can sell and ship it. Until then the
merchant sees which of these is missing:

1. the merchant is approved (KYB) and has a ship-from address;
2. the category is one we offer (apparel only today);
3. weight and country of origin are known, and one of the merchant's boxes takes it;
4. **we have classified it** (`design-shipments.md` §4);
5. it has a `merchant_sku`, which no other goods of the merchant's carry, and option
   values that no other variant of its product has;
6. the maker's name and address are known (merchant contract, term 33);
7. its merchant said how to read its price, where the shop's prices include tax (below);
8. its shop still has our app, and it is active there and in stock (§7: what is left
   beside what our buyers took). A variant whose
   stock the shop does not count is in stock. One that the shop goes on selling at zero
   is not: that is often a pre-order, which we do not ship abroad.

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
  the variant lacks. Twice means by more than one of the merchant's products, inactive ones
  too, whose variants with it do not all draw on one stock pool. Variants of one product
  may share a SKU: the code is set per product, and an order's line names the options
  chosen.
- **One good in several listings is sold in each.** A shop may list one physical good as
  several products (Magento, §12). Its one stock pool says that it is one good, so its SKU
  names no other and is not given twice. Each listing has its own title, price and
  category. The SKU has a code only while all these products were classified with the same
  one: otherwise it has none, and the staff page lists it with each product's code. A
  listing that joins later therefore stops the good's sale until it is classified too.
- **A choice given twice is stored too, and neither variant is sold.** Two variants of a
  product may have the same option values, on any platform, as where one stands for any
  size and another for "M" (WooCommerce, §12). A buyer could not tell them apart, and
  they may differ in price and stock, so we do not choose. It is worked out from the
  catalog, never stored, and shown at each such variant. The product's other choices
  sell on.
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
  explain themselves as before. A SKU that other goods carry too gets none, as the
  code would hold for those as well.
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
- **A stock pool of several products** is counted by each one's read. News of its stock
  reads them all, so an older answer that lands last is followed by a newer one. A listing
  that did not draw on the pool before is not found by that news, so where its count
  differs from the one we hold, that one stays and the product is read again. What we
  read last of a product does not say how its pools are counted now, as another product's
  read may have changed that: a read and a comparison look at the counts we hold too.
- **The guard** is the platform's delivery id, which `shop_inbox` is unique on, and not
  on the body's hash as the other inboxes are: a shop uninstalled twice may send the
  same bytes, and the second must count. Where none is documented (Haravan), a
  repeated webhook only costs one more read, so nothing depends on it.
- **A change of stock alone** brings `inventory_levels/update` and, about 6 seconds
  later, `products/update` too (seen on a store, 27-Dec-2026). We take both: the first is
  sooner, and nothing says that the second always comes.
- **A stock webhook names only an item**, what the shop counts, and not
  the variant (Shopify's `inventory_levels/update`). So a stock pool keeps its item's id,
  and the news finds the products to read through the variants that draw on it.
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
merchant types in as little as possible.

- **Name and support email are the merchant's** `display_name` and `support_email`, which
  checkout and the order pages show too, so there is one of each. The name is the shop's,
  read as it installs our app. The merchant may change it until we approve it; after that
  only staff do, also while it is suspended, so nobody is approved and then takes a
  brand's name.
- **Staff approve a merchant** on its page (`/staff/merchants`), in one step with its
  legal name, the name buyers see and its storefront's address
  (`mor.storefront.approving`), under its row lock. The form is refused if one of them
  changed since it was shown, as the merchant may rename itself meanwhile. `python -m
  mor.merchants kyb` calls the same function and leaves the names as they are.
- **Logo and color** come from the shop where its platform gives them, never as an upload
  to us or an address to paste. Without a logo the name stands there as text.
  - They are read with each comparison (§5), in a step of its own (`mor.shops.branding`),
    so no product waits for a logo. They are kept on the shop's connection, as they are
    the shop's data and go with it (§9). Of a merchant's several shops the first that has
    any gives both.
  - The color is the buttons', unchanged. What stands on it, a button's edge and the links
    are chosen by contrast, light and dark apart, so any color can be read
    (`mor.web.brand_css`). It comes as a stylesheet named after the color
    (`/brand/1d5fd1.css`), as the pages' policy allows no style of their own. A logo has a
    white ground, as most are made for a white page; a white one is not seen there.
  - Shopify has both in its Storefront API alone (`Shop.brand`, docs read 27-Dec-2026),
    which needs `unauthenticated_read_product_listings`. The shop's Admin token carries
    it, and opens that API in the header `Shopify-Storefront-Private-Token`: no second
    token. We ask for it before the app is listed, so that nobody has to approve twice. A
    shop that has not granted it has no brand for us. That API refuses a token no longer
    good in the same way, so a refusal is followed by asking the Admin API what the shop
    granted: only a missing permission clears a logo we have.

Pages: home with the collection, product with its variants, cart, and the terms, returns
and contact pages. The cart's button makes a checkout session **through the same
function as the API**, and the buyer goes on at the existing checkout.

- **Prices come from our stored catalog**, never from the browser.
- **What a price shows.** The buyer picks a country (a link may pre-select one with
  `?country=SG`). The page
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
- **Address.** `{slug}.bordertabby.com`, the pattern being configuration
  (`STOREFRONT_ORIGIN`; `{slug}.localhost` on a laptop), with one
  wildcard certificate. The slug is made from the merchant's name as it installs our app
  (`Linen House`: `linen-house`), or from its shop's address where the name has no Latin
  letters, with a number where it is taken. Until we approve the merchant only the
  preview is there, and staff may change the slug as they approve, so nobody takes
  another brand's name. One that was ever live leads to the one in force and is never given to
  another merchant; one that never was is free again once changed. Names we keep for
  ourselves (`mor.storefront.slugs.RESERVED`) are given to nobody. Whoever finds an
  address taken holds no lock on it, or a new shop looking for a free one could wait
  for a storefront that waits for it. A merchant may use a name of its own domain instead,
  and this one then leads there (`design-in-shop.md` §3).
  A storefront's host serves its pages and our static files alone, and our own host none
  of them (`mor.web.hosts`). No cookie is ever set for the
  parent domain, as every storefront shares it. A browser takes them all for one site, so
  `SameSite` does not keep them apart: each form's origin is checked.
- **The policy** of these pages names the platform's image servers, and the checkout's host
  in `form-action`, as the cart's form is redirected there.
- **Checkout** is on our own host, or at the merchant's own address for it
  (`design-in-shop.md` §3).
- **Search engines.** Every storefront page is `noindex` by default, so it never competes
  with the merchant's own shop. Being found abroad, with `hreflang` between the two
  shops, is a later setting the merchant turns on.
- **Languages.** English first. Product text has a language on its row, our own words are
  a typed table per language, and paths begin with the language and the country the buyer
  picked (`/en/sg/…`) from day one, where a link with `?country=SG` leads too. Without
  one the first page asks where the buyer is, and we do not guess it. So looking
  around needs no cookie.
  Adding a language then changes no address and no table.
- **Preview.** Before approval the merchant sees its storefront through a private link,
  with its real products and no way to pay. It shows every active product and marks those
  that buyers would not see yet, or a new merchant's would be empty. The link's token is
  in each path (`/preview/{token}/…`), so it needs no cookie, and no other site is told
  the address. Its cart shows the estimate, and has no button to check out.
- **Our example storefront** is a merchant of our own with made-up products, in `preview`
  with an open link. Each page says that it is an example, it takes no payment and never
  goes live. The seed makes it outside prod; prod's comes with the deploy slice.
- **Going live** is the merchant's own step, once it is approved. Prod refuses it until
  orders wait for the merchant's confirmation (§7).
- **Paused** starts no new checkout; one that is open can still be paid until it expires.
- **Closed** once the merchant's last shop uninstalled our app: its open checkouts can no
  longer be paid, also after it installs the app again, until it is live again. Whoever
  changes a storefront's state holds the merchant's row lock, and paying takes that
  shared, as for its KYB state.
- **A session from a cart** is made under the cart's row lock and then the merchant's,
  shared. Every write of the merchant's products, codes and boxes, and a shop's leaving,
  takes that lock, so the session holds what may be sold at that moment, and no more than
  our stored stock. One from the merchant's own shop is made by the same function under the
  shop's row lock, and does not ask how the storefront stands. Checkout begins with the
  country the cart was priced for, which the buyer may change. Its prices then hold as those of an API session do.
- **A cart ends** 30 days after its last change, and starts empty once its newest session
  is paid. Its lines name variants without a foreign key: one that the shop took away
  must not wait for a cart. A page only reads; what costs an ask starts from a form:
  putting something in the cart, or a button where the total is not held.
- **Open to a shared marketplace.** Because every merchant's synced products, variants,
  pricing and sellability live in the same tables keyed by `merchant_id`, and checkout
  already runs on one central host, a merchant can later opt into listing its sellable
  catalog on a shared multi-brand BorderTabby marketplace (`storefront.marketplace_listed`)
  with no change to the catalog or sync. Checking out one brand at a time uses the same
  checkout session as today; a multi-merchant cart (one payment splitting into one order
  and shipment per merchant) is a later layer on top of the same single-merchant orders.

## 7. Order confirmation and stock

```
order_paid ─┬─ each line has a number the merchant set ─▶ book the label at once
            └─ else order_confirmation `awaiting_merchant`
                 ├─ merchant confirms ───────────▶ confirmed ──▶ book the label
                 ├─ merchant marks out of stock ─▶ out_of_stock ─▶ refund in full
                 ├─ 2 days without an answer ────▶ timed_out ───▶ refund in full
                 └─ buyer or merchant cancels ───▶ cancelled ───▶ refund in full
```

- **The merchant may set how many our storefront sells**, per variant or one number for
  each variant of the shop. It sets them aside for us, so its orders wait for nobody.
  Where it set none, we sell from the shop's stock and the order waits for its word. An
  order with a line of each kind waits.
- **What we sold is taken off, under a lock, as a buyer pays**, whichever way a variant is
  sold: from the number the merchant set, for good, until it sets another; from the
  shop's stock while the order waits, as the shop's own count falls only once the merchant
  deducts it there. So two of our buyers never pay for the same last one
  (`mor.catalog.quantities`).
  - **A stock pool is one count of the shop's.** Every variant draws on exactly one, and
    any number may draw on the same: one count for a whole product, one per variant, or
    some of its variants on a shared one beside others with their own. The cart and the
    payment add up the lines that draw on one pool. A number the merchant sets stays
    each variant's own, also one set for the whole shop. The pages say which variants
    share a count. The variants may be of several products, where a shop lists one good
    several times: a number set by hand is then still each listing's own. A pool is also
    what says that a SKU on several products names one good (§4).
  - **Against a pool counts** what was taken from it, by a variant that is gone since too,
    and what a variant that draws on it now took while it drew on another. So neither
    deleting a variant nor counting otherwise frees what is still being paid for. Until
    those payments end, one of them may count against both pools, which sells too few
    and never too many. A pool nothing draws on any more stays, and goes with its shop.
  - **The lock**: paying holds the merchant's lock shared, then takes the row locks of
    the pools its variants draw on, in the order of their ids, also for a variant with a
    number. Whoever writes a variant or a number, and a shop
    that leaves, holds the merchant's lock alone, so none of them crosses a payment. A
    line with too few left, or whose variant or shop is gone, refuses the payment
    (`sold_out`), and the page leads back to the cart.
  - **A checkout holds nothing back.** It starts only with enough left, and the payment
    decides.
  - **What is left is never stored**: the number, or the shop's stock, less the takings
    whose payment did not end without money. So a payment that is declined, expires or is
    cancelled gives back what it took by its end alone, and a second capture, which is
    refunded, took nothing either. One that waits for a person still counts, as its money
    may be taken.
  - **A payment its buyer leaves open ends after 30 minutes** (`design-payments.md` §4),
    so nobody keeps the last one by walking away.
  - **A taking of the shop's stock ends with the waiting**: confirmed, the merchant takes
    it off in its shop; refunded, it was never sold. Where the shop takes it off itself,
    for its copy of the order, it ends once we read that count (`design-in-shop.md` §4). Between the word and the shop's own
    count we may offer one too many, whose order waits for the merchant too.
- **Which number holds.** A variant's own goes before the shop's, and a number before the
  shop's stock, which then does not matter for that variant. Taking a number back (an
  empty one) leaves it to what holds beneath. A product made by hand has no number and
  sells from its stock.
- **A new number means so many more from now.** What is paid for, or being paid, belongs
  to the number before it. So the form says what was taken when it was shown
  (`shown_quantity`), and is refused if that changed since: the merchant counts again.
  The page reads that first and the rest after it (`shop_counts`), so a payment between
  the two is either shown or refuses the form. Its fields start empty, as the number in
  force sent again would mean so many more, and a number is taken back by a button of its
  own, never by an empty field.
- **A number the merchant set is its promise.** If it cannot send after all (sold
  elsewhere, damaged), it cancels before pickup as for any order, and bears that as there:
  its price and our fees (`design-refunds.md` §4, §7). No reason of its own is needed.
- **We write no orders back into Shopify.** Its API Terms 2.3.18 and
  App Store rule 1.1.2 prohibit registering transactions through the Shopify API in
  connection with an offsite checkout. Keeping our app there strictly read-only avoids
  that rule entirely, and merchants already come to our portal for carrier labels and
  payouts. Where a platform allows it, the shop may keep a copy (`design-in-shop.md` §4).
- **Without a number, stock is checked at payment, then confirmed by the merchant.** The
  pay step makes no remote call. Our copy of the shop's stock can be seconds old and we do
  not reserve stock in the shop, so the merchant confirms before we book the label.
- **The label waits for confirmation.** `order_create` writes the `order_confirmation`
  with the order, when its payment took anything from the shop's stock. Both `order_paid`
  and `order_confirmation_confirmed` run `shipment_create`, which under the order's lock
  makes nothing while it waits or if it will not be sent. Where the merchant chose so, its
  shop taking the goods for its copy of the order confirms it (`design-in-shop.md` §4). So an oversold order never has a
  label to cancel. API orders have no such row and wait for nobody.
- **How the merchant confirms.** On the Orders page of our app (`mor.web.shop_orders`),
  which shows the items, SKUs, what it is paid and the deadline. Under the merchant's lock
  and then the order's it says either:
  - **"Confirm stock & get label"**: `confirmed`, and the label is booked. The page
    reminds it to take the units off in its own shop, unless that shop does it itself.
  - **"Out of stock: refund buyer"**: `out_of_stock`, and the buyer is refunded in full.
- **Getting the label** is a download that our script starts in the frame the admin puts
  us in. Shopify's frame has no `sandbox` attribute, and its page no such policy, so a
  browser on a computer allows it (done with Chrome on a store, 28-Dec-2026). Shopify's mobile app is
  reported to ignore one made by a script (`shopify-app-bridge` issue 191, open since
  2023).
- **What it does not have is not sold on** (`stock_hold`). Its shop's stock said that it was
  there, so the next buyer would pay for the same missing one. The pool of each variant the
  order took from the stock is held back, and with it every variant that draws on it,
  until the shop's count of it changes other than by a copy of our orders, a variant draws on it again after none did, or
  the merchant says on the Orders page that it has it after all. A number
  the merchant sets sells whatever is held. The answer is for the whole order, so the
  pools of all its variants without a number are held. The Orders page asks the merchant to correct its
  stock, and staff see on the merchant's page how many are held, to follow up. The email
  about it comes with the notify slice.
- **2-day safety net.** `order_confirmation_due` fires 2 days after payment. Time only
  starts that step; the state under the order's lock decides, so a late confirmation meets a
  refund and is told so. Nothing is held back then: we do not know that it is missing.
- **The merchant bears an order it does not send**, whether it says out of stock, does not
  answer or its buyer cancels: its price and our fees, as for any order cancelled before
  pickup (`design-refunds.md` §4). We bear only what is our fault or our carrier's. The
  reason `out_of_stock`, for a refusal and for silence, is there to count them per merchant
  (`/staff/merchants`).
- **Cancelling an order that waits.** `mor.orders.confirming.cancel_order` is the one way
  in for the buyer's page, the merchant's API and our app. Under the order's lock, one that
  waits becomes `cancelled` and is refunded in the same transaction; it has no shipment, so
  no `shipment_cancellation`. Any other goes on to its shipment (`design-refunds.md` §7).
  Pages and the API show both as the order's one cancellation.
- **Nothing else refunds an order that was not confirmed** (`not_confirmed`), so a refunded
  order never gets a label. A dispute holds its refund up as any other, and its end asks
  again (`design-disputes.md` §2).
- **In prod no storefront goes live yet** (`no_emails`): without the notify slice's email a
  merchant hears of an order only by opening our app, and bears our fees for each it misses.
- **We push merchants to our own app, not the shop's.** A number set with us makes orders
  wait for nobody, so the Orders page offers it.

## 8. Sharing the storefront

We inject no banner, popup or theme extension into a Shopify shop, and elsewhere only what
the merchant installs itself (`design-in-shop.md` §2): Shopify's App
Store rule 1.1.2 and Merchant Terms restrict diverting shoppers off a Shopify storefront
to an external checkout.

Instead, our app and portal give each merchant a **"Share your international store"**
page with:

- its storefront address (`{slug}.bordertabby.com`), and per-product links (optionally
  with `?country=…` for country-targeted ads);
- the same address with each country we sell into, and a link per product that is ready
  to sell;
- ready-to-copy wording and short steps for placing the link itself in:
  - Shopify's built-in **Announcement Bar** and **Header / Footer menus**;
  - **Instagram / TikTok bio**, Stories, Linktree and international ads.

Until the storefront is live the page says that its links do not open for buyers yet.
Shopify's steps are its help center's (read 27-Dec-2026).

This requires zero theme code, keeps the Shopify app strictly read-only, and works
identically across Shopify, Haravan and social-only merchants.

## 9. The app in the merchant's admin

- **First version: what is ready to sell, and what it would cost abroad.** After
  installing, the merchant sees its products, what each still needs (§4), the full price
  per country, and its storefront's preview. That is useful before any sale is possible,
  so **it is what we list in the app store first**, once we publish (§12). The listing
  promises only that.
- Beside it, built: the storefront's settings (including marketplace opt-in), go live or
  pause, and the share guide (§8). Why a storefront cannot go live is one function
  (`mor.storefront.settings.live_blocker`), for the page and the step alike.
- And its orders: those that wait for its word, and the others with their labels; and,
  where its platform takes them, whether they are in its shop too (`design-in-shop.md` §4).
  And, where there is an extension of ours for its platform, the key that lets its shop
  sell (§2 there).
- Sign-in is the platform's own signed session, so no password of ours is needed. These
  are the first merchant pages, and later the dashboard's.
- **Each request carries that session** (Shopify's docs read 27-Dec-2026). Shopify wants
  its App Bridge script first on every page, and its token (an ID token) lasts a
  minute. So the page the admin opens is an empty shell without any data; a small script
  of ours fetches each page, which the server renders, and sends each form, with a fresh
  token as the bearer. The server checks it on every request. There is no cookie and no
  session of ours, and a request without the token is refused, so another site cannot
  forge one. These pages therefore need JavaScript, an exception (`AGENTS.md`).
- **The same pages without it**, for a merchant that signs in to us, are under
  `/merchant/…` (`design-sign-in.md` §5). What only one platform has (steps in Shopify's
  admin, a logo we read, a link that opens in its admin) shows only where it is true.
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
  with a link to its products in the shop (`shopify://admin/products/…`); its
  orders, those that wait on top, with their labels (`mor.web.shop_orders`, §7); one
  product with its prices per country and its own origin, weight and maker; the
  shop's defaults; its boxes; how many we sell of each variant, with what is left, bought
  and being paid for now (`mor.web.shop_quantities`, §7); its storefront
  (`mor.web.shop_storefront`); sharing it.
  They use a stylesheet of ours, not Shopify's components.
  What a product needs is told apart by who has to do it, the merchant or we. While a
  shop's prices include tax and its merchant has not said how to read them, each page asks
  that first. A maker is added and never changed; at most 20 boxes, each known by its
  name. Asking for a missing price abroad is a button, under the daily limit (§6).
- **Whose shop it is.** A shop that installs the app becomes a new merchant with KYB
  pending, under the shop's name until KYB gives the legal one. For a merchant we have
  already, staff link the shop's address to it before it installs. Never by email.
- **How we get a token** is a capability of the app (`token_mode`; Shopify's docs read
  26-Dec-2026 and 29-Dec-2026, Haravan's say nothing of how long its tokens last):
  - `signed_key` (Shopify, public apps or stores in our own organization): our server
    signs a request with our own key and gets a token of an hour for any shop that has
    the app installed. No secret per shop is kept for longer than that. Until the app
    has public distribution it works only for stores of our own organization, and a token
    lasts a day. We make the key ourselves (`python -m mor.shops`), so its private half
    is only ever in our database, sealed. The one key opens what merchants approved in
    every connected shop, so it is kept as below and revoked at Shopify if it leaks.
  - `refresh_token` (Shopify custom apps, and Haravan): the merchant's session gives the
    first expiring offline token (`expiring=1` at Shopify, required for custom apps
    created from 01-Dec-2026: 1 hour access token, 90-day refresh token), which is
    renewed by `grant_type=refresh_token` and replaced on every use. At Shopify the
    previous refresh token stays usable until the new one is used, so a lost answer is
    retried with what we hold; an uninstall, expiry or replaced token returns 401
    `invalid_grant`. An expired or invalid ID token during token exchange returns 400
    `invalid_subject_token`, answered to the browser with 401 and the platform's retry
    header so App Bridge fetches a fresh one.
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
  orders run to their end from our own records. The numbers it set for our storefront (§7)
  stay, and nothing sells by them until the merchant goes live again.
- **What we delete after that.** Shopify sends `shop/redact` 48 hours after an uninstall
  and wants all data of the shop gone within 30 days of it, except what the law makes us
  keep. We delete its products with their texts and variants, the bodies of its
  webhooks, the numbers it set for our storefront with the ids its variants had (§7), and
  the suggestions and texts our codes were decided from, though they are
  labelled examples (§4). We keep orders with what each took, invoices, the ledger and the codes of SKUs that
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

The fake shop runs under `/_fake/shop/`: products, stock, signed webhooks, and
expiring tokens in every `token_mode`, one flavour where only the last refresh token
given works. It offers webhooks lost, twice, late and badly signed, and stock sold by the
shop itself before or after our checkout.

The fuzzers' invariants, after draining with faults off:

- a shop that has the app is connected, or is once its merchant opens the app; one that
  has not is not;
- our catalog equals the shop's;
- we never sold more of a variant than the merchant set, or than its shop had for us: as
  each payment took its goods, there was enough beside those that still count, by the same
  number or from the same stock pool, whichever product of the shop's lists it;
- the SKU of one good in several listings has a code exactly when all of them were
  classified with the same one;
- a payment is refused as sold out only when something is, and a merchant's number only
  when what it was shown changed;
- no payment waits for its buyer past its time;
- each paid storefront order that waits is confirmed with a label, or refunded in full
  (`out_of_stock`, `timed_out` or `cancelled`);
- no label exists for an order that waits and was not confirmed, or was refunded;
- a late confirmation after timeout or buyer cancellation never books a label;
- an order is decided once and for good, and whoever comes later is told how;
- an order that is not sent is refunded once, whole, unless a dispute has its money;
- what the merchant said it does not have is held back until its shop's count changes or
  it says that it has it, and is not sold meanwhile without a number;
- nothing unsellable was ever in a session;
- after an uninstall, no payment starts;
- nothing is left of a deleted shop but what §9 keeps, and one that asked is deleted
  unless it installed the app since;
- nothing is deleted of a connected shop, and what its merchant entered stays while one
  of its shops does;
- what a merchant enters is refused exactly when its shop is uninstalled;
- whether a shop's prices include tax, and how it looks, is what the shop says, once it
  was compared.

## 11. Order of the work

| Part | What | Visible to a merchant |
|---|---|---|
| A | products, variants, what is sellable, classification per product, boxes | no |
| B | the port, the fake shop, connecting, sync, their fuzzers | no |
| C | the Shopify module and the app's first pages | the app, not published yet (§12) |
| D | storefront pages, cart, preview, share guide | preview |
| E | merchant order confirmation, `out_of_stock`, 2-day timeout, cancelling before confirmation, their fuzzers | selling |
| F | the Haravan module | Haravan's listing |

**Beside the refunds and disputes plan**, in a worktree of its own: A to D touch little of
what that plan changes. E builds on cancelling before
pickup, which is built. A listing also
needs a public server and staff sign-in, slices of their own. Payouts, a real PSP and a
real carrier are needed before the first real sale, not before the listing.

## 12. Open

**Decided: keep the Shopify app strictly read-only — no `order_back` and no injected
banner.** Shopify's API Terms 2.3.18, App Store rule 1.1.2 and Merchant Terms prohibit
bypassing Shopify Checkout or registering offsite-checkout transactions through the API.
So we write no orders back into Shopify and inject no theme banner; our app only reads
products, inventory and the shop's brand (`read_products`, `read_inventory`,
`read_locales`, `unauthenticated_read_product_listings`), merchants
place their own links (§8), and they confirm orders and download carrier labels in our
portal (§7). The listing's review notes disclose the separate international shop plainly.

**Decided: our own storefront, not a sale inside the merchant's Shopify checkout.** Global-e
and Reach are the seller inside a merchant's own store, but the ways in are closed to us for
now. Shopify takes no new payment apps until 01-Mar-2027, and then by invitation. A second
entity in a store must be of the store's own organization, and each must have Shopify
Payments, which most Southeast Asian countries lack. With our entity in place of the
merchant's we would be the seller of its home sales too. A separate Shopify store that we own
is neither allowed nor forbidden in what we read: ask Shopify first. Sources, the question to
ask and when to look again: `research/shopify-merchant-of-record.md`.

**Shopify API Terms 2.3.24 (AI/ML training).** Shopify prohibits using API / Merchant Data
to train or fine-tune ML/AI models without Shopify's written consent or the specific
merchant's consent. Before automated HS-code classification (§4) trains or fine-tunes on
synced Shopify product text, capture explicit merchant consent (or keep training off
Shopify-synced text).

**Decided: the Shopify app is not published for now.** The first merchants (3 to 10) each get
a custom app of their own, which Shopify does not review and which installs only in that
merchant's store or its Plus organization. An unlisted app would still be reviewed. We find
these merchants ourselves. Shopify points to public distribution for many merchants, so this
is for a pilot, not a way around the review.

- A custom app cannot become a public one: later each merchant installs the public app anew.
- The API Terms are read as holding for a custom app too, 2.3.18 and 2.3.24 included.
- **Custom apps use `refresh_token`** (token exchange with expiring offline tokens, §9):
  `signed_key` opens only our own organization's stores until the app has public
  distribution. `python -m mor.shops add-shopify` defaults to `refresh_token` (no signing
  key) and prints our addresses and `EGRESS_IPS` (for Shopify's IP allowlist in Dev
  Dashboard Network policies, required before installing a custom app outside our
  organization).
- **We publish** once there are real sales, and Shopify has answered whether the model is
  allowed (`research/shopify-merchant-of-record.md` §8). If it says no, merchants upload their
  catalog as a CSV, which needs no app.

**To build when we publish: the merchant's consent in the app.** API Terms 2.3.24 also
forbids reproducing a substantial part of a shop's catalog, or taking its purchases through a
checkout it did not authorize, without Shopify's written consent or the merchant's. Our
storefront does both. In the pilot the merchant agrees in its contract, before it gets the app
(`merchant-contract.md`, 44). In the published app it agrees to the copying when it first opens
the app, before the first sync, and to the contract with the sale before it goes live. Who
agreed, when and to which text is kept per merchant and shop, for every platform alike.

**The app is free.** Our margin is in the buyer's price, so nothing goes through
Shopify's billing.

**Not answered: the home tax on the merchant's sale to us.** Whether it owes any on goods
that leave the country (§4, a shop whose prices include tax). It is asked with the
contract, per merchant country.

**Decided: Magento (Adobe Commerce / Magento 2) uses read-only REST V1 over OAuth 1.0a
(`HMAC-SHA256`), with hourly polling and no PHP extension required** (docs read
29-Dec-2026).

- **Authentication (`static_credential`):** merchants create a read-only Integration in
  Magento Admin (`System → Extensions → Integrations`), which yields four non-expiring
  OAuth 1.0a credentials (`consumer_key`, `consumer_secret`, `access_token`,
  `access_token_secret`). Standalone integration Bearer tokens are disabled by default in
  Magento 2.4.4+, so we sign every request with RFC 5849 OAuth 1.0a `HMAC-SHA256`.
  Credentials are sealed per shop on `shop_connection` (`access_ends_at` is null; no
  scheduled renewal). A `401` on any read doubts the connection and probes
  `/rest/V1/store/storeConfigs`; if refused, the connection moves to `uninstalled`.
- **Onboarding & portal:** Magento is self-hosted with no embedded admin iframe
  (`admin_frame` returns `None`). Staff register the app (`python -m mor.shops
  add-magento`) and connect or rotate a merchant's store (`connect-magento`). Its
  merchant's pages are those behind our own sign-in (`design-sign-in.md` §5).
- **Sync (`polling`):** Magento Open Source has no built-in webhooks (Adobe Commerce
  Webhooks and Adobe I/O Events are Adobe Commerce-only). Polling-only apps refuse
  inbound webhooks (`404`) and schedule `catalog_run` hourly (`POLL_INTERVAL = 1 hour`)
  instead of nightly so stock stays fresh.
- **Catalog, stock & tax:** syncs `configurable` parents (resolving attribute option
  labels and `/configurable-products/{sku}/children`, skipping disabled children with
  `status != 1`) and individually visible `simple`
  products (`visibility != 1`), keyed by `entity_id`. One simple product may be both, and an
  option of several configurables (`catalog_product_super_link` is unique on the pair,
  read 30-Dec-2026). So an option's variant is named by its parent's id and its own
  (`20-21`), and its pool by its own: one good in several listings (§4). Uses
  `/V1/stockItems/{sku}` (when `extension_attributes.stock_item` is omitted, as in product
  lists and configurable children; requires `Magento_Catalog::catalog_inventory`) for
  `manage_stock` (`false` → not counted) and `is_in_stock` (`false` → `0`), and MSI
  salable quantity (`/V1/inventory/stock-resolver/website/{code}`, reading `stock_id`, and
  `/V1/inventory/get-product-salable-quantity/{sku}/{stockId}`) with fallback to legacy
  `stock_item.qty`. Because `/V1/store/storeConfigs` does not expose
  `tax/calculation/price_includes_tax`, Magento reports `prices_include_tax = True` so
  the merchant confirms once (`as_listed` vs `tax_taken_out`) without installing a
  custom Magento module.
- **Self-hosted media CSP:** `shop_connection.media_origin` keeps the store's `https://`
  media origin from `secure_base_media_url`, and storefront responses include connected
  shops' media origins in `img-src`.
- **Marketplace extension (open for later):** unlike Shopify, Magento Open Source has no
  platform rule forbidding offsite checkout or storefront banners, and Adobe Commerce
  Marketplace allows third-party service extensions under its Extension Quality Program
  (EQP) with transparent disclosure. Keeping Step 10 strictly read-only over REST avoids
  maintaining a PHP extension for now; an optional extension (e.g. for real-time webhooks
  or storefront links) can be added later.

**Decided for BigCommerce** (docs read 29-Dec-2026, Orders V2 read 30-Dec-2026). Staff
register the app and connect each shop by store hash and a sealed
[store-level API token](https://docs.bigcommerce.com/developer/docs/overview/api-fundamentals/api-accounts).
Give Products and Information & Settings read-only access for catalog sync; a separate
write token with Orders Modify scope enables `RECORDS_ONLY` order copies (`design-in-shop.md`
§4, §6). Magento and BigCommerce
share the registration, connection and rotation steps, the non-expiring credential
probe and hourly comparison (§2, §5). Each adapter knows how to authenticate its
own reads. BigCommerce uses `X-Auth-Token` at `https://api.bigcommerce.com/stores/{hash}`.
As for Magento, the merchant signs in to us. An embedded app would
need [OAuth installation](https://docs.bigcommerce.com/developer/docs/integrations/apps/guide/auth)
and [signed load and uninstall callbacks](https://docs.bigcommerce.com/developer/docs/integrations/apps/guide/handling-callbacks).
We register no [webhooks](https://docs.bigcommerce.com/developer/docs/integrations/webhooks/event-reference/events).

[Store information](https://docs.bigcommerce.com/developer/api-reference/rest/admin/management/store-information/v2/get-store-information)
gives the currency and weight unit. Read `tax_entered_with_prices` from
[tax settings](https://docs.bigcommerce.com/developer/api-reference/rest/admin/management/tax/tax-settings/get-tax-settings)
for the merchant's decision in §4. Read physical [catalog products](https://docs.bigcommerce.com/developer/api-reference/rest/admin/catalog/products/get-products)
with their variants and images. Use the store currency and calculated variant price,
falling back to the variant or product price. The Catalog API gives default-location
inventory. With [product tracking](https://docs.bigcommerce.com/developer/api-reference/rest/admin/catalog/products/update-products)
all variants draw on one pool (§7), whose item we name `product-<id>`, as a variant
may have the product's id. Under variant tracking each has its own, and untracked stock
is not counted. Skip disabled variants and keep hidden products,
digital goods and preorders off the storefront. The list of products and a product alone
give the same pictures in different orders (seen on a real store on 01-Jan-2027), so we
order them: the thumbnail, then `sort_order`, then id.

**Decided for WooCommerce** ([docs](https://woocommerce.github.io/woocommerce-rest-api-docs/)
and the source of 11.4.2 read 29-Dec-2026, tried on a real one with made-up goods on
30-Dec-2026). It is self-hosted, so it shares Magento's and BigCommerce's steps:
`static_credential`, hourly `polling`, staff who register and connect (`add-woocommerce`,
`connect-woocommerce`), and no page in the shop's admin.

- **The key** is a Read key made under a shop manager's account (WooCommerce → Settings →
  Advanced → REST API), as only that role may read the settings. It goes as HTTP Basic over
  HTTPS and never in the address, where logs would keep it. A server that drops the
  `Authorization` header refuses a good key with `woocommerce_rest_cannot_view`.
  `/wc-auth/v1/authorize` lets a merchant approve us by itself: for the merchant portal.
- **Refused** is only a 401 or 403 whose `code` starts with `woocommerce_rest_`. A
  firewall's own 403 is an answer we cannot read, tried again, so it closes no storefront.
  A product is gone only by `woocommerce_rest_product_invalid_id`.
- **A Read key cannot register webhooks**, hence the polling.
- **Settings** come from `system_status`, asked for by field, since the whole of it makes
  the shop call other sites: language, currency, country, and whether prices include tax,
  which is already "no" where taxes are off. The weight unit is a setting of its own.
- **Products**: `simple` and `variable` ones. Sets of others and what another site sells are
  left out. One is active when it is published, not hidden, without a password and not
  virtual. What has no price is no variant, as the shop does not sell it either.
- **Pools**: a variation counts its own stock, its product's (`manage_stock` is
  `"parent"`), or none. Ids are unique in a whole shop, so the one that counts names the
  pool. Its `stock_status` goes before its count: out of stock and on backorder are 0.
- **"Any" variations.** An attribute that a variation leaves out stands for each of the
  product's options. It becomes one variant per choice, all on that variation's pool and
  under its id with the choices (`19&Size=M`), so the buyer picks a size and the order
  names it. One that names an option its product has no more is left out, as in the shop. A
  product of over 1,000 choices is not read.
- **What two calls say of an attribute differs**: its `slug`, and `&amp;` in the name of a
  term. So it is matched by its number, or its name where it is the product's own.
- **SKU, weight, origin and HS code** of a variation are its product's where it has none.
  The HS code there has 6 to 14 digits, of which we keep 10 as a hint.
- **Not for now**: a shop in a subfolder (`shop_domain` has no path), pictures on another
  host than the shop's, which are left out, and a language of three letters.

**To verify on real stores** (found while reading docs/source, tried nowhere yet):
- **Shopify**: `refresh_token` mode against a custom-distribution app in a store outside the
  BorderTabby Partner organization (the owner makes both, as an app's distribution cannot be
  changed later; `bordertabby-dev` keeps `signed_key`), a price abroad, a product with more
  than 25 variants, and `shop/redact` 48 hours after an uninstall.
- **BigCommerce**: the `weight_units` of a store not set to kilograms (one that is
  connects, and its weights are right).

**To read in the docs when the part starts:** how Haravan
installs an app and exposes products, inventory and webhooks.

**Compliance, not answered:** showing prices before tax to buyers in countries that
require the full price; the information a seller must show before a sale; what we owe as
the publisher of product pages (`research/product-compliance/`).

**Deferred by decision:** multi-merchant marketplace browse pages and a multi-merchant
cart (one payment splitting into one order and shipment per merchant); optional
`write_inventory` (`inventoryAdjustQuantities`) stock decrement if merchants ask for it;
CSV catalog import for merchants
without a connected shop; choosing products and countries, and other prices abroad;
sending part of an oversold order; other languages; being
found in search engines; more templates.

## 13. Rules this applies

House rules: data-oriented records and closed sets, errors as values, one shared design
over per-platform copies. `messaging.md`: outbox, idempotent consumers, no ordering.
`vendors.md`: one module per vendor, offline stand-ins. `storage.md`: decisions under the
row lock. `AGENTS.md`: the duplicate guard decides, never a lookup or a clock; the
vendor's own id guards an inbox; the merchant receives exactly its price.
