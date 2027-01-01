# Plan: one checkout button, routed by delivery country

A buyer picks a delivery country in the shop's cart and presses the shop's normal checkout
button. At home they get the shop's own checkout form. For a country BorderTabby covers,
our checkout takes that form's place, on the same page of the shop. The separate "Buy from
abroad" box goes. This is for WooCommerce and Magento; Shopify and BigCommerce keep the link
to the storefront we host (`design-in-shop.md` §1, §6). The hosted storefronts, for all four
platforms, open in the visitor's likely country instead of asking first.

## Where this stands

Agreed with the owner. The design is `design-in-shop.md` §2, and its three requests are built on
our side, in the PHP client and in the fake shop; no shop's pages use the new parts yet.
**Next: step 1c**, which has to be done before a shop on prod sends details: nothing deletes them
until then. Step 2 may go before it, and step 5 depends on no other step.

What runs today is the "Buy from abroad" form beside the shop's checkout button, which sends
the buyer to our full page, and a storefront whose first page asks for the country.
`design-in-shop.md` §2 has the design to build and says what runs today; its §6 names today's
form until steps 3 and 4 replace it, and `design-storefront.md` describes the country page
until step 5.

Waiting on the owner, each asked in its step with a proposal:

- Whether the details say which country they were typed for (step 3a). Without it a postcode, a
  province or a phone number without its country code, typed for the shop's home country, stays
  in our form where its shape also passes in the new one. Proposal: an optional `country` in
  `details`, and where it differs the postcode and the province start empty and marked, and the
  phone number gets that country's code.
- Which country file the storefronts use, with its licence (step 5).
- The go-ahead for deploying to both servers (step 6).

## Decisions

- **A country both the shop and we deliver to** is a setting of the merchant's. It starts
  with the shop.
- **Shops with our extension switch over by themselves**, with no old mode kept: only the
  demos use the extensions.

### In the shop

- **Country first.** One "Deliver to" choice, in the cart and above the checkout form, already
  filled in. It alone decides which form shows; neither form has a second country field.
- **Where it starts**: the buyer's earlier choice, their account address, the shop's own
  location lookup by IP address, then the shop's home country. A browser's user agent holds
  no country. WooCommerce has such a lookup once the merchant gives it a MaxMind key; what
  Magento has is checked in step 4. We never receive the buyer's IP address from a shop.
- **Countries we cover** come from us, by a signed `GET /extension/v1/countries`. The
  extension keeps the last answer and holds no country rule of its own. The list says where we
  sell at all; whether this cart may go there is still answered when a checkout starts.
- **The shop's server routes**, when the buyer reaches its checkout, so a mini-cart or a
  direct link works too. It works without JavaScript.
- **Our checkout is a frame in the form's place**, between the shop's header and footer. We do
  not rewrite the shop's own fields: abroad we are the seller, so address, price, seller's
  name and payment are ours, and themes and plugins change those fields from shop to shop.
  This overturns "a page, not a frame" in `design-in-shop.md` §2.
- **Only that shop may frame its checkouts**: `frame-ancestors` names its own address.
- **A switch before payment swaps the forms**, and nothing is typed twice: email, name, phone
  and address go along, both ways. What does not fit the new country (a postcode, a province)
  is left empty and marked. Between two countries of ours the form stays.
- **How details travel**: to us in the signed request from the shop's server, never in an
  address or a log. Back from our frame to that shop's page alone. Only once the buyer picks
  the other country, and never card details. Those of an unpaid checkout are deleted after a
  set time.
- **The full window** may be needed by a bank's confirmation or a bank payment method, which
  then returns to the shop's thank-you page. Without JavaScript, or when the frame fails, the
  buyer gets our full page.
- **After payment: a thank-you page in the shop**, the extension's own, with our confirmation
  in it (order, price paid, invoice, a link to follow the parcel). Not the platform's order
  page: that shows the merchant's price and needs the copied order, which is made later. The
  shop empties the cart only once we say `paid`, never on the browser's word.
- **Said before payment**: BorderTabby sells it, the price will change, and the shop's coupons
  and gift cards do not carry over.
- **When we do not answer**, home buyers notice nothing, and buyers abroad stay in the cart and
  are told to try again.
- **Where neither delivers**, the cart starts at the shop's home country, says "We do not
  deliver to Germany yet" and names the countries that work.

### On the storefronts we host

- **No country page first**: the address without a country leads to the likely one (`/en/th`).
  This overturns "we do not guess it" in `design-storefront.md`.
- **The guess**: the earlier choice, the IP address looked up in a country file on our own
  server, then the region in the browser's language setting. The address goes to no third
  party and is not stored for this. A link that names a country always wins.
- **Switching** is on every page, in the cart and at checkout's address. The cart is kept and
  priced again.
- **Where we do not deliver, or no country is found**, it opens in the merchant's default
  country, a setting that starts at Singapore. When the country is known, a banner says "We do
  not deliver to Germany yet. Prices are for delivery to Singapore."
- **A visitor from the merchant's home country** also gets a link to the merchant's own shop.

## Steps

### 1a. The design

Tier: heavy — overturns a recorded decision and settles how personal data is kept.

- Rewrite `design-in-shop.md` §2 (and §6 where it names the cart form) with the decisions
  above: the countries request, the buyer's details in the request that starts a checkout,
  the messages between frame and shop page, the thank-you page, the merchant's setting and
  where it lives.
- How long an unpaid checkout's details are kept: 7 days after it ended.
- Say what a second press does: the protocol refuses the same request id with another body, so
  a buyer who switches with new details needs a new id, and the checkout before it is left.
- Payment provider rules come from their current docs: card fields and wallets in a nested
  frame, and the `allow` attributes they need. Say which methods leave the frame.

