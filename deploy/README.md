# Deploying BorderTabby sandbox (`sandbox.bordertabby.com`)

Built on `deploy-kit` (`~/Desktop/conventions/deploy.md`). Runs BorderTabby in
`ENVIRONMENT=test` on VPS 1 (PostgreSQL 18, Pango for WeasyPrint, nginx + TLS,
encrypted nightly backups, Telegram/Healthchecks alerts).

## Before the first deploy

1. Provision an Ubuntu VPS (2-4 GB RAM) and set `HOST` (and `DEPLOY_USER` if
   not `ubuntu`) in `deploy/deploy.py`.
2. Point A / AAAA DNS records to the VPS IP for all 6 hostnames in `DOMAINS`:
   - `sandbox.bordertabby.com`
   - `fake-psp.sandbox.bordertabby.com`
   - `shopify-demo.sandbox.bordertabby.com`
   - `bigcommerce-demo.sandbox.bordertabby.com`
   - `woo-demo.sandbox.bordertabby.com`
   - `magento-demo.sandbox.bordertabby.com`
   And a wildcard, A and AAAA, for `*.sandbox.bordertabby.com`: a merchant's own address
   is a CNAME to `to-<random>.sandbox.bordertabby.com` (`docs/design-in-shop.md` §3).
3. Ensure `.env` in the main checkout holds the required keys listed in
   `deploy/deploy.py` (`TELEGRAM_BOT_API_TOKEN`, `TELEGRAM_CHAT_ID_SENSITIVE`,
   `HEALTHCHECKS_PING_URL`, `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`,
   `SMTP_PASSWORD`, `EMAIL_FROM`).

## First-time setup

```bash
# 1. Laptop-side backup keys and pull timer (main checkout only; commit deploy/backup-*.pub)
uv run python deploy/deploy.py backup-setup

# 2. Provision the box, write /etc/mor/mor.env, and push the first deploy
uv run python deploy/deploy.py bootstrap

# 3. Generate SECRET_KEYS once on the server (never stored on the laptop)
#    ssh ubuntu@<HOST> 'printf "SECRET_KEYS=1:%s\n" "$(openssl rand -hex 32)" | sudo tee -a /etc/mor/mor.env >/dev/null'
#    Keep a copy of SECRET_KEYS in your password manager apart from the backups.

# 4. Issue the TLS certificate and switch nginx from stub to HTTPS
uv run python deploy/deploy.py cert

# 5. Migrate (including fakes), load market data, seed fake vendors, verify worker
uv run python deploy/deploy.py migrate
uv run python deploy/deploy.py load-markets
uv run python deploy/deploy.py seed
uv run python deploy/deploy.py probe

# 6. Enroll the first staff person (scan the printed TOTP QR / secret)
uv run python deploy/deploy.py enroll-staff you@bordertabby.com

# 7. Verify everything end-to-end
uv run python deploy/deploy.py status
```

## Merchants' own addresses

`mor-merchant-certs.timer` gets their certificates each minute (`merchant_certs.py`) and
keeps them in `/etc/nginx/merchant-certs/`. Why one is missing: `journalctl -u
mor-merchant-certs` and `/var/log/letsencrypt/`. To try a name again at once, delete its file
in `/etc/nginx/merchant-certs/failures/`.

## Day-to-day commands

```bash
uv run python deploy/deploy.py                # check, build TS, sync, config, restart
uv run python deploy/deploy.py migrate        # apply migrations/ and migrations_fake/
uv run python deploy/deploy.py status         # on-box + public + backup checks
uv run python deploy/deploy.py restore        # decrypt newest backup into mor_restore
```
