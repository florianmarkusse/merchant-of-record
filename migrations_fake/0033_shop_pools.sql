-- What the fake shop counts, for one variant of a product or several
-- (docs/design-storefront.md §3).

CREATE TABLE fake_vendor.shop_fake_pool (
    flavour fake_vendor.shop_flavour NOT NULL,
    app text NOT NULL,
    shop text NOT NULL,
    product text NOT NULL,
    item text NOT NULL,
    stock integer, -- empty: not counted
    PRIMARY KEY (flavour, app, shop, item)
);

INSERT INTO fake_vendor.shop_fake_pool (flavour, app, shop, product, item, stock)
SELECT v.flavour, v.app, v.shop, v.product, v.item, v.stock
FROM fake_vendor.shop_fake_variant v
JOIN fake_vendor.shop_fake_product p
  ON p.flavour = v.flavour AND p.app = v.app AND p.shop = v.shop
  AND p.product = v.product
WHERE p.shared_stock IS NULL
ORDER BY v.flavour, v.app, v.shop, v.item;

INSERT INTO fake_vendor.shop_fake_pool (flavour, app, shop, product, item, stock)
SELECT flavour, app, shop, product, 'product-' || product, shared_stock
FROM fake_vendor.shop_fake_product
WHERE shared_stock IS NOT NULL
ORDER BY flavour, app, shop, product;

ALTER TABLE fake_vendor.shop_fake_variant
    DROP CONSTRAINT shop_fake_variant_item_key;

WITH held AS (
    SELECT v.flavour, v.app, v.shop, v.variant FROM fake_vendor.shop_fake_variant v
    ORDER BY v.flavour, v.app, v.shop, v.variant FOR UPDATE
)
UPDATE fake_vendor.shop_fake_variant v
SET item = coalesce(
    (SELECT 'product-' || p.product FROM fake_vendor.shop_fake_product p
     WHERE p.flavour = v.flavour AND p.app = v.app AND p.shop = v.shop
       AND p.product = v.product AND p.shared_stock IS NOT NULL),
    v.item
)
FROM held
WHERE v.flavour = held.flavour AND v.app = held.app AND v.shop = held.shop
  AND v.variant = held.variant;

ALTER TABLE fake_vendor.shop_fake_variant
    DROP COLUMN stock,
    ADD CONSTRAINT shop_fake_variant_pool_fkey
        FOREIGN KEY (flavour, app, shop, item)
        REFERENCES fake_vendor.shop_fake_pool (flavour, app, shop, item);

ALTER TABLE fake_vendor.shop_fake_product DROP COLUMN shared_stock;
