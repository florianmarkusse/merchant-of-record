-- Reading a shop's products (docs/design-storefront.md §5): one read per product at a
-- time, and a full comparison that finds what a lost webhook left out.

ALTER TYPE public.product_state ADD VALUE 'removed';
ALTER TYPE public.aggregate_type ADD VALUE 'product';
ALTER TYPE public.aggregate_type ADD VALUE 'catalog_run';
ALTER TYPE public.message_type ADD VALUE 'product_doubted';
ALTER TYPE public.message_type ADD VALUE 'product_variants_added';
ALTER TYPE public.message_type ADD VALUE 'shop_stock_unmatched';
ALTER TYPE public.message_type ADD VALUE 'catalog_page_due';
ALTER TYPE public.message_type ADD VALUE 'catalog_run_due';
ALTER TYPE public.consumer_name ADD VALUE 'shop_product_read';
ALTER TYPE public.consumer_name ADD VALUE 'shop_stock_match';
ALTER TYPE public.consumer_name ADD VALUE 'catalog_page_read';
ALTER TYPE public.consumer_name ADD VALUE 'catalog_run_start';

CREATE TYPE public.catalog_run_state AS ENUM ('running', 'finished', 'stopped', 'replaced');

-- One comparison of a shop's whole catalog with ours. `next_page` is the platform's own
-- mark of where the next page starts, empty before the first and after the last.
CREATE TABLE public.catalog_run (
    id uuid PRIMARY KEY,
    connection_id uuid NOT NULL REFERENCES public.shop_connection (id),
    number integer NOT NULL CHECK (number >= 1),
    state public.catalog_run_state NOT NULL,
    pages integer NOT NULL CHECK (pages >= 0),
    next_page text CHECK (next_page <> ''),
    listed integer NOT NULL CHECK (listed >= 0),
    differing integer NOT NULL CHECK (differing >= 0),
    missing integer NOT NULL CHECK (missing >= 0),
    started_at timestamp with time zone NOT NULL,
    ended_at timestamp with time zone,
    actor_kind public.actor_kind NOT NULL,
    actor_id text NOT NULL,
    UNIQUE (connection_id, number),
    CONSTRAINT catalog_run_ended_check CHECK ((ended_at IS NULL) = (state = 'running'))
);

CREATE UNIQUE INDEX catalog_run_one_running ON public.catalog_run (connection_id)
    WHERE state = 'running';

-- A product a shop named to us, from before we read it: its id is the `product`'s once
-- it is read. `read_digest` is of what we read last, empty while the shop has none.
CREATE TABLE public.shop_product (
    id uuid PRIMARY KEY,
    connection_id uuid NOT NULL REFERENCES public.shop_connection (id),
    platform_product_id text NOT NULL CHECK (platform_product_id <> ''),
    read_digest text CHECK (read_digest ~ '^[0-9a-f]{64}$'),
    seen_in uuid REFERENCES public.catalog_run (id),
    named_at timestamp with time zone NOT NULL,
    UNIQUE (connection_id, platform_product_id),
    UNIQUE (id, connection_id)
);

-- The platform's id moves there. Nothing wrote these columns yet.
ALTER TABLE public.product
    DROP CONSTRAINT product_platform_check,
    DROP CONSTRAINT product_platform_key,
    DROP COLUMN platform_product_id,
    DROP COLUMN platform_version,
    ADD CONSTRAINT product_shop_product_fkey
        FOREIGN KEY (id, connection_id)
        REFERENCES public.shop_product (id, connection_id);

-- Stock changed of a variant we do not know yet.
CREATE TABLE public.shop_stock_unmatched (
    inbox_id uuid PRIMARY KEY REFERENCES public.shop_inbox (id),
    connection_id uuid NOT NULL REFERENCES public.shop_connection (id),
    platform_variant_id text NOT NULL CHECK (platform_variant_id <> ''),
    recorded_at timestamp with time zone NOT NULL
);

CREATE INDEX shop_stock_unmatched_variant
    ON public.shop_stock_unmatched (connection_id, platform_variant_id);

-- Who carries a SKU, asked at every write of a product.
CREATE INDEX variant_merchant_sku ON public.variant (merchant_sku);

-- No code: the SKU went to other goods than its code was set for.
ALTER TABLE public.sku_classification ALTER COLUMN hs_code DROP NOT NULL;
