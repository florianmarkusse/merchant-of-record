# Selling inside the merchant's own shop

Status: **proposed on 30-Dec-2026, waiting for the owner's reply; nothing here is built.** It
adds to `design-storefront.md` (S). Once agreed, the parts of S it overturns are rewritten:
§1 and §8 (nothing is changed in the shop), §6 (one checkout host) and §12 (read-only).

Decided with the owner: Haravan comes last; paid orders are written back to the shop, and
stay on our platform too; the storefront we host stays; what varies is a small adapter on
one engine.

## 1. One engine, five choices

A merchant's setup is five choices, each with one engine and a closed set of values. No
engine asks which platform it is on: it reads what the platform can do.

| Choice | Values | Engine | Adapter |
|---|---|---|---|
| Where products come from | a platform, later CSV | sync (S §5, built) | read a product, a page |
| Where the buyer looks | `hosted`, `in_shop`, `api` | one way into a checkout (§2) | a thin extension |
| Which address | ours, the merchant's own | one table of hosts (§3) | none |
| Where the order is also kept | `ours_alone`, `in_shop_too` | order copies (§4) | create, cancel an order |
| What such a copy does to stock | `takes_stock`, `records_only` | takings (S §7) | none, a fact of the platform |

They are independent: a merchant may use the hosted storefront at its own address and
have its orders copied, or sell inside its shop and have the hosted one too.

| | hosted | in the shop | order copies |
|---|---|---|---|
| WooCommerce | yes | extension | by the extension |
| Magento | yes | extension | by the extension |
| BigCommerce | yes | script and app, ask first (§6) | REST |
| Shopify | yes | **never**: its terms (S §12) | **never**: the same |
| Haravan | yes | not known | not known |

What a platform allows is one record per platform, matched in `mor.shops.registry`. A
setting outside it is refused there, so no page or handler can switch on for Shopify what
its terms forbid.

## 2. One way into a checkout

The storefront's cart, the API and the extension end in the same function that makes a
session. The extension is a client of ours, with one protocol for every platform:

```
buyer's browser        the shop, our extension              ours
  │  picks Singapore ──▶ │ prices for SG ─────────────────▶ │ from our synced catalog
  │ ◀── shown prices ─── │ ◀── price, or "not sold there" ─ │
  │  checks out ───────▶ │ signed: variants, quantities ──▶ │ session, as for a cart
  │ ◀── redirect ─────── │ ◀── the checkout's address ───── │
  │  pays at checkout.merchant.com ────────────────────────▶│
```

- **It sends variant ids, quantities and a country, never a price.** We price from our own
  catalog with the storefront's functions, so a changed shop page cannot change what is
  paid. What we may not sell is refused with its reason.
- **Server to server and signed**, with a key per connection. Nothing secret is in a page.
- **Home buyers never meet us.** If we do not answer, the shop's own checkout goes on for
  them, and a buyer abroad is told to try again.
- **Coupons and gift cards of the shop do not carry over** in the first version, and the
  page says so before the buyer leaves the cart.
- **Checkout is a page at the merchant's address, not a frame.** Its cookies are then the
  page's own, wallets have one domain to register, and it works without JavaScript. It
  names us as the seller, as our own host does.

An extension holds no rule of ours: no tax, fee, stock or country logic. If one needs an
`if` about a price, it belongs in our answer.

## 3. The merchant's own address

One table: host, merchant, what it serves (`storefront` or `checkout`), and its state
(`asked`, `serving`, `ended`). S §6 already looks a storefront up by its host.

- The merchant adds one DNS record that points to us. We serve the host once we see it,
  and get a certificate only for hosts in this table.
- A record that no longer points to us ends the host, and the slug's address serves again.
  A host is one merchant's at a time.
- Cookies are for that host alone. Its wallet domains are registered through the PSP port,
  as a capability; without it the wallet is not offered there.
- Without an own address, checkout stays on ours. So this is never a condition for selling.

## 4. Orders in the shop too

**Our order is the order.** The shop's is a copy: it always shows on our platform first,
whether or not the copy was made, and nothing we owe or pay follows from the copy.

