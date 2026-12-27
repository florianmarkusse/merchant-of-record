-- The fake shop's stock is of an item, which its news names, and may go uncounted
-- (docs/design-storefront.md §4, §5).

ALTER TABLE fake_vendor.shop_fake_variant
    ADD COLUMN item text,
    ALTER COLUMN stock DROP NOT NULL;

WITH held AS (
    SELECT flavour, app, shop, variant FROM fake_vendor.shop_fake_variant
    ORDER BY flavour, app, shop, variant FOR UPDATE
)
UPDATE fake_vendor.shop_fake_variant v SET item = v.variant
FROM held
WHERE v.flavour = held.flavour AND v.app = held.app AND v.shop = held.shop
  AND v.variant = held.variant;

ALTER TABLE fake_vendor.shop_fake_variant
    ALTER COLUMN item SET NOT NULL,
    ADD CONSTRAINT shop_fake_variant_item_key UNIQUE (flavour, app, shop, item);
