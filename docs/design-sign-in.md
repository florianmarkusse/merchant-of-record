# Signing in to us

Status: agreed with the owner on 30-Dec-2026. §1 to §4 are built; §5 is step 13b of
`plan-storefront.md`, §6 is a slice of its own (`README.md`).

A merchant on Shopify opens our pages inside its shop's admin, where the platform says who
is asking (`design-storefront.md` §9). One on WooCommerce, Magento or BigCommerce, or with
a storefront of ours alone, has no such place. It signs in to us.

## 1. People

- A `person` is an email address. It may have several merchants, and a merchant several
  people.
- `merchant_access` says since when a person has a merchant's pages, and until when:
  append-only, the highest number holds, with who changed it.
- Staff give the first person access, on the merchant's staff page. There is no open
  sign-up: a merchant comes into being by staff, or by a shop that installs our app.
- Whoever loses the last merchant can no longer sign in, and a session it still has shows
  nothing, as access is read on every request.

## 2. The code

```
address ──▶ known, and not too often ─▶ sign_in_code + email ─┐
        └─▶ otherwise nothing ────────────────────────────────┴─▶ the same page
code ─────▶ right, unused, in time ─▶ sign_in_session + cookie
        └─▶ otherwise the same refusal, whatever was wrong
```

- **Six digits by email, and no password**: nothing to forget, to leak or to use twice.
  Whoever reads a merchant's mail can sign in as it. That is enough while these pages
  move no money to another place; changing where payouts go will ask for more (§6).
- It works once, for 10 minutes, and ends with the third wrong answer.
- **Each request has an id of its own** in the page's address, and a code opens that one
  only. So whoever guesses at codes for an address uses up its own tries, not the
  person's.
- At most 20 codes a day for one person. That is 60 guesses in a million, for someone
  whose mailbox fills with codes meanwhile.
- **Neither page says whether we know an address**: both answers read alike, and the email
  goes out after the answer is sent, so its time tells nothing either. A mail that fails
  is logged, and the person asks for another code.

## 3. The session

- A random token in a cookie of our host alone, `HttpOnly` and `SameSite=Lax`, so that a
  link from a shop's admin arrives signed in. We keep its hash.
- It ends 14 days after signing in, however much it is used. Signing out deletes it.
- Each form's origin is checked too, signing in included.

## 4. Email

`mor.emails` sends through the conventions' `email-kit`. Prod does not start without a mail
server (`SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `EMAIL_FROM`). Outside prod
nothing leaves the machine: mail to `@example.com` is written to `logs/emails.log`, where the
code is read when trying it by hand. The buyers' emails (`README.md`, Notify) come to use
the same.

## 5. The merchant's pages

- The pages Shopify's admin shows, under `/merchant/…` with the shop in the address. A
  merchant without a shop has those that need none.
- They work without JavaScript, and a refused form comes back with what was typed.
- The person is the actor of what it changes, a kind of its own.
- A person invites and removes its colleagues.

## 6. Not decided

- **Staff**: the same sign-in. Staff approve payouts, so a second factor (an authenticator
  app) is worth it if their pages are ever on the public internet, and not needed while they
  are not. Decided at the first deploy.
- **What a merchant needs to change where its payouts go**: more than a code by email.

## 7. Rules this applies

Login sessions (`storage.md`), forms without JavaScript and refusing cross-site posts
(`web.md`), locks and not clocks (`storage.md`): a code and its tries are decided under the
row's lock.
