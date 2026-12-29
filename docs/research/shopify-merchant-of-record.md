# Being the seller inside a merchant's Shopify store

Research date: 29-Dec-2026. The decision it led to is in `design-storefront.md` §12.
Labels: [read] = the page was opened and says so, [search] = only a search engine's summary
of the page was seen, [inferred] = our reading, no source says it. No company was contacted
and nothing here is legal advice.

## 1. Outcome

Our own storefront stays the plan. For merchants in Southeast Asia:

| Route | Open to us? | Why |
|---|---|---|
| Our own storefront and checkout | yes | needs only the normal app review; works for Haravan too |
| A separate Shopify store that we own, under the merchant's brand | maybe | no page allows or forbids it: ask Shopify in writing (§4) |
| Our own payment app in the merchant's store | not now | applications paused until 01-Mar-2027, then by invitation (§3) |
| Our entity beside the merchant's, for foreign markets | no | Shopify's rules for several entities (§3) |
| Our entity in place of the merchant's | no | we would be the seller at home too (§3) |
| Importer only, the merchant stays the seller | a different product | leaves payments and disputes to the merchant (§5) |

## 2. Who does it already

| Company | Role | How | Label |
|---|---|---|---|
| Global-e, Managed Markets | merchant of record | Shopify's own product: Shopify Payments takes the payment and holds the money in a Global-e account; a disclaimer at checkout names Global-e. Merchants in the continental US, some in Canada and the UK | [read] 1, 2 |
| Global-e, its own app | merchant of record | "embedded as a payment app in Shopify checkout"; duties and taxes come in as a carrier service; a market per country; the merchant books each order as a domestic B2B sale to Global-e; Advanced and Plus plans | [read] 3, 4, 5 |
| Reach | "legal reseller", merchant of record | its name must be shown at checkout; never the importer of record | [read] 6, 7, 8 |
| | | a bank account of Reach's is linked to the store, through a custom app | [search] 9 |
| ESW | merchant of record | said to use Shopify's own checkout | [search] 10, 11 |
| OpenBorder | merchant of record in the US, UK, EU-27, Canada and Australia; importer elsewhere | not published: not whose account takes the money, nor any approval by Shopify | [read] 12, 13 |
| Passport (part of Global-e) | seller of record for tax | the merchant keeps its checkout and payment provider | [search] 14 |

- Nobody was found who clearly serves merchants **based in** Southeast Asia this way.
  Global-e and Reach list the region's currencies, which does not say where their merchants
  may be.
- Global-e's agreement with Shopify of May 2025 keeps it the only provider of Managed
  Markets, and lets Shopify approve other third-party merchants of record after a first
  period, whose length is redacted [search] 15.
- OpenBorder claims an approval only for TikTok Shop US and UK [read] 13. Its app "OpenBorder"
  is no longer in the App Store [read] 16; "OB Integration App" is, for localization, with
  access to markets, orders and checkout functions [read] 17. "Certified Technology Partner"
  was found in no source, for or against.

## 3. What Shopify's rules say

**Checkout.** API Terms 2.3.18 forbid an alternative to Shopify Checkout, "except with
Shopify's express written authorization" [read] 18.

App Store rule 1.1.2 prohibits apps that "bypass checkout or payment processing" [read] 32.

**Copying a catalog.** API Terms 2.3.24 is one item on two things: training AI, and (ii) to
"reproduce substantial portions of a source's product pages, catalogs or content feeds" or
"route purchases through a checkout not authorized by Shopify or the relevant merchant".
Both need Shopify's written consent or, for a merchant's own data and store, that merchant's
[read] 18. Our storefront copies the catalog, so it needs the merchant's consent.

**Payment apps.** New Payments Partner applications are paused until 01-Mar-2027, and the
platform "remains invitation only". A revenue share agreement comes before the app's own
review [read] 19.

**Several entities in one store** [read] 20:

