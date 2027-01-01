# Plan: sandbox deployment and 4-platform demos

Deploy BorderTabby in `ENVIRONMENT=test` on a VPS so prospects and staff can walk real
end-to-end orders, and stand up live demos of all four supported ecommerce platforms
(Shopify, BigCommerce, WooCommerce, Magento 2). One step per session.

## Architecture and decisions

- **Two VPSes**:
  - **VPS 1 — BorderTabby (`sandbox.bordertabby.com`, 2–4 GB RAM)**: runs only BorderTabby
    (web, worker, PostgreSQL, nginx + TLS, encrypted nightly backups, Telegram alerts) via
    `deploy-kit` (`deploy.md`). Same clean server layout we will later use for prod.
    Runs in `ENVIRONMENT=test`, which allows both `FAKE` accounts (PSP card fields, carrier
    labels/tracking, duty, bank, payout rail) and real `SANDBOX` shop accounts
    (`mor.provider_accounts`).
  - **VPS 2 — Demo Shops (`demo.bordertabby.com`, 8 GB RAM)**: runs WooCommerce, Magento 2
    (with OpenSearch and MariaDB), and the static `demo.bordertabby.com` landing page in
    Docker Compose. Isolated from BorderTabby so demo stores can be reset or rebuilt freely,
    and exercises real cross-server HTTPS and webhooks.
- **Staff sign-in guards `/staff/` and `/_fake/`**: real staff authentication
  (`design-sign-in.md` §6 — 6-digit email code + TOTP authenticator app, recording the staff
  person as `actor`), used in both sandbox and prod instead of temporary nginx basic auth.
  The fake PSP card-fields origin (`fake-psp.sandbox.bordertabby.com`) stays public so demo
  buyers can complete checkout.
- **Optional SMTP in `ENVIRONMENT=test`**: when SMTP settings are configured in `test`,
  `mor.emails` sends real mail (for staff sign-in and merchant `/merchant/` sign-in demos);
  when unset, it keeps writing to `logs/emails.log` so local dev and tests stay offline.

### Domain map

| Surface | URL | Hosted on |
|---|---|---|
| BorderTabby platform (checkout, `/merchant/`, `/shops/`, API, webhooks, `/staff/`, `/_fake/`) | `https://sandbox.bordertabby.com` | BorderTabby VPS |
| Fake PSP card fields (`FAKE_PSP_BROWSER_ORIGIN`, distinct origin for CSP) | `https://fake-psp.sandbox.bordertabby.com` | BorderTabby VPS |
| Demo landing page (links to all 4 demos + test card instructions) | `https://demo.bordertabby.com` | Demo Shops VPS |
| Shopify — merchant's store | `https://bordertabby-dev.myshopify.com` | Shopify (SaaS) |
| Shopify — hosted storefront | `https://shopify-demo.sandbox.bordertabby.com` | BorderTabby VPS |
| BigCommerce — merchant's store | `https://store-9xjtaim6qy.mybigcommerce.com` | BigCommerce (SaaS) |
| BigCommerce — hosted storefront | `https://bigcommerce-demo.sandbox.bordertabby.com` | BorderTabby VPS |
| WooCommerce — merchant's store (with `extensions/woocommerce/`) | `https://woo.demo.bordertabby.com` | Demo Shops VPS |
| WooCommerce — hosted storefront | `https://woo-demo.sandbox.bordertabby.com` | BorderTabby VPS |
| Magento 2 — merchant's store (with `extensions/magento/`) | `https://magento.demo.bordertabby.com` | Demo Shops VPS |
| Magento 2 — hosted storefront | `https://magento-demo.sandbox.bordertabby.com` | BorderTabby VPS |

Optional custom-domain demos (`design-in-shop.md` §3), if enabled:
`abroad-shopify.demo.bordertabby.com` (custom storefront host) and
`woo-checkout.demo.bordertabby.com` / `magento-checkout.demo.bordertabby.com` (custom
checkout hosts), each via CNAME to `to-<random>.sandbox.bordertabby.com`.

## Where this stands

