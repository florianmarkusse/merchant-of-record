# Demo shops (`demo.bordertabby.com`)

WooCommerce, Magento 2 (Mage-OS, the community build of Magento Open Source) and the
landing page, behind nginx in Docker Compose. The laptop and VPS 2 run the same files;
only the certificate and the address nginx listens on differ. The shops hold synthetic
products only, and send no email.

## On the laptop

```bash
python3 deploy/demo_shops/shops.py up        # build and start, on 127.0.0.1 ports 80 and 443
python3 deploy/demo_shops/shops.py install   # install both shops, or bring them up to date
python3 deploy/demo_shops/shops.py down      # stop, keeping the data
python3 deploy/demo_shops/shops.py reset     # delete both shops' data
```

The certificate is self-signed, and the names do not point here, so say where they are:

```bash
curl -k --resolve woo.demo.bordertabby.com:443:127.0.0.1 https://woo.demo.bordertabby.com/
```

`state/` (git-ignored) holds the generated passwords, the certificate and the folders the
images are built from. The admin of both shops is `demo-admin`, at `/wp-admin/` and
`/admin/`; the passwords are in `state/passwords.env`. Magento also asks for a code: add
`MAGENTO_ADMIN_TOTP_SECRET` from that file to an authenticator app. They belong to the
shops' data: delete that file only after `reset`.

After a change to `extensions/`, `products.json` or a `setup.sh`: `up`, then `install`. A
product that is already in a shop is kept as it is.

## On VPS 2

Needs 8 GB RAM, Docker with its compose plugin, a checkout of `deploy/demo_shops/` and
`extensions/` side by side as in this repo, and DNS for the three names.

```bash
python3 deploy/demo_shops/shops.py up --public
python3 deploy/demo_shops/shops.py install
python3 deploy/demo_shops/shops.py cert <email>   # also renews; run it on a schedule
```
