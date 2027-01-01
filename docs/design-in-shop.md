# Selling inside the merchant's own shop

Status: built (order copies, merchant's own address, extension protocol, WooCommerce and
Magento PHP extensions, and BigCommerce Orders V2 REST order copies; revised with the
owner's answers of 30-Dec-2026). It adds to `design-storefront.md` (S).

Decided with the owner: Haravan comes last; paid orders are written back to the shop, and
stay on our platform too; the storefront we host stays; what varies is a small adapter on
one engine. The shop's coupons and gift cards are put off. A copied order has the delivery
address, and the buyer's emails come from us. Whether an order waits for the merchant's
word is the merchant's setting, where its platform can take the stock.

## 1. One engine, six choices

A merchant's setup is six choices, each with one engine and a closed set of values. No
engine asks which platform it is on: it reads what the platform can do.

| Choice | Values | Engine | Adapter |
|---|---|---|---|
| Where products come from | a platform, later CSV | sync (S §5, built) | read a product, a page |
| Where the buyer looks | `hosted`, `in_shop`, `api` | one way into a checkout (§2) | a thin extension |
| Which address | ours, the merchant's own | one table of hosts (§3) | none |
| Where the order is also kept | `ours_alone`, `in_shop_too` | order copies (§4) | create, cancel an order |
| What such a copy does to stock | `takes_stock`, `records_only` | takings (S §7) | none, a fact of the platform |
| When the label is booked | `once_confirmed`, `once_taken` | order confirmation (S §7) | none |

They are independent: a merchant may use the hosted storefront at its own address and
have its orders copied, or sell inside its shop and have the hosted one too. Pausing the
hosted one, or never opening it, changes nothing in the shop.

| | hosted | in the shop | order copies |
|---|---|---|---|
| WooCommerce | yes | extension | by the extension |
| Magento | yes | extension | by the extension |
| BigCommerce | yes | held off (§6) | REST (`RECORDS_ONLY`, `COMPENSABLE`) |
| Shopify | yes | **never**: its terms (S §12) | **never**: the same |
| Haravan | yes | not known | not known |

What a platform allows is one record per platform, matched in `mor.shops.registry`. A
setting outside it is refused there, so no page or handler can switch on for Shopify what
its terms forbid.

## 2. One way into a checkout

The storefront's cart, the API and the extension end in the same function that makes a
session (`create_session`), and the storefront and the extension, which sell from our
catalog, share the one before it too (`mor.storefront.selling.sell`). The extension is a client of ours, with one protocol for every platform:

```
buyer's browser        the shop, our extension              ours
  │  cart: buy from ───▶ │ signed: variants, quantities, ─▶ │ session, as for a cart,
  │  abroad, to SG       │ country                          │ or why not
  │ ◀── redirect ─────── │ ◀── the checkout's address ───── │
  │  pays at checkout.merchant.com ────────────────────────▶│
```

- **It sends variant ids, quantities and a country, never a price.** We price from our own
  catalog with the storefront's functions, so a changed shop page cannot change what is
  paid. What we may not sell is refused with its reason.
- **The shop's pages keep the shop's own prices**, and the buyer first sees ours at our
  checkout, before it pays. Beside the button to it the cart says so: the price there
  has our fees in it, and shipping, duties and taxes come on top. Decided with the owner
  on 30-Dec-2026; what showing our prices takes is under "Later" below.
- **Server to server and signed**, with a key per connection. Nothing secret is in a page.
  The merchant makes the key on its page "Sell in your shop" (`mor.web.shop_selling`),
  sees it once and pastes it into the extension, in one piece: which shop it is, a point,
  and the secret. A shop that has a key sells; there is no second switch. A new key ends
  the one before at once, and uninstalling our app ends it too.
- **What starts a checkout**: an approved merchant, a key, and goods we may sell to that
  country; in prod no shop yet, as no hosted storefront (`selling_blocker`). An open
  checkout can be paid while the shop has our app, also after its key was taken away.
- **Home buyers never meet us.** If we do not answer, the shop's own checkout goes on for
  them, and a buyer abroad is told to try again.
- **Coupons and gift cards of the shop do not carry over** in the first version, and the
  page says so before the buyer leaves the cart.
- **Checkout is a page at the merchant's address, not a frame.** Its cookies are then the
  page's own, a wallet has one name to register, and it works without JavaScript. It
  names us as the seller, as our own host does.

### The protocol

Two requests, at our own host (`mor.web.extension` has their shape). Each names its shop in
`BorderTabby-Shop` and is signed in `BorderTabby-Signature`: HMAC-SHA256 in lowercase hex,
with the secret, over the method, the path and the body, a line feed after each of the
first two. `extensions/protocol/signed_requests.json` has signed examples for the tests of
an extension in any language. There is no time in a signature: a request heard and sent
again gives nothing but the checkout it gave before.

| Request | Answer |
|---|---|
| `POST /extension/v1/checkouts`: an id, variants with quantities, a country, the cart's address | the checkout and its address, or why not |
| `GET /extension/v1/checkouts/{id}` | `open`, `paid` or `over` |

An extension has to:

- **give each press of the button an id of its own**, and send the same id and the same
  body again when no answer came. We keep each id for good (`shop_checkout`) and answer a
  repeat with the same checkout. The same id with another body is refused. A refusal is not
  kept, so its id is free;
- **show our sentence as it is** when we refuse, the cart's and each line's, and leave the
  buyer at the cart. The sentences say that something is not sold abroad, never what the
  merchant has yet to do;
- **say "try again" when we do not answer**, and touch nothing of the shop's own checkout;
- **ask how the checkout stands** when the buyer is back at the cart, and empty the cart
  only on `paid`. A buyer who paid stays on our order page, so the shop learns it here.

The country is where the buyer said to live. Checkout begins with it chosen, and the buyer
may choose another there.

An extension holds no rule of ours: no tax, fee, stock or country logic. If one needs an
`if` about a price, it belongs in our answer.

### Later: our prices on the shop's pages

Postponed by the owner, and nothing above depends on it. A buyer who picked a country
would see our price, or "not sold there", on product pages, lists, search and the cart.

- **Working it out is there already**: `mor.catalog.prices.goods_price` needs no vendor.
  The extension would keep a copy of our prices per country and calculate nothing.
- **Showing it is the work**, as shops cache their pages and themes print prices in many
  places. WooCommerce: change the price on the server, or fill it in by script where the
  cache cannot keep a page per country, as
  [others do](https://wordpress.org/plugins/woocommerce-product-price-based-on-countries/).
  Magento: a cached page per country, as
  [ESW has it](https://developer.esw.com/adobe-commerce-magento/integration/calculated-pricing-cache-setup).
  BigCommerce: not known, probably a script.
- The country is the buyer's own choice, never guessed, and home buyers see no change.

## 3. The merchant's own address

Built (`mor.hosts`, `mor.web.shop_address`). A merchant may give its storefront a name of
its own, and its checkout another. The name is below a domain it owns, its shop's or
another: `abroad.fruit.vn`, `www.fruit-global.com`. It never needs one to sell: without it
its buyers are at an address of ours.

**One record.** Its page names one CNAME record, from the name to
`to-<random>.bordertabby.com`, made for that merchant and use alone. The target is below
our storefronts' domain (`to-<random>.sandbox.bordertabby.com` in the sandbox), whose
wildcard A and AAAA records lead every such name to the server. A target shared by all
would let anyone take over a name whose record its owner forgot to remove. The domain itself
(`fruit.vn`) cannot have a CNAME, so we refuse it and ask for a word before it; the merchant
can forward the one to the other at its registrar.

| State | We answer there | Buyers are sent there |
|---|---|---|
| `asked` | no | no |
| `pointing`: its record leads to us | yes, and it may have a certificate | no |
| `serving`: we opened it over https ourselves | yes | yes |
| `ended`: the merchant took it away | no | no |

- **Anyone may ask for a name, and only its record gives it.** A name is one merchant's at a
  time only while `pointing` or `serving` (a unique index), so nobody can keep a name from
  its owner by asking first. If the record names another merchant than the one that has the
  name, we look at that one's at once, and it loses it.
- **A record that no longer leads to us puts the address back to `asked`**, not to `ended`:
  the slug's address serves again, and if the record returns so does the address, without
  the merchant doing anything here.
- **Looking** is one effect consumer (`host_look`): each minute in the first hour of a
  state, every ten minutes for three days, then once a day; at once when the merchant
  asks. No answer from the resolver changes nothing, and is tried again. An address that
  serves and does not open for a moment goes on serving, as its record is still right.
- **The storefront's** address of ours leads to the own one once that serves. A cart is a
  cookie of one host, so one filled at our address does not move along.
- **The checkout's** answers that merchant's checkouts and orders alone, and no other page
  of ours. New links go there, the API's too; our own host keeps answering every link,
  so one sent before still opens. It names us as the seller, as on our host.
- **Certificates.** A name may have one only while `pointing` or `serving`
  (`python -m mor.hosts` lists them), so nobody makes us ask an authority for names that do
  not lead here. Each minute a job on the server (`deploy/merchant_certs.py`) has certbot
  get those that are missing, and nginx finds each by the name the browser asks for, without
  a reload. A name that gets none is tried again after an hour, then two, up to a day, each
  time with an alert; so is one not renewed 14 days before its end. An ended name's
  certificate goes once it runs out. Not Caddy, which gets one as a browser asks: it would
  have to stand before nginx, for all our traffic.
- **nginx** refuses a request whose `Host` is not the name of its certificate. The app
  answers a host it does not know as ours, so such a one would reach our sign-in past its
  rate limit.
- **On a laptop** there is no DNS: a name below `localhost` is taken as leading here, and no
  other (`on_this_machine`). A server asks the network, the sandbox's too
  (`asks_the_network`).

**Tested** by a state machine (`tests/flow/test_merchant_host_fuzz.py`): two merchants, the
same names, records that change, a resolver and an authority that fail. It has no concurrent
run (`design-architecture.md` §10, layer 3): a look moves no money and does nothing at a
vendor. The one race, two merchants taking a name at once, is pinned in
`tests/hosts/test_addresses.py`.

Apple Pay and Google Pay at such an address: `design-wallets.md`.

## 4. Orders in the shop too

**Our order is the order.** The shop's is a copy: it always shows on our platform first,
whether or not the copy was made, and nothing we owe or pay follows from the copy.

```
the order is made ─ same transaction ─▶ order_copy `asked` ─▶ create it in the shop
   ├─ made ──────────▶ `made`, with the shop's number; what it sold is read again
   ├─ too few left ──▶ `not_taken`; the order waits for the merchant's word
   ├─ refused ───────▶ `failed`, for a person
   └─ no answer ─────▶ the guard decides: sent again | sent again and any second one
                       cancelled (`deduplicating`) | `needs_person`
the order will not be sent ─▶ `not_wanted` where the shop has none, else `cancelling`
                              ─▶ `cancelled`
```

- **One copy per order and shop**, as a cart may hold goods of several shops of one
  merchant. Only what a shop sold is in its copy. An order of the API has none.
- **It is asked for in the transaction that makes the order**, so no answer of the merchant
  comes before it.
- **It is cancelled only when the order is never sent**: out of stock, timed out, or
  cancelled before pickup. A later refund or return leaves it, and its stock, as they are:
  the goods may be lost or kept. The merchant counts what comes back.
- **Cancelling it puts back what it took**, except after "out of stock", where the merchant
  just said that the goods are not there. The shop does both in one transaction, once.
- **The merchant's word goes before the shop's count.** An order it confirms is sent also
  where the shop had too few: its copy is then made without taking stock, so the shop has
  every order that is sent, and the merchant is asked to correct its count.
- **Turned on per shop** (`shop_order_setting`), and only with a key that may write
  (`shop_connection.write_key`), sealed and apart from what reads. It goes when the shop
  uninstalls, and no copy is asked for without it.
- **What it says.** The merchant sells to us, and we sell to the buyer. So the copy is
  billed to us, its amounts are what the merchant receives, without the buyer's fees and
  taxes, and it bears our order number. The extension makes the link from it.
- **It has the buyer's name and delivery address**, as its shipping address, so the
  merchant sees where its goods go and who asks about them.
- **Its email address is ours, and it has no phone number.** We send neither of the
  buyer's, and the extension puts ours in. The shop, and what else is
  installed there, writes to an order's email address by itself: the buyer would get a
  second confirmation, from another seller and with another amount. Order emails come from
  us alone. The buyer's own contact details are on our platform, with the order.
- **What the copy holds of a buyer is deleted there too** when we delete it here. The
  merchant's contract names what it may use the address for.
- **The duplicate guard.** An extension keeps our order id under a unique constraint and
  answers a repeat with the same order: `vendor_constraint`. Where we call the platform's
  own REST and it has no such guard, the operation is `compensable` (a second copy is
  cancelled) or `none` (a person looks). So on WooCommerce and Magento the extension makes
  the copy, also for a merchant that uses only our hosted storefront.
- **Stock is never counted twice for sale**, nor not at all. Without a copy that takes
  stock, a taking ends with the order's waiting (S §7). With one it counts while the copy
  is open, also once the merchant confirmed, and then until the pool's count is from a read
  that began after the copy was made. That sells too few for a moment and never too many.
  - No clock says which read that is. Each copy made or cancelled takes its shop's next
    number (`shop_connection.copy_number`), under the connection's lock. A read notes the
    number before it asks, and the count it brings keeps it (`stock_pool.counted_to`).
  - What the copy sold is read again at once, and a comparison reads a product whose
    count is older than a copy that took of it.
  - A count that one of our own copies changed corrects nothing, so what the merchant said
    it does not have stays held back (S §7).
- **When the label is booked** is the merchant's setting:
  - `once_confirmed`, the default: the order waits for the merchant's word, as today.
  - `once_taken`: the label is booked as soon as the shop has taken the goods from its own
    stock. Only where the copy `takes_stock`. The extension takes them and makes the copy
    in one database transaction of the shop, under its own stock rules, so a home buyer and
    ours never both get the last one. Where too few are left it makes no copy and says so,
    and that order waits for the merchant's word instead.
    - A copy made for an order that is to be sent says so (`order_copy_made`), and
      `order_confirm_taken` confirms the order (`mor.orders.confirming.confirm_taken`),
      under its lock, if it still waits and every unit from a shop's stock was taken so. An
      order of two shops waits until both took theirs.
    - The setting is kept on each copy as its order is made, so a change holds for the
      orders after it.
  - It makes our number as right as the shop's, not as the shelf. A merchant that also
    sells from a counter the shop does not know of keeps the first. One that finds nothing
    on the shelf still says so on our platform until the parcel is picked up, and the
    buyer is refunded.
  - **A number set aside for us goes before both, on every platform** (S §7, built): what
    is sold from it books at once, however the setting stands. It is per variant or for
    the whole shop, and the same for the hosted storefront and inside the shop. Its copy
    only records, also where the platform could take stock: the merchant took those goods
    out of its shop's count already, and they would be counted off twice.
  - Shopify has no copies, so there a number set aside is the one way not to wait.
- **Write access** is asked for only when a merchant turns copies on. Reading keeps its
  own read-only key.
- **The merchant chooses on one page**, "Orders in your shop" (`mor.web.shop_keeping`): only
  here, in its shop too, or in its shop and booked once taken (`Keeping`). It is there only
  where the platform takes orders, and offers the last only where it takes stock. The key
  is typed there and never shown again.
- **Its Orders page says per line what to do about the stock**: take it off, leave it to the
  shop, or correct the count, where the shop had too few (`order_copy.had_too_few`). It
  shows how each copy stands. One left open is asked for again there or on staff's page of
  the merchant (`/staff/merchants/{id}`), both through `mor.order_copies.flow.ask_again`.

### When something is wrong with the goods

The buyer writes to the merchant, whose support address is on its order page already, and
the merchant answers for its product. What moves money or goods happens on our platform:
a refund, a return with its label, a dispute. We took the payment and owe the tax, so a
refund made in the shop pays nobody back: the copy says so, with the link. The copy
follows what we did (refunded, returned), and never the other way round.

So **a merchant can sign in to us**: WooCommerce, Magento and BigCommerce shops have no page
of ours in their admin. They have the same pages behind a sign-in of ours
(`design-sign-in.md` §5, built), and the extension links there.

## 5. Code and tests

- `mor.shops` stays the port. It gains the capability record and, per platform, creating
  and cancelling an order. Order copies, hosts and the extension's protocol are modules of
  their own that do not name a platform.
- **Extensions live in `extensions/<platform>/`.** WooCommerce's and Magento's are PHP, as
  their platforms load nothing else: a new language here, kept to what §2 and §4 say.
- **One suite of protocol tests runs against every extension** and against the fake shop's,
  so all behave alike: `tests/extension/test_protocol.py`, for each in
  `tests.extension.support.EXTENSIONS`. The fake shop's is the simplest there can be
  (`mor.dev_vendors.shop`), and the one to copy. The fake offers each value of §1, lost answers and repeats.
- **The fuzzers draw the six choices**, instead of a machine per variant. New invariants:
  each paid order has one copy at most, and exactly one after draining where copies are
  on; a cancelled order has no open copy; nothing is oversold with copies of either kind;
  the paid amount is the same whichever way the buyer came in.

## 6. What the platforms say

Read on 30-Dec-2026.

- **WooCommerce.** WordPress's
  [plugin guidelines](https://developer.wordpress.org/plugins/wordpress-org/detailed-plugin-guidelines/)
  allow plugins for an outside service, paid ones too (6), and forbid sending code to them
  from outside (8). Tried on a real WooCommerce 11.4.2 install on 30-Dec-2026:
  - Our extension's REST endpoints (`/wp-json/bordertabby/v1/orders` and `…/cancel`)
    authenticate via `BorderTabby-Write-Key` (avoiding servers that strip `Authorization`),
    hold our `reference` as `PRIMARY KEY` in an InnoDB table (`vendor_constraint`), lock
    `_manage_stock`/`_stock`/`_stock_status` in ascending product ID order inside one
    transaction, refuse with 409 when too few are left, and update both `wp_postmeta` and
    `wc_product_meta_lookup`. Cancelling with `put_back=true` restores the exact taken
    quantities once; `put_back=false` leaves stock reduced.
  - Disabling `woocommerce_email_enabled_*`, `woocommerce_defer_transactional_emails`,
    `woocommerce_can_reduce_order_stock` and `woocommerce_can_restore_order_stock` around
    order creation and cancellation sends zero emails (`pre_wp_mail` verified) and prevents
    double stock adjustments.
  - On the Cart Block, `wc.blocksCheckout.ExperimentalOrderMeta` renders our country
    selector, "Buy from abroad" button and notice cleanly inside the filled cart; classic
    carts use `woocommerce_proceed_to_checkout`. WooCommerce's `get_countries()` returns
    HTML entities (`Cura&ccedil;ao`), so the extension decodes them before rendering.
- **Magento.** An extension may be given to a merchant directly, as
  [Global-e does](https://docs.global-e.com/pro/en/installation-262766.html). Orders made
  over REST are reported not to take stock, by
  [a vendor's module](https://packagist.org/packages/hyva-themes/magento2-inventory-order-reservation)
  and forum posts, not by Adobe. The marketplace's full terms are not read.
  - Built in `extensions/magento/` (`BorderTabby_Extension`): custom frontend router
    endpoints (`/bordertabby/v1/orders` and `…/cancel`) authenticated with
    `BorderTabby-Write-Key`, `bordertabby_order_copies` InnoDB table (`reference`
    `PRIMARY KEY`), ascending `product_id` row locks on `cataloginventory_stock_item`,
    MSI reservations via `PlaceReservationsForSalesEventInterface` (with legacy `qty`
    fallback), direct `OrderRepositoryInterface::save()` with `can_send_new_email_flag`
    false (zero emails, exact merchant amounts), and cart form in `checkout.cart.methods`
    plus `controller_action_predispatch_checkout_cart_index` return check. Tried on
    Mage-OS 4.2.0 (Magento 2.4.9) on 31-Dec-2026, in `deploy/demo_shops/`: MSI reservations
    and their compensation, zero emails, and the form under the cart's own button.
  - What only a real install shows: no class of the module is `final`, as
    `setup:di:compile` generates subclasses; an encrypted setting is named with its
    `backend_model` in `config.xml` too, or a shop's page reads it encrypted; and the form
    lists every country, as `loadByStore()` gives only those the shop itself ships to.
- **Both extensions' transactions** run in `READ COMMITTED`. In MySQL's usual isolation,
  stock read after its lock can come from before it, and MariaDB (`innodb_snapshot_isolation`)
  refuses the lock instead, which WordPress reports only in `$wpdb->last_error`. A request
  that was overtaken by its own first sending answers with that one's order, never with 409
  or 500.
- **BigCommerce.** Its
  [app requirements](https://docs.bigcommerce.com/developer/docs/integrations/apps/guide/approval-requirements)
  pause new payment integrations in the public marketplace, want an app that changes the
  checkout to use its Checkout SDK, and storefront scripts to come through its Scripts API.
  A [merchant of record](https://www.bigcommerce.com/apps/go-global-ecommerce) is listed.
  In-shop checkout is held off like Shopify (`has_extension = False`) until BigCommerce
  answers whether redirecting buyers abroad to our checkout is allowed (also from a private
  app) and a test store is available.
  - **Order copies** are built in `mor.shops.bigcommerce` over Orders V2 REST
    (`POST /v2/orders`, `PUT /v2/orders/{id}` with `status_id=5`, `GET /v2/orders?email=…`
    scanning `external_id == reference` and excluding cancelled), with
    `CopyStock.RECORDS_ONLY` and `DuplicateGuard.COMPENSABLE`:
    - Custom line items record the merchant's exact amounts without altering store stock
      (BigCommerce has no per-cancel `put_back` flag and skips stock deduction on catalog
      items only via the `M-MIG` migration flag). Orders therefore book labels via
      `once_confirmed` or set-aside stock, never `once_taken`.
    - `POST /v2/orders` sends no customer emails; billing and shipping both carry our
      `orders@bordertabby.com` address and no buyer phone number.
    - Tried on a real store on 01-Jan-2027, with made-up orders to SG and TH: both
      addresses are taken, the totals are the merchant's exact amounts, `GET
      /v2/orders?email=…` pages and ends with 204, and a cancelled order is no longer
      found. Cancelling sent no email. Still to check: that making one sends none.

**To check in the step that needs it, on a real install:** what an order does to stock on
each platform, whether it sends emails, and whether the shop's cart blocks let us put our
button beside the checkout's.

**Not answered, for a lawyer:** what a page in the merchant's design must say about who
sells, whether a buyer abroad may see the shop's price before ours, whether a price there
must include tax and duties (the EU, and Singapore for a seller registered for GST, by
`research/product-compliance/`), and the merchant's home tax on its sale to us (S §12).

## 7. Open items (blocking no current flow)

- A merchant whose shop uninstalled our app sees none of its pages (neither in the shop's
  admin nor signed in to us), so it cannot see orders or labels it still has; until
  designed, it writes to us.
- A merchant whose order was booked `once_taken` (or confirmed by hand) and then cancelled
  because nothing was on the shelf has the shop put the goods back on its count without a
  `stock_hold`, so the next buyer may pay for the same missing unit until the merchant
  corrects its count as prompted.