Step 1 is done: `ENVIRONMENT=test` requires SMTP on any `https://` server (such as
`https://sandbox.bordertabby.com`) and falls back to `logs/emails.log` on local `http://`
when unset (refusing partial sets), and two-factor staff sign-in (6-digit email code +
sealed TOTP with replay protection and 12-hour sessions) guards `/staff/*` and the `/_fake/`
control panel in `test` and `prod` (opt-in via `STAFF_SIGN_IN=1` in `dev`), with
`python -m mor.staff` for CLI enrollment (`BorderTabby` / `BorderTabby Sandbox` /
`BorderTabby Dev` issuers).
**Next: step 8.**

Step 2 is done: VPS 1 (`159.195.147.238`, Debian 13, 4 GB RAM) is live at
`https://sandbox.bordertabby.com` (`HOST` and `HOST_IPV6` set in `deploy/deploy.py`,
`enroll-staff` fixed to pass `enroll` to `mor.staff`), with PostgreSQL 18 migrated (main +
fakes), market data loaded, fake vendors seeded, 6-domain Let's Encrypt TLS, staff
enrolled (`florian.markusse@bordertabby.com`, `alex.bui@bordertabby.com`) with live OVH
SMTP + TOTP sign-in verified, encrypted backups created and pulled to the laptop
(`deploy.py status` all green), and an end-to-end checkout verified on
`https://sandbox.bordertabby.com`.

Steps 3a and 3b are done: `deploy/demo_shops/` (README there) runs WooCommerce, Magento 2
(Mage-OS 4.2.0, which needs no Adobe account) and the landing page behind nginx in Docker
Compose on VPS 2 (`159.195.146.90`, Debian 13, 8 GB RAM) with SSH hardening, ufw, Let's
Encrypt TLS for `demo.bordertabby.com`, `woo.demo.bordertabby.com`, and
`magento.demo.bordertabby.com` (all answering 200 over HTTPS), and a daily
`demo-shops-cert.timer` with Telegram `OnFailure=` alerts.

Step 4 is done: `woocommerce` app registered and `woo.demo.bordertabby.com` connected
(`Pasar Threads`, `mer_01a2ce0b588f7abfa2c73740d8547d0c`, `ship-from` VN, default origin
VN + maker + boxes, approved with slug `woo-demo`, 4 products / 19 variants synced and
classified, `https://woo-demo.sandbox.bordertabby.com` live). Configured
`bordertabby_selling_key` and `bordertabby_write_key` in WooCommerce and enabled
`once_taken` order copies. Verified end-to-end across VPS 1 and VPS 2: catalog sync,
hosted storefront checkout (SG), in-shop "Buy from abroad" checkout (TH DDP), order copy
creation (`orders@bordertabby.com`, merchant totals, stock deduction, automatic label
booking), cancellation + stock restoration, and merchant sign-in at
`https://sandbox.bordertabby.com/merchant/` (`florian.markusse@bordertabby.com`).

Step 5 is done: created the read-only `BorderTabby` OAuth 1.0a integration in Magento on
VPS 2 (with `Magento_Backend::store`, `Magento_Catalog::products`,
`Magento_Catalog::attributes_attributes`, `Magento_Catalog::catalog_inventory`,
`Magento_InventorySalesApi::stock`), registered `magento` and connected
`magento.demo.bordertabby.com` (`Pasar Threads Magento`,
`mer_01a2ce2864b67f84a87539828c9f5868`, `ship-from` VN, default origin VN + maker + boxes,
approved with slug `magento-demo`, 4 products / 19 variants synced and classified,
`https://magento-demo.sandbox.bordertabby.com` live). Found and fixed three real-world
Magento sync bugs in `src/mor/shops/magento.py` (with regression tests in
`tests/shops/test_magento.py` and updated `docs/design-storefront.md` §12):
`/V1/inventory/stock-resolver/website/{code}` returns a `{"stock_id": ...}` object rather
than a bare integer, product lists and configurable children omit
`extension_attributes.stock_item` (so `/V1/stockItems/{sku}` is now fetched for
`manage_stock` and `is_in_stock`), and `/V1/configurable-products/{sku}/children` includes
disabled children (`status` 2), which are now skipped. Configured encrypted `selling_key`
and `write_key` in Magento and enabled `once_taken` order copies. Verified end-to-end
across VPS 1 and VPS 2: catalog sync (including `manage_stock = false` → untracked and
disabled configurable child skipped), hosted storefront checkout (SG), in-shop "Buy from
abroad" checkout (TH DDP), MSI stock reservations (`TEE-IND-S` 40 → 39, `HOOD-FOR-M`
25 → 24), order copy creation (`orders@bordertabby.com`, exact merchant totals, automatic
label booking), cancellation + MSI stock compensation (`HOOD-FOR-M` 24 → 25), and merchant
sign-in access at `https://sandbox.bordertabby.com/merchant/`
(`florian.markusse@bordertabby.com`).

