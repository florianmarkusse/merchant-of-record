-- Carts of a fake shop's buyers, and our extension there (docs/design-in-shop.md §2).

ALTER TABLE fake_vendor.shop_fake_shop ADD COLUMN extension_key text;

-- `asked` is a request we gave no answer to yet, sent again as it is under the same
-- `request`. `checkout` is ours, until it is paid or over.
CREATE TABLE fake_vendor.shop_fake_cart (
    id text PRIMARY KEY,
    flavour fake_vendor.shop_flavour NOT NULL,
    app text NOT NULL,
    shop text NOT NULL,
    lines text NOT NULL,
    request text,
    asked text,
    checkout text,
    CHECK (asked IS NULL OR request IS NOT NULL),
    FOREIGN KEY (flavour, app, shop)
        REFERENCES fake_vendor.shop_fake_shop (flavour, app, shop)
);
