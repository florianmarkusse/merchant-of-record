-- How the fake shop looks (docs/design-storefront.md §6).

ALTER TYPE fake_vendor.shop_fault_operation ADD VALUE 'brand';
ALTER TABLE fake_vendor.shop_fake_shop
    ADD COLUMN logo_url text,
    ADD COLUMN color text;