Done.

### 1b. The requests

Tier: heavy — changes the signed protocol, and stores personal data.

- `GET /extension/v1/countries`, and details and a thank-you page on
  `POST /extension/v1/checkouts` (`mor.web.extension`), with the state `paying`.
- The details in `checkout_details`, filled into our address form as far as they fit
  (`mor.checkout.details`), and `?country=` on our page.
- The origin that may frame a checkout, `checkout_session.framed_by`.
- The PHP client (`CheckoutClient::countries`, `buyAbroad` by the table under "A second
  press") and the signed examples.

Done.

### 1c. Deleting the details

Tier: heavy — deletes personal data, and adds a fact to a flow that moves money.

- `design-in-shop.md` §2, "How long a buyer's details are kept": the fact
  `checkout_details_erasure_due`, scheduled 7 days on as a session ends. Sessions end in
  `mor.checkout.flow` (`_expire`) and as an order is made (`mor.orders.flow`).
- `checkout_details` has a trigger against changes alone, so its row can be deleted.
  `erased_at` on `checkout_address` needs its CHECK, and its trigger has to allow that one
  change; `shop_checkout.request_sha256` becomes nullable, and a repeat of an erased request is
  `request_reused` (`_claim` in `mor.extension.checkouts`).
- `read_address` returns fields that are never null today. Its callers in `mor.web.api`,
  `mor.web.buyer` and `mor.payments.flow` can meet an erased row; those that read an order's
  address cannot.
- Sessions that ended before this is deployed have no such fact: schedule one for each, in the
  migration or by a command.
- Tests: deleted when due and not before, not while a payment is not final, an order's address
  kept, and the fact late and twice. The quote and payment fuzzers then meet erased sessions.

### 2. Our checkout inside a shop's page

Tier: heavy — the payment page and its framing policy.

- `mor.web.csp.policy` sends `frame-ancestors 'none'` on every checkout. A checkout from a
  shop names that shop's origin instead (`CheckoutSession.framed_by`), as `embedded_policy`
  does for a shop's admin; every other one keeps `'none'`. Checkout's pages use no cookies, so a
  browser that blocks them in frames does not matter.
- `in_frame` or `full_window` per method of a provider account; the fake offers one of each.
- The frame's height, filling in and handing back the details with the origin checked on both
  sides, the confirmation, and our full page as the fallback.
- The fake's card form posts to the PSP's top-level page, which ends at `return_url`
  (`design-payments.md`, Card fields): from inside a frame that has to end on the shop's
  thank-you page, not on our page. Stripe's own stays on the page (`redirect: "if_required"`),
  so the fake needs that way too, with its 3-D Secure in a pop-up.
- Browser tests in `tests_browser/` with the fake's three test cards, and one that another
  site cannot frame it. A page whose card form did not load still shows "Continue to
  payment", so a paid order alone does not prove the form.

### 3a. WooCommerce: classic cart and checkout

Tier: standard — builds what 1a designs, in the server-rendered pages.

- `extensions/woocommerce/src/Cart.php` has today's form, its country list and the check of a
  returning buyer. The client is ready: `CheckoutClient::countries` (kept for the whole shop,
  emptied with a new key, its transport giving up after two seconds), and `buyAbroad` with the
  thank-you page and the details. The thank-you page calls `checkCart`, which ends the state
  `paid`; without that the next press leads there again. To build: country choice, routing, the
  frame, the thank-you page, and the merchant's setting for countries both deliver to.
- Cases: home, covered, both, neither, a country changed with the form half filled in (both
  ways), and our service down. On the local demo shop (`deploy/demo_shops/README.md`).

### 3b. WooCommerce: block cart and checkout

Tier: standard — 3a's cases in the JavaScript pages.

- `assets/cart-block.js` has today's form. WooCommerce documents a
  `proceedToCheckoutButtonLink` filter, but routing stays on the server; its docs do not say
  the filter is given the shipping country.

### 4. Magento

Tier: standard — the same cases on a second platform.

- Today's form is `Block/Cart/BuyAbroad.php` with its template, and `Controller/Cart/Abroad.php`.
  The standard checkout is built in JavaScript; support that one. Where a plugin replaced it,
  the choice in the cart still routes, and carrying over half-typed details may not work.
- Look up in Magento's docs whether it can locate a visitor. If not, it starts at home.
- No class of the module is `final`, and `loadByStore()` gives only countries the shop itself
  ships to (`design-in-shop.md` §6).

### 5. Hosted storefronts open in the likely country

Tier: heavy — a new data source, and it overturns a recorded decision.

- Compare country files (licence, updates, accuracy) from their current pages and have one
  approved, with any library to read it (`hooks/allowed-imports.toml`).
- Rewrite the paragraph in `design-storefront.md`, then build it: `pick_country` in
  `mor.web.storefront` is the page it replaces. The visitor's address has to be the one nginx
  saw, never a header the visitor wrote, and the redirect must not be cached.
- The switch on every page, the default country setting, the banner and the link home.
- Cases: covered, not covered, unknown, home country, a link with a country, and a country
  changed with a full cart.

### 6. The demo shops

Tier: light — rollout and wording.

- Once the owner agrees to the deploy: the sandbox first, then the extensions on the demo
  server. Walk two orders on each of the two shops: one to Thailand, through our checkout,
  and one to the shop's home country, through its own. The WooCommerce demo's home is
  Singapore (`deploy/demo_shops/wordpress/setup.sh`).
- `deploy/demo_shops/landing/` (it says "Buy from abroad" and to choose a country first),
  `deploy/demo_shops/README.md` and `docs/README.md`. Then this plan goes.
