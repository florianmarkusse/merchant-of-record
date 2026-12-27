-- What a product of the fake shop says beside its price and stock, and the answer of a
-- platform that is asked too often (docs/design-storefront.md §5, §10).

ALTER TYPE fake_vendor.shop_fault_kind ADD VALUE 'rate_limited';

ALTER TABLE fake_vendor.shop_fake_product
    ADD COLUMN locale text NOT NULL DEFAULT 'en',
    ADD COLUMN option_names text[] NOT NULL DEFAULT '{}',
    ADD COLUMN image_urls text[] NOT NULL DEFAULT '{}';
ALTER TABLE fake_vendor.shop_fake_product
    ALTER COLUMN locale DROP DEFAULT,
    ALTER COLUMN option_names DROP DEFAULT,
    ALTER COLUMN image_urls DROP DEFAULT;

ALTER TABLE fake_vendor.shop_fake_variant
    DROP COLUMN title,
    ADD COLUMN position integer NOT NULL DEFAULT 0 CHECK (position >= 0),
    ADD COLUMN option_values text[] NOT NULL DEFAULT '{}',
    ADD COLUMN origin_country text,
    ADD COLUMN hs_code text;
ALTER TABLE fake_vendor.shop_fake_variant
    ALTER COLUMN position DROP DEFAULT,
    ALTER COLUMN option_values DROP DEFAULT;
