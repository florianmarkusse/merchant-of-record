# Signing in to us

Status: agreed with the owner on 30-Dec-2026. §1 to §5 are built; §6 is a slice of its own
(`README.md`).

A merchant on Shopify opens our pages inside its shop's admin, where the platform says who
is asking (`design-storefront.md` §9). One on WooCommerce, Magento or BigCommerce, or with
a storefront of ours alone, has no such place. It signs in to us.

## 1. People

- A `person` is an email address. It may have several merchants, and a merchant several
  people.
- `merchant_access` says since when a person has a merchant's pages, and until when:
  append-only, the highest number holds, with who changed it.
- Staff give the first person access, on the merchant's staff page, and that person its
  colleagues (§5). There is no open sign-up: a merchant comes into being by staff, or by a shop that installs our app.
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

`mor.emails` sends through the conventions' `email-kit`. Prod and any `https://` `test`
server do not start without a mail server (`SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`,
`SMTP_PASSWORD`, `EMAIL_FROM`). On local `http://` `test`, SMTP is optional: when all five
settings are given, mail goes out over SMTP; when none are set, mail is written to
`logs/emails.log` so local runs and browser tests stay offline (a partial set is refused at
startup). In `dev`, nothing leaves the machine. The buyers' emails (`README.md`, Notify)
come to use the same.

## 5. The merchant's pages

- **The same handlers serve both addresses**, `/shops/{app_id}/…` in a shop's admin and
  `/merchant/{place}/…` here. `mor.web.shop_session.visitor_of` alone tells them apart:
  the platform's signed session there, our cookie here.
- **`place` is a shop** (`shop_…`), as a merchant may have several, or a merchant that never
  had one (`mer_…`). The latter has the pages that need no shop: products, orders,
  defaults, boxes and people. Once it has a shop, that address leads to `/merchant`.
- Another merchant's address is answered as one that does not exist.
- **Access is read again under the merchant's lock** before a form writes, so nothing is
  written by someone whose access ended while the form waited.
- They work without JavaScript. A refused form is its own page again, with why and what was
  typed, in the shop's admin too.
- The person is the actor of what it changes, a kind of its own (`person`).
- **People** (`mor.web.shop_people`): a person adds and removes colleagues, for all of the
  merchant's shops. Nobody removes themselves, so a merchant that has someone keeps
  someone, also when two remove each other at once. Adding sends no email: the page says
  where the colleague signs in. A shop's admin has no such page.
- **A shop that needs connecting again** keeps its pages here, as they read what we have.
  One that uninstalled our app has none: its address says to write to us. So its merchant
  cannot see the orders and labels it still has, at either address
  (`design-in-shop.md` §7).

## 6. Staff sign-in (and what remains undecided)

- **Staff (`mor.staff`, `mor.web.staff_sign_in`)**: built. Required in `test` and `prod`
  (and opt-in in `dev` via `STAFF_SIGN_IN=1`), guarding `/staff/*` and the `/_fake/`
  control panel (`GET /_fake/` and `POST /_fake/sandbox/*`) while keeping the fake PSP's
  buyer-facing endpoints (`/js/fields.js`, `/fields/{secret}`, `/pay/{payment_id}`) public.
  - Access is append-only in `staff_access` (same highest-number pattern as
    `merchant_access`), checked on every request so revoking access locks a staff person
    out immediately.
  - Enrollment is from the CLI (`python -m mor.staff enroll <email> [--rotate-totp]`,
    `revoke <email>`, `list`), sealing a 20-byte RFC 6238 TOTP secret with `mor.sealed`
    (`staff_totp`) and printing the Base32 secret, `otpauth://` URI (labelled per
    environment: `BorderTabby`, `BorderTabby Sandbox`, `BorderTabby Dev`) and a terminal QR
    code.
  - Signing in at `/staff/sign-in` asks for an email address (never revealing whether it is
    staff), sends a 6-digit email code (10-minute lifetime, 3 tries, max 20/day), and on
    `/staff/sign-in/{code_id}` verifies **both** the email code and a 6-digit TOTP code
    (±1 step clock-skew window) under row locks, recording `last_used_step` on `staff_totp`
    to prevent replay within the window.
  - Staff sessions live in their own `staff_session` table and cookie (`__Host-staff` on
    HTTPS, `staff` on HTTP; `HttpOnly`, `SameSite=Lax`, 12-hour lifetime), so a 1-factor
    merchant session can never open `/staff/*`. Every staff write records
    `Actor(ActorKind.STAFF, ActorId(str(person.id)))`.
- **What a merchant needs to change where its payouts go**: still undecided — more than a
  code by email.

## 7. Rules this applies

Login sessions (`storage.md`), forms without JavaScript and refusing cross-site posts
(`web.md`), locks and not clocks (`storage.md`): a code and its tries are decided under the
row's lock.
