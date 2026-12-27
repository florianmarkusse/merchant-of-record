-- How a shop looks, for its merchant's storefront (docs/design-storefront.md §6).

ALTER TYPE public.consumer_name ADD VALUE 'shop_brand_read';

-- Both empty: not read yet, or the shop has none.
ALTER TABLE public.shop_connection
    ADD COLUMN brand_logo_url text CHECK (brand_logo_url LIKE 'https://%'),
    ADD COLUMN brand_color text CHECK (brand_color ~ '^#[0-9a-f]{6}$'),
    -- Nothing of it is left once the shop's data was deleted.
    ADD CONSTRAINT shop_connection_brand_forgotten_check CHECK (
        forgotten_at IS NULL OR num_nonnulls(brand_logo_url, brand_color) = 0
    );
