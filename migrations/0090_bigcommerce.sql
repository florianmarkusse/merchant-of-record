ALTER TYPE public.shop_platform ADD VALUE 'bigcommerce';

-- NULL leaves each variant in its own pool. A product count includes zero.
ALTER TABLE public.product ADD COLUMN shared_stock integer CHECK (shared_stock >= 0);
-- Preserve membership even if the shop later removes a variant. Like variant_id
-- these survive shop erasure. Earlier takings were all independent.
ALTER TABLE public.stock_taking ADD COLUMN product_id uuid;
CREATE INDEX stock_taking_product ON public.stock_taking (product_id)
    WHERE quantity_id IS NULL;
ALTER TABLE public.stock_hold ADD COLUMN product_id uuid;
