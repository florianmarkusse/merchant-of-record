# Apple Pay and Google Pay

Status: proposed on 30-Dec-2026, not built (deferred until Stripe's answer). The
owner wants both, on our own checkout host first, after 13i and the demo for possible
customers (`README.md`). What Stripe must answer first is in §5.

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
work for a person. At our own host it is one name, once, with either PSP. Stripe is our first
PSP (`design-psp-integration.md` §3), so names are registered by a call; `by_hand` below
is for a later one.

**In a shop's own page** our checkout is a frame (`design-in-shop.md` §2). Stripe then wants
[both names registered](https://docs.stripe.com/apple-pay?platform=web), the shop's own too, and
Apple Pay works there from Safari 17 on (read on 01-Jan-2027). Wallets are not offered in a
frame until the shop's name can be registered as well.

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

## 5. What Stripe must answer first

Read on 30-Dec-2026; both are for Stripe in writing, before 13j is built.

1. **May a merchant of record offer these wallets at all?** Apple refuses a website that is a
   "staged digital wallet (e.g., where a second payment transaction is conducted in order to
   complete the first transaction or where there is a substitute merchant of record in a
   transaction)" ([Apple](https://developer.apple.com/apple-pay/acceptable-use-guidelines-for-websites/)),
   and Google's [policy](https://payments.developers.google.com/terms/aup) has the same
   words. We think it is not us: the buyer buys from us, pays us once and gets our invoice,
   and nobody takes the seller's place after that. But the words are close to what we call
   ourselves, and Apple may turn Apple Pay off at any time.
   It holds at our own host as much as at a merchant's.
2. **May we register a merchant's own address in our account?** Apple's
   [terms](https://stripe.com/legal/apple-pay) know a website "branded under Your name or
   trademark", or one branded as a merchant's, run by a platform it engaged. Ours at
   `checkout.fruit.vn` is between the two: the merchant's name in the address, and us as
   the seller. At our own host, under our name, this question does not arise.

If the first is no, there are no wallets. If only the second is no, wallets are at our own
host alone, and a merchant that wants them leaves its checkout there; its storefront may
have its own address all the same.
