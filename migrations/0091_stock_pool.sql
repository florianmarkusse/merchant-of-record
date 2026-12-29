-- One count of goods, which one variant draws on or several (docs/design-storefront.md
-- §3, §7), in place of a variant's own stock or one count for all of a product.

CREATE TABLE public.stock_pool (
    id uuid PRIMARY KEY,
    connection_id uuid REFERENCES public.shop_connection (id), -- empty: made by hand
    platform_item_id text CHECK (platform_item_id <> ''), -- what the shop counts
    quantity integer, -- below zero once oversold; empty: not counted
    UNIQUE (connection_id, platform_item_id),
    UNIQUE (id, connection_id),
    CONSTRAINT stock_pool_platform_check
        CHECK (num_nonnulls(connection_id, platform_item_id) IN (0, 2))
);

-- The pools of what there is take the id of their variant, or of their product where
-- that has one count. So what was taken of a variant that is gone names its pool too.
INSERT INTO public.stock_pool (id, connection_id, platform_item_id, quantity)
SELECT v.id, v.connection_id, v.platform_item_id, v.stock
FROM public.variant v JOIN public.product p ON p.id = v.product_id
WHERE p.shared_stock IS NULL
ORDER BY v.id;

-- The item is named as BigCommerce's module names it (`mor.shops.bigcommerce`).
INSERT INTO public.stock_pool (id, connection_id, platform_item_id, quantity)
SELECT p.id, p.connection_id, 'product-' || s.platform_product_id, p.shared_stock
FROM public.product p JOIN public.shop_product s ON s.id = p.id
WHERE p.shared_stock IS NOT NULL
ORDER BY p.id;

ALTER TABLE public.variant ADD COLUMN stock_pool_id uuid;

WITH held AS (
    SELECT v.id FROM public.variant v ORDER BY v.id FOR UPDATE
)
UPDATE public.variant v
SET stock_pool_id = (
    SELECT CASE WHEN p.shared_stock IS NULL THEN v.id ELSE p.id END
    FROM public.product p WHERE p.id = v.product_id
)
FROM held WHERE held.id = v.id;

-- What was taken or held back, of the shop's stock.
ALTER TABLE public.stock_taking
    ADD COLUMN stock_pool_id uuid, -- empty: of the merchant's number
    DROP CONSTRAINT stock_taking_variant_id_number_key;

-- Fills the new column of the rows there are, once, and numbers them by pool.
ALTER TABLE public.stock_taking DISABLE TRIGGER stock_taking_append_only;

WITH held AS (
    SELECT t.attempt_id, t.variant_id FROM public.stock_taking t
    ORDER BY t.attempt_id, t.variant_id FOR UPDATE
), pooled AS (
    -- Those of one variant are numbered as they were made; those of several that share a
    -- count follow each other by their payments' times.
    SELECT t.attempt_id, t.variant_id, t.number, t.quantity_id,
           CASE WHEN t.quantity_id IS NULL AND p.shared_stock IS NOT NULL
                THEN a.created_at ELSE '-infinity' END AS made_at,
           CASE WHEN t.quantity_id IS NOT NULL THEN NULL
                WHEN p.shared_stock IS NOT NULL THEN p.id
                ELSE t.variant_id END AS stock_pool_id
    FROM public.stock_taking t
    JOIN public.payment_attempt a ON a.id = t.attempt_id
    LEFT JOIN public.variant v ON v.id = t.variant_id
    LEFT JOIN public.product p ON p.id = coalesce(t.product_id, v.product_id)
)
UPDATE public.stock_taking t
SET stock_pool_id = (
        SELECT n.stock_pool_id FROM pooled n
        WHERE n.attempt_id = t.attempt_id AND n.variant_id = t.variant_id
    ),
    number = (
        SELECT count(*) FROM pooled n JOIN pooled o
          ON (o.stock_pool_id = n.stock_pool_id
              OR (o.quantity_id = n.quantity_id AND o.variant_id = n.variant_id))
          AND (o.made_at, o.number, o.attempt_id, o.variant_id)
            <= (n.made_at, n.number, n.attempt_id, n.variant_id)
        WHERE n.attempt_id = t.attempt_id AND n.variant_id = t.variant_id
    )
FROM held
WHERE held.attempt_id = t.attempt_id AND held.variant_id = t.variant_id;

ALTER TABLE public.stock_taking ENABLE TRIGGER stock_taking_append_only;

ALTER TABLE public.stock_hold ADD COLUMN stock_pool_id uuid;

WITH held AS (
    SELECT h.order_id, h.variant_id FROM public.stock_hold h
    ORDER BY h.order_id, h.variant_id FOR UPDATE
)
UPDATE public.stock_hold h
SET stock_pool_id = coalesce(
    (SELECT p.id FROM public.product p
     WHERE p.shared_stock IS NOT NULL AND p.id = coalesce(
         h.product_id,
         (SELECT v.product_id FROM public.variant v WHERE v.id = h.variant_id)
     )),
    h.variant_id
)
FROM held
WHERE held.order_id = h.order_id AND held.variant_id = h.variant_id;

ALTER TABLE public.variant
    DROP CONSTRAINT variant_platform_check,
    DROP COLUMN stock,
    DROP COLUMN platform_item_id,
    ALTER COLUMN stock_pool_id SET NOT NULL,
    ADD CONSTRAINT variant_platform_check
        CHECK (num_nonnulls(connection_id, platform_variant_id) IN (0, 2)),
    ADD CONSTRAINT variant_stock_pool_id_fkey
        FOREIGN KEY (stock_pool_id) REFERENCES public.stock_pool (id),
    -- A shop's variant draws on a pool of that shop.
    ADD CONSTRAINT variant_stock_pool_shop_fkey
        FOREIGN KEY (stock_pool_id, connection_id)
        REFERENCES public.stock_pool (id, connection_id);

CREATE INDEX variant_stock_pool ON public.variant (stock_pool_id);

ALTER TABLE public.product DROP COLUMN shared_stock;

-- `number` is from 1 per pool, or per variant of a merchant's number, as they were made.
-- No foreign key to the pool, which goes with its shop.
ALTER TABLE public.stock_taking
    DROP COLUMN product_id,
    ADD CONSTRAINT stock_taking_source_check
        CHECK (num_nonnulls(quantity_id, stock_pool_id) = 1);

CREATE UNIQUE INDEX stock_taking_of_pool ON public.stock_taking (stock_pool_id, number)
    WHERE stock_pool_id IS NOT NULL;
CREATE UNIQUE INDEX stock_taking_of_number
    ON public.stock_taking (quantity_id, variant_id, number)
    WHERE quantity_id IS NOT NULL;
CREATE INDEX stock_taking_variant ON public.stock_taking (variant_id);

DROP INDEX public.stock_hold_in_force;
ALTER TABLE public.stock_hold
    DROP COLUMN product_id,
    ALTER COLUMN stock_pool_id SET NOT NULL;
CREATE INDEX stock_hold_in_force ON public.stock_hold (stock_pool_id)
    WHERE released_at IS NULL;
