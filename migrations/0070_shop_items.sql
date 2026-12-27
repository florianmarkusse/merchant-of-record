-- Shopify, and stock by the item a platform counts it of (docs/design-storefront.md §4,
-- §5): Shopify's stock news names that and not the variant.

ALTER TYPE public.shop_platform ADD VALUE 'shopify';

ALTER TABLE public.variant
    ADD COLUMN platform_item_id text CHECK (platform_item_id <> ''),
    -- Empty: the shop does not count it.
    ALTER COLUMN stock DROP NOT NULL;

-- The only shops yet are the fake's, where the variants there were became their own
-- items (migrations_fake/0024).
WITH synced AS (
    SELECT id FROM public.variant WHERE platform_variant_id IS NOT NULL
    ORDER BY id FOR UPDATE
)
UPDATE public.variant v SET platform_item_id = v.platform_variant_id
FROM synced WHERE v.id = synced.id;

ALTER TABLE public.variant
    ADD CONSTRAINT variant_platform_item_key UNIQUE (connection_id, platform_item_id),
    DROP CONSTRAINT variant_platform_check,
    ADD CONSTRAINT variant_platform_check CHECK (
        num_nonnulls(connection_id, platform_variant_id, platform_item_id) IN (0, 3)
    );

-- Stock changed of an item no variant we know has.
ALTER TABLE public.shop_stock_unmatched
    RENAME COLUMN platform_variant_id TO platform_item_id;
ALTER TABLE public.shop_stock_unmatched
    RENAME CONSTRAINT shop_stock_unmatched_platform_variant_id_check
    TO shop_stock_unmatched_platform_item_id_check;
ALTER INDEX public.shop_stock_unmatched_variant RENAME TO shop_stock_unmatched_item;
