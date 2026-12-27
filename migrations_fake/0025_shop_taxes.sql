-- Whether the fake shop's prices include tax (docs/design-storefront.md §4).

ALTER TABLE fake_vendor.shop_fake_shop
    ADD COLUMN taxes_included boolean NOT NULL DEFAULT false;
ALTER TABLE fake_vendor.shop_fake_shop ALTER COLUMN taxes_included DROP DEFAULT;