- only on Shopify Plus and Enterprise Commerce;
- Shopify Payments must be the primary provider of **each** entity;
- only entities "from the same organization as your store";
- not "to split payments between businesses or manage commission-based arrangements between
  separate business owners".

**Shopify Payments** covers Singapore, and not Malaysia, Thailand, Vietnam, Indonesia or the
Philippines [read] 21. In Singapore it needs a full checking account in SGD at a bank there
[read] 22. Its terms forbid acting as "a payment intermediary or aggregator" for a third
party, and any transaction that is not from "your sale of goods or service" [read] 23.

**Replacing the entity.** An entity is the business the store operates as, and cannot be
switched by the merchant itself while Shopify Payments is active [read] 24. With ours in its
place we would be the seller of the merchant's home sales too, with their tax and disputes,
and it would be untrue while the merchant owns and runs the store [inferred].

**Duties and tax.** An app may calculate duties and import taxes at checkout [read] 25. Tax
apps replace Shopify's tax service for the whole store [read] 26, and its tax APIs are for
approved partners [search] 27. Shopify's own duty calculation costs 0.85% or 1.5% per order,
for now lowered to 0.5% [read] 25, 28.

## 4. A separate Shopify store that we own

- For: the store owner is "the seller or merchant of record for all sales" (4.2), may have
  several stores (2.1.3), and must show its legal name on the site (2.1.1) [read] 29. Payment
  goes through Shopify Checkout, so 2.3.18 is not in the way [inferred].
- Against: many stores under other companies' brands may look like aggregation to Shopify
  Payments; likely a subscription per merchant; probably a Singapore company; a closed payment
  account could stop every store; and buyers still have to be sent there [inferred].
- **A popup in the merchant's shop that leads to it.** No rule on popups, banners or sending
  visitors on by country was found. As the buyer still pays through Shopify Checkout, 2.3.18
  (i) seems not to apply [inferred]; whether another store's checkout is "offsite" under 1.1.2
  is not said [read] 18, 32. The "Pop-up Implementation" of 2.3.18 (ii) is something else: a
  payment page that opens in its own browser window.
- Not read: the Shopify Plus terms (the page was gone) and the payment processors' own rules.

To ask Shopify before any work on it:

> We buy goods from brands and resell them to international buyers as merchant of record. May
> our company own a separate Shopify store under each brand's name, with the brand's
> permission, and use Shopify Payments as the seller? And may our app show a popup in the
> brand's own store that offers international visitors a link to it?

## 5. Importer only

The merchant stays the seller and is paid through its own Shopify checkout, duty included. The
importer brings the parcel in under its own name, pays customs and bills the merchant
[inferred]. OpenBorder says it pays the duty at import and bills it back for stock in the UK
and EU [read] 30, and covers the difference where customs asks more than checkout took
[read] 31.

It needs nothing special from Shopify, but leaves payments, disputes and perhaps the seller's
own VAT with the merchant. It suits merchants who already take foreign payments, not most of
those we aim at.

## 6. When to look again

- After 01-Mar-2027: whether Shopify takes payment partners again (source 19).
- Once we have sales to show: ask Shopify what it wants of a merchant of record in its checkout.
- If merchants with foreign orders refuse a separate shop: design the importer version.

## 7. An app that is not published

- Custom distribution needs no approval; public distribution does [read] 33. An unlisted app
  is a public one, with the same review [read] 34.
- A custom app installs on one store, or on the stores of one Plus organization [read] 33, 35.
  Whether one developer may make one for each of many unrelated merchants is not said; for
  "many merchants" Shopify points to public distribution [read] 33.
- The distribution cannot be changed after it is chosen [read] 35.
- An embedded custom app uses token exchange [read] 33. One made after 20-Nov-2026 needs a list
  of allowed IP addresses before it installs outside our organization [read] 36.
- That the API Terms hold for a custom app too is our reading of them [inferred].

