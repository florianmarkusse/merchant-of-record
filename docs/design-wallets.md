# Apple Pay and Google Pay

Status: proposed on 30-Dec-2026, not built, for step 13j of `plan-storefront.md`. The
owner wants both; the design waits for the owner's answers under §5.

## 1. What a wallet is to us

One more way to pay on the checkout's payment step, by a card kept in the buyer's phone. The
buyer has given its address and seen the total by then, so the wallet gives us neither:
no "express" button in the cart, as our price needs the address first.

The button comes from the PSP's script and pays inside the PSP's component, as the card
fields do (`design-payments.md` §4, Card fields). We see no card number. The
outcome comes from the PSP, never from the browser. After that a wallet payment is a card
payment: the same capture, refund, dispute and settlement.

It needs JavaScript, https and a device that has the wallet. A buyer without them sees card
and QR as today: the button only ever adds a way.

## 2. Each name must be registered

A wallet works only at names registered for it, each subdomain by itself. How differs, and
decides how much of this can be automatic (docs read on 30-Dec-2026):

| | Apple Pay | Google Pay |
|---|---|---|
| Stripe | [a call per name](https://docs.stripe.com/api/payment_method_domains), under our account | the same call: its answer has a status for each wallet |
| Adyen | [a call per name](https://docs.adyen.com/api-explorer/Management/3/post/merchants/(merchantId)/paymentMethodSettings/(paymentMethodId)/addApplePayDomains), and [a file of theirs](https://docs.adyen.com/payment-methods/apple-pay/web-drop-in) served at each name | [by hand in Google's console](https://docs.adyen.com/payment-methods/google-pay/web-drop-in), or a signed token that Google must allow us to use |

Google [takes no wildcard](https://developers.google.com/pay/api/web/guides/test-and-deploy/publish-your-integration)
and reviews a website's integration, so through Adyen each merchant's own checkout address is
work for a person. At our own host it is one name, once, with either PSP. This is a
point for Stripe in choosing the PSP (`design-psp-integration.md`).

## 3. What we would build

- **`PaymentMethod` gets `apple_pay` and `google_pay`**, in an account's `methods` as the
  others are. Which PSP offers them is data, never a branch.
- **A capability of a PSP account: how names are registered**, `by_call` or `by_hand`. The
  port gets `register_name(account, name)`, which gives a status per wallet, or why
  not. Registering a name twice is the same as once, so it needs no other guard.
- **A table of names per PSP account and wallet**: `wanted`, `registered`, `refused`. Our own
  host has rows from the start; a merchant's checkout address gets them as it starts to
  serve (a fact, `host_serving`, and one effect consumer). With `by_hand` a staff page
  lists what is wanted, and a person says when it is done.
- **The page offers a wallet only at a host where it is registered** for the account that
  routing picks. Elsewhere it is not shown, so nobody sees a button that fails.
- **A file a PSP wants at `/.well-known/`** is served by our own and the checkouts' app.
- **The fake PSP** offers both wallets under either capability: a button in its component
  that approves, declines or is closed, and a register call that can refuse, fail and
  lose its answer. The browser suite pays with it.

## 4. What only a real PSP shows

The real buttons, on a real iPhone and Android phone, at a real https name. All of §3 can be
built and tested before that. The PSP module, its CSP origins and its script come
with the first PSP we sign with.

## 5. Open, for the owner

1. **Our own host first?** Recommended: yes. Wallets then work for every merchant without an
   address of its own, and with either PSP. Those with one follow by the same table.
2. **May we register names that belong to merchants, as their seller?** The PSP must confirm
   it, for Apple's and Google's terms. Asked together with the other questions for a PSP
   (`design-psp-integration.md` §10). If not, a merchant with its own checkout address has
   to choose between that and wallets.
3. **When?** Recommended: after 13i, or once the first PSP is chosen if that is sooner. Before
   a PSP the fake shows the flow, but no buyer gains from it.
