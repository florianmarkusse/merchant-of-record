-- What the fake shop counts, for variants of one product or of several
-- (docs/design-storefront.md §3).
ALTER TABLE fake_vendor.shop_fake_pool DROP COLUMN product;
