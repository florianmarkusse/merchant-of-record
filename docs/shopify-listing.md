# The app's listing at Shopify

Status: a draft, put off: the app is not published for now (`design-storefront.md` §12).
The questions for Shopify come first (`research/shopify-merchant-of-record.md` §8). The fields and their limits are Shopify's (docs read
27-Dec-2026: its app store requirements and best practices). The listing promises only
what is built (`design-storefront.md` §9, first version): no selling and no storefront
until they are there. Each change to what the app does is checked against this.

## The listing

| Field | Limit | Text |
|---|---|---|
| Name | starts with our brand | BorderTabby |
| Subtitle | one phrase, a benefit | See which products are ready to sell abroad, and at what price |
| Introduction | 100 | Get your catalog ready for buyers abroad, and know the full price they would pay before you start. |
| Pricing | its own field only | Free |
| Languages | those of its pages | English |
| Privacy policy | required | an address on our public site, to be written |

**Details** (500):

> BorderTabby reads your products and shows what each one still needs before it can be
> sold to another country: weight, origin, maker, customs code. Fill the gaps once for the
> whole shop or product by product. For each product that has what it needs, see what a
> buyer abroad would pay, with shipping, duties and taxes worked out per country. The app
> only reads your shop. It changes no product, order or theme, and your checkout stays
> exactly as it is.

**Features** (80 each):

- See what each product still needs before it can be sold abroad
- Set a default origin, maker and weight, and change them per product
- See the price per country with shipping, duties and taxes
- Find SKUs that two products share

**Who may install**: apparel only at present, and merchants that ship from a country we
serve. Both go in the eligibility field, or a merchant installs an app that can price
nothing.

**Screenshots** (3 to 6, 1600 by 900, no browser frame, no price of the app, nobody's
data): the product list with its needs, one product with its prices abroad, the shop's
defaults, the boxes. From a development store with made-up products.

## Notes for the review

> BorderTabby is a readiness and pricing tool for merchants who consider selling abroad.
> It asks for `read_products`, `read_inventory`, `read_locales` and
> `unauthenticated_read_product_listings`, and writes nothing. The last is for the shop's
> logo and color (`Shop.brand`, which only the Storefront API has): the merchant's preview
> in our app shows them. We read no listing with it.
> The install page also names the store owner's contact details; we did not ask for them,
> and of the shop itself the app reads only its name, country, currency, tax setting,
> logo and color.
>
> To try it: install the app and open it. Your products appear within a minute. Open
> "Shop defaults" and enter an origin and a maker, then "Boxes" and enter one box. Open a
> product to see what it still needs. A person of ours sets the customs code, so a new
> product shows "waiting for us" until then; the test store named below has products that
> are done, with their prices abroad.
>
> What we plan, so that you hear it from us: merchants will be able to open a separate
> international shop on our own site (and optionally list their catalog on our
> multi-brand marketplace), where we are the seller, take the payment and owe the taxes.
> It is not in this version. Our Shopify app stays strictly read-only: the merchant's own
> theme and checkout are not changed, replaced or redirected, and we write no orders back
> into Shopify, now or then. Merchants confirm orders and download carrier labels in our
> portal.

To add before submitting: the test store and how to get in, and a screencast in English
of the steps above.

## What stands in the way

- **Rule 1.1.2 / API Terms 2.3.18** prohibit apps that bypass Shopify's checkout or
  "register any transactions through the Shopify API in connection with such activity".
  By decision (`design-storefront.md` §12), we dropped both `order_back` and the Shopify
  theme banner so our app stays strictly read-only (`read_products`, `read_inventory`,
  `read_locales`, `unauthenticated_read_product_listings`). App Review may still question
  the separate international shop disclosed in the notes above.
- The merchant's consent to copying its catalog, in the app (`design-storefront.md` §12).
- A public server, staff sign-in, a privacy policy and a support address.
- Public distribution of the app, which cannot be changed once chosen. Only then does our
  signed key open shops outside our own organization.