## 8. The question on our own model

To send before publishing:

> Our app reads a merchant's products and stock, with their consent, to list them in a separate
> international shop where our company is the seller and takes payment. It changes nothing in
> the merchant's store and creates no orders there. Is this allowed under App Store requirement
> 1.1.2 and API Terms 2.3.18 and 2.3.24?

## 9. Sources

All seen on 29-Dec-2026.

1. https://help.shopify.com/en/manual/international/managed-markets/overview
2. https://help.shopify.com/en/manual/international/managed-markets/shopify-payments
3. https://docs.global-e.com/enterprise/en/shopify-native.html
4. https://docs.global-e.com/enterprise/en/integration-shopify-native.md (its end was not read)
5. https://docs.global-e.com/enterprise/en/global-e-and-shopify-markets.md
6. https://www.withreach.com/product/merchant-of-record
7. https://docs.withreach.com/docs/reach-disclaimer-and-terms-of-service-requirements.md
8. https://docs.withreach.com/docs/shipping-models.md
9. https://docs.withreach.com/docs/creating-the-reach-data-app-in-shopify (404 when opened)
10. https://esw-know.vercel.app/ (404 when opened; not known to be ESW's own site)
11. https://deploi.ca/shopify/faq/merchant-of-record-alternatives-global-e-flow (third party;
    opened, but its words on ESW's checkout come from 10)
12. https://www.openborder.com/blog/shopify-merchant-of-record
13. https://openborder.com/merchant-of-record
14. https://passportglobal.com/blog/merchant-of-record-vs-seller-of-record-key-differences-impacts-on-international-ecommerce/
15. https://investors.global-e.com/static-files/0366d314-3acf-45ee-a283-4c279a5c4e58 (403 when
    opened)
16. https://apps.shopify.com/openborder
17. https://apps.shopify.com/ob-integration-app
18. https://www.shopify.com/legal/api-terms (updated 07-Oct-2026)
19. https://shopify.dev/docs/apps/build/payments/payments-extension-review
20. https://help.shopify.com/en/manual/payments/shopify-payments/onboarding/selling-with-multiple-entities
21. https://help.shopify.com/en/manual/payments/shopify-payments/supported-countries
22. https://help.shopify.com/en/manual/payments/shopify-payments/supported-countries/singapore/requirements
23. https://www.shopify.com/legal/terms-payments (part A, 16)
24. https://help.shopify.com/en/manual/your-account/business-entities
25. https://help.shopify.com/en/manual/international/duties-and-import-taxes/charging-duties
26. https://help.shopify.com/en/manual/taxes/tax-apps
27. https://shopify.dev/changelog/posts/manage-merchant-tax-registrations-with-the-tax-registration-api-and-webhook
28. https://help.shopify.com/en/manual/international/duties-and-import-taxes/considerations
29. https://www.shopify.com/legal/terms
30. https://www.openborder.com/blog/landed-cost
31. https://www.openborder.com/taxes-duties-landed-cost
32. https://shopify.dev/docs/apps/launch/shopify-app-store/app-store-requirements (sections 5.5
    to 5.10 only as a summary)
33. https://shopify.dev/docs/apps/launch/distribution
34. https://help.shopify.com/en/manual/apps/app-types/custom-apps
35. https://shopify.dev/docs/apps/launch/distribution/select-distribution-method
36. https://help.shopify.com/en/manual/apps/install-setup-apps.md

Also seen, for background: https://openborder.com/ and
https://openborder.com/international-direct-to-consumer (OpenBorder's offer),
https://dtcmvp.com/blog/global-e-vs-passport-vs-openborder-vs-crossterra/ (a comparison),
https://changelog.shopify.com/posts/sell-from-multiple-legal-entities-in-the-same-country-using-shopify-payments
and https://www.parallelcommerce.co.uk/insights/shopify-multiple-legal-entities (several
entities in one store, since 15-May-2026).
