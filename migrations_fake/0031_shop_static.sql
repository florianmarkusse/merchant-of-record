-- Static-credential, polling-only flavour for the fake shop platform
-- (docs/design-storefront.md §10).

ALTER TYPE fake_vendor.shop_flavour ADD VALUE 'static';
ALTER TABLE fake_vendor.shop_fake_access ALTER COLUMN ends_at DROP NOT NULL;
ALTER TABLE fake_vendor.shop_fake_shop ADD COLUMN media_origin text;