Step 6 is done. Both shops are connected, approved, set up as the
Magento demo (VN origin, maker, boxes) and live, each with the 4 products / 19 variants of
`deploy/demo_shops/shared/products.json` beside the store's own samples, which stay
unclassified:

- **Shopify** (`Pasar Threads Shopify`, `mer_01a2ce79f74b70f99e69e9731d7b2902`, VND): app
  `shopify` in `signed_key` mode, app version `bordertabby-5` at Shopify points to the
  sandbox. Its public key `mor-1` is now the server's, so the laptop's `mor_sandbox` can no
  longer reach that store. The embedded app opens and a second comparison differs in
  nothing.
- **BigCommerce** (`Pasar Threads BigCommerce`, `mer_01a2ce79f5b977dca60931b8f67c3c23`,
  store hash `9xjtaim6qy`, EUR, prices include tax): a trial store that ends around
  15-Jan-2027, with a read-only key, a write key and `once_confirmed` order copies. The
  copies were tried through the adapter alone (orders 100 and 101, both cancelled).

Verified end-to-end on both: stock to storefront, a paid checkout to SG, merchant sign-in
(`florian.markusse@bordertabby.com`), and confirming with its label as a PDF, for Shopify
inside its admin. At BigCommerce the order copy (order 102, EUR 19.95 exactly) followed the
order's cancellation, and a comparison differs in 0 of 17 products. Shopify's main menu
links to the hosted storefront ("Buy from abroad").

`orders@bordertabby.com` is a real mailbox now, and got no mail when order 102 was
cancelled.

Step 7 is done. `https://demo.bordertabby.com` links all four shops and their storefronts,
with the Shopify store's password and the test cards (`tests/deploy/test_demo_shops.py`
holds the links to our domains and the cards to the fake PSP's). All four are walked from
the storefront to a label on `/merchant/` and `/staff/shipments`, and the three that keep
order copies have theirs. The sandbox serves the fake PSP's card form: its host fits the
storefronts' pattern, and `mor.web.hosts` takes it first. The backup of 01-Jan-2027 restores on
the laptop, and a failure alert can be sent from the server.

What is as it is on the demos:

- BigCommerce's own store shows visitors "coming soon" and asks for a preview code. The
  landing page says so; its storefront with us is open.
- The Market Tote is for sale on none of the four: its HS code gives no category.
- BigCommerce sends `orders@bordertabby.com` no mail when a copy is made (order 103) or
  cancelled (order 102).

Step 8 is under way. The certificate job and the nginx blocks are on VPS 1, and the job runs
clean each minute. `abroad-shopify.demo.bordertabby.com` is asked for as the Shopify demo's
storefront. Left, in this order:

- DNS, by the user: `*.sandbox.bordertabby.com` (A `159.195.147.238`, AAAA
  `2a0a:4cc0:c1:c6f6:e817:d7ff:febe:6c6c`), and `abroad-shopify.demo.bordertabby.com` CNAME
  `to-7mcoplpjbdd2zxg46d6wgvvx62.sandbox.bordertabby.com`.
- Ask for `woo-checkout.demo.bordertabby.com` as the WooCommerce demo's checkout
  (`/merchant/shop_01a2ce0ccdfe7016bc756de6087a07eb/address`), then its CNAME, which that
  page names.
- Certificates, redirects and a checkout on each, then the landing page, the README, and
  this plan goes.

For step 8:

- The landing page is a plain file on VPS 2: copy `deploy/demo_shops/landing/` to
  `/opt/demo-shops/deploy/demo_shops/landing/`, nothing to restart.