```
order_paid ──▶ order_copy `asked` ──▶ create it in the shop ─┬─▶ `made`, the shop's number
                                                             ├─▶ refused ─▶ `failed`, told to
                                                             │              staff and merchant
                                                             └─▶ no answer ─▶ the guard decides
order cancelled or refunded ──▶ cancel the copy, its stock put back
```

- **What it says.** The merchant sells to us, and we sell to the buyer. So the copy's
  customer is us, its amounts are what the merchant receives, without the buyer's fees and
  taxes, and it bears our order number. A merchant's books then show the sale it made.
- **No buyer's name, address, email or phone.** The merchant sends with the label from our
  platform and needs none of them in the shop. This also keeps the shop from writing to
  our buyer as if it were the seller.
- **The duplicate guard.** An extension keeps our order id under a unique constraint and
  answers a repeat with the same order: `vendor_constraint`. Where we call the platform's
  own REST and it has no such guard, the operation is `compensable` (a second copy is
  cancelled) or `none` (a person looks). So on WooCommerce and Magento the extension makes
  the copy, also for a merchant that uses only our hosted storefront.
- **Stock is never counted twice for sale.** Today a taking ends with the order's waiting.
  Where a copy takes stock, the taking ends with the first read of that pool that began
  after the copy was made. Until then both may count, which sells too few and never too
  many. Where a copy only records, nothing changes from today.
- **The merchant still confirms on our platform** in the first version. The shop's count
  is what the wait exists to doubt, and a copy does not make it right.
- **Write access** is asked for only when a merchant turns copies on. Reading keeps its
  own read-only key.

## 5. Code and tests

- `mor.shops` stays the port. It gains the capability record and, per platform, creating
  and cancelling an order. Order copies, hosts and the extension's protocol are modules of
  their own that do not name a platform.
- **Extensions live in `extensions/<platform>/`.** WooCommerce's and Magento's are PHP, as
  their platforms load nothing else: a new language here, kept to what §2 and §4 say.
- **One suite of protocol tests runs against every extension** and against the fake shop's,
  so all behave alike. The fake offers each value of §1, lost answers and repeats.
- **The fuzzers draw the five choices**, instead of a machine per variant. New invariants:
  each paid order has one copy at most, and exactly one after draining where copies are
  on; a cancelled order has no open copy; nothing is oversold with copies of either kind;
  the paid amount is the same whichever way the buyer came in.

## 6. What the platforms say

Read on 30-Dec-2026.

- **WooCommerce.** WordPress's
  [plugin guidelines](https://developer.wordpress.org/plugins/wordpress-org/detailed-plugin-guidelines/)
  allow plugins for an outside service, paid ones too (6), and forbid sending code to them
  from outside (8). Creating an order with `set_paid`
  [is said to reduce stock](https://developer.woocommerce.com/docs/apis/rest-api/v1/orders/).
- **Magento.** An extension may be given to a merchant directly, as
  [Global-e does](https://docs.global-e.com/pro/en/installation-262766.html). Orders made
  over REST are reported not to take stock, by
  [a vendor's module](https://packagist.org/packages/hyva-themes/magento2-inventory-order-reservation)
  and forum posts, not by Adobe. The marketplace's full terms are not read.
- **BigCommerce.** Its
  [app requirements](https://docs.bigcommerce.com/developer/docs/integrations/apps/guide/approval-requirements)
  pause new payment integrations in the public marketplace, want an app that changes the
  checkout to use its Checkout SDK, and storefront scripts to come through its Scripts API.
  A [merchant of record](https://www.bigcommerce.com/apps/go-global-ecommerce) is listed.
  Ask whether sending buyers abroad to our checkout is allowed, also from a private app.

**To check in the step that needs it, on a real install:** what an order does to stock on
each platform, whether it sends emails, how caches treat a price per country, and whether
the shop's cart blocks let us replace the checkout button.

**Not answered, for a lawyer:** what a page in the merchant's design must say about who
sells, and the merchant's home tax on its sale to us (S §12).

## 7. Order of the work

The engine comes first, on the fake shop, then one adapter at a time.

1. The capability record and order copies.
2. The merchant's own address.
3. The extension's protocol, with the fake shop's extension.
4. WooCommerce's extension.
5. Magento's extension.
6. BigCommerce, once it has answered.
7. Haravan.