- Walk a checkout on a custom host with the card form, typing a test card: the form comes
  from `fake-psp.sandbox.bordertabby.com`, and a page that fails to load it still shows
  "Continue to payment", so a paid order alone does not prove the form.

How it is done, and what went wrong before:

- The user types secrets into a command on the server by themselves; the agent never
  reads them, and reloads a page that shows one before it takes a screenshot.
- Webhook addresses cannot be changed in Shopify's version form, only with `shopify app
  deploy --allow-updates` on a copy of `extensions/shopify/shopify.app.toml` with the
  sandbox's address and the app's id (`python -m mor.shops show shopify`).
- Chrome's window has to stay visible: with the screen locked, Shopify's admin stops
  loading and screenshots time out. A page inside BigCommerce's control panel is an
  iframe, which the tools reach only when it is opened by its own address.
- The exit code of the checks is read from the checks, never through `tail`.

## Steps

### 1. Optional SMTP in `test` and staff sign-in (email code + TOTP)

Tier: heavy — public-facing staff authentication, sealed TOTP secrets, and protecting `/staff/` and `/_fake/`.

- Update `mor.config._smtp` so `ENVIRONMENT=test` uses SMTP when `SMTP_*` env vars are set
  and falls back to `None` (logging to `logs/emails.log`) when unset. `ENVIRONMENT=prod`
  still requires them; `ENVIRONMENT=dev` still never sends mail.
- Implement staff sign-in (`design-sign-in.md` §6): staff access records, sealed TOTP
  authenticator secrets (`mor.sealed`) with replay protection per time step, CLI/enrollment
  for the first staff person, 6-digit email code + TOTP login flow, session cookie, and
  recording the signed-in staff person as `actor`.
- Require a staff session on `/staff/*` and the `/_fake/` control panel outside `dev` (or
  when staff auth is active), while keeping the fake PSP card-fields endpoints public for
  buyer checkouts and keeping local `dev` and tests working smoothly. Update
  `design-sign-in.md` §6 once built.

Done.

### 2. BorderTabby sandbox VPS deploy (`sandbox.bordertabby.com`)

Tier: heavy — first server deploy, `deploy-kit` setup, nginx/TLS, systemd units, secrets, backups and alerts.

- Build `deploy/deploy.py` on `deploy-kit` (`VpsDeployConfig`, `remote-bootstrap.sh` with
  PostgreSQL 18, Pango for WeasyPrint, nginx, TLS for `sandbox.bordertabby.com`,
  `fake-psp.sandbox.bordertabby.com` and `*.sandbox.bordertabby.com`), systemd units for web
  and worker (`uv run --no-sync`), encrypted nightly backups, Healthchecks/Telegram alerts,
  and `sql_checks` for late / not-arrived payouts (`design-payouts.md` §6).
- Include nginx request limits, default server refusing unknown hosts, and the internal-only
  `GET /hosts/certificate?domain=` route if on-demand TLS for custom domains is wired here.
- User provisions VPS 1 and DNS records; bootstrap, deploy `ENVIRONMENT=test` with its own
  `SECRET_KEYS`, migrate (including fakes), load market data, seed fake PSP/carrier/duty/
  bank/rail accounts, enroll the first staff person, and verify an end-to-end checkout on
  `https://sandbox.bordertabby.com`.

Done.

### 3a. Demo shops stack, built and proven on the laptop

Tier: standard — Docker Compose stack for WooCommerce, Magento 2 and static landing page behind HTTPS.

- `deploy/demo_shops/`: Docker Compose, nginx, a control script (`shops.py`) and setup
  scripts for both shops with synthetic apparel products and our extensions, and the static
  landing page with test-card instructions.
- Try the extensions' order copies, stock, emails and cart form on the local shops.

Done.

### 3b. Demo shops on VPS 2 (`demo.bordertabby.com`)

Tier: standard — first deploy of the stack to its server, its certificate and its renewal.

- User provisions VPS 2 (8 GB RAM) and DNS (`demo.bordertabby.com`,
  `woo.demo.bordertabby.com`, `magento.demo.bordertabby.com`); bring up the stack as its
  README says, get the certificate, and verify both stores load over HTTPS.
- Run `shops.py cert` on a timer that alerts when it fails (`deploy.md`), and keep SSH and
  the firewall as on VPS 1.

Done.

### 4. Connect and verify the WooCommerce demo

Tier: standard — live verification of CLI onboarding, catalog sync, hosted storefront, in-shop checkout and order copies.

- Register WooCommerce (`add-woocommerce`), connect `woo.demo.bordertabby.com`
  (`connect-woocommerce`), approve the demo merchant, classify products, and take
  `https://woo-demo.sandbox.bordertabby.com` live.
- Configure `extensions/woocommerce/` with the extension key and write key, enable
  `in_shop_too` + `once_taken`, and verify end-to-end: catalog sync, hosted storefront
  checkout, in-shop "Buy from abroad" checkout, order copy + stock deduction + cancellation,
  and merchant sign-in at `https://sandbox.bordertabby.com/merchant/`.
- Fix any real-world bugs found (with tests that fail first).

Done.

### 5. Connect and verify the Magento 2 demo

Tier: standard — first live Magento 2 verification of OAuth 1.0a sync, MSI stock, extension checkout and order copies.

- Create a Magento Integration, register and connect `magento.demo.bordertabby.com`
  (`add-magento`, `connect-magento`), approve the demo merchant, classify products, and take
  `https://magento-demo.sandbox.bordertabby.com` live.
- Verify the open Magento items in `design-storefront.md` §12 and `design-in-shop.md` §6:
  disabled configurable options (`status` 2), `manage_stock` off in product lists, MSI stock
  reservations through the whole flow (tried on the extension alone in 3a), hosted + in-shop
  checkout, order copy + cancellation, and merchant sign-in.
- Fix any real-world bugs found (with tests that fail first).

Done.

### 6. Connect and verify the Shopify and BigCommerce SaaS demos

Tier: standard — connecting both SaaS stores to `sandbox.bordertabby.com` and first live BigCommerce verification.

- **Shopify**: update `bordertabby-dev.myshopify.com`'s app URLs to
  `https://sandbox.bordertabby.com` (replacing the old local tunnel), connect and sync,
  approve the demo merchant, take `https://shopify-demo.sandbox.bordertabby.com` live, link
  from the store's announcement bar/menu, and verify the embedded admin app, checkout, and
  label download.
- **BigCommerce**: user opens a BigCommerce sandbox/trial store with synthetic apparel
  products; register and connect (`add-bigcommerce`, `connect-bigcommerce`), verify the open
  items in `design-storefront.md` §12 and `design-in-shop.md` §6 (`weight_units`,
  `POST /v2/orders` address/country validation, `GET /v2/orders?email=…` pagination/204,
  zero customer emails), take `https://bigcommerce-demo.sandbox.bordertabby.com` live, and
  verify hosted storefront checkout, `RECORDS_ONLY` order copy + cancellation, and merchant
  sign-in.
- Fix any real-world bugs found (with tests that fail first).

Done.

### 7. Polish `demo.bordertabby.com` and end-to-end walkthrough

Tier: light — updating landing page links, walkthrough notes and verifying all 4 demos.

- Update `https://demo.bordertabby.com` with live links to all 4 stores, their hosted
  storefronts, and test-card instructions.
- Walk all 4 demos end-to-end (browse → cart → checkout → fake PSP payment → order in
  `/merchant/` and `/staff/` → fake carrier label → order copy in shop) and verify backups
  and alerts on the BorderTabby VPS.

Done.

### 8. Custom merchant domains on the demos (`design-in-shop.md` §3)

Tier: standard — wiring on-demand TLS for custom hosts and proving DNS verification end-to-end.

- Certificates for merchants' own names on the BorderTabby VPS, by certbot and a job each
  minute (`deploy/merchant_certs.py`), with wildcard `*.sandbox.bordertabby.com` A/AAAA
  records for the `to-<random>.sandbox.bordertabby.com` CNAME targets.
- Attach custom domains to at least one hosted storefront demo (e.g.
  `abroad-shopify.demo.bordertabby.com`) and one in-shop checkout demo (e.g.
  `woo-checkout.demo.bordertabby.com`), verify DNS verification (`host_look`), automatic
  TLS issuance, redirects, and end-to-end checkout on the custom host.
- Update `https://demo.bordertabby.com` and `docs/README.md`, then delete this plan.
