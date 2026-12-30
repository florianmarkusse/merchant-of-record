-- A paid order kept in the merchant's own shop too (docs/design-in-shop.md §4).

ALTER TYPE public.aggregate_type ADD VALUE 'order_copy';
ALTER TYPE public.message_type ADD VALUE 'order_not_sent';
ALTER TYPE public.message_type ADD VALUE 'order_copy_asked';
ALTER TYPE public.message_type ADD VALUE 'order_copy_cancel_wanted';
ALTER TYPE public.consumer_name ADD VALUE 'order_copy_end';
ALTER TYPE public.consumer_name ADD VALUE 'shop_order_copy';

CREATE TYPE public.copy_stock AS ENUM ('takes_stock', 'records_only');
CREATE TYPE public.order_copy_state AS ENUM (
    'asked', 'made', 'not_taken', 'failed', 'needs_person', 'deduplicating',
    'cancelling', 'cancelled', 'not_wanted'
);
CREATE TYPE public.order_copy_operation AS ENUM ('create', 'cancel');

-- What the platform's orders do and promise; both empty: it takes none from us.
ALTER TABLE public.shop_app
    ADD COLUMN copy_stock public.copy_stock,
    ADD COLUMN copy_guard public.duplicate_guard,
    ADD CONSTRAINT shop_app_copies_check CHECK (
        num_nonnulls(copy_stock, copy_guard) IN (0, 2)
        AND (platform <> 'shopify' OR copy_stock IS NULL) -- its terms forbid it
    );

-- The key that may write orders, apart from the tokens that read. `copy_number` counts
-- the copies made and cancelled in the shop.
ALTER TABLE public.shop_connection
    ADD COLUMN write_key bytea,
    ADD COLUMN write_key_sealed_with integer CHECK (write_key_sealed_with >= 1),
    ADD COLUMN copy_number integer NOT NULL DEFAULT 0 CHECK (copy_number >= 0),
    ADD CONSTRAINT shop_connection_write_key_check CHECK (
        num_nonnulls(write_key, write_key_sealed_with) IN (0, 2)
        AND (state <> 'uninstalled' OR write_key IS NULL)
    );

-- What the shop's `copy_number` was as the read began that gave the count.
ALTER TABLE public.stock_pool
    ADD COLUMN counted_to integer NOT NULL DEFAULT 0 CHECK (counted_to >= 0);

-- Whether a shop gets copies: the highest number holds; no row: it gets none.
CREATE TABLE public.shop_order_setting (
    connection_id uuid NOT NULL REFERENCES public.shop_connection (id),
    number integer NOT NULL CHECK (number >= 1),
    copies boolean NOT NULL,
    created_at timestamp with time zone NOT NULL,
    actor_kind public.actor_kind NOT NULL,
    actor_id text NOT NULL,
    PRIMARY KEY (connection_id, number)
);

CREATE TRIGGER shop_order_setting_append_only BEFORE DELETE OR UPDATE ON public.shop_order_setting FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

-- `takes_stock`: whether the shop was asked to take goods for it, and once it is made,
-- whether it did. `made_number` and `cancelled_number` are the shop's `copy_number`.
CREATE TABLE public.order_copy (
    id uuid PRIMARY KEY,
    order_id uuid NOT NULL REFERENCES public.order_ (id),
    connection_id uuid NOT NULL REFERENCES public.shop_connection (id),
    state public.order_copy_state NOT NULL,
    takes_stock boolean NOT NULL,
    shop_order_id text CHECK (shop_order_id <> ''),
    made_number integer CHECK (made_number >= 1),
    cancelled_number integer CHECK (cancelled_number > made_number),
    detail text,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    UNIQUE (order_id, connection_id),
    CONSTRAINT order_copy_made_check CHECK (
        CASE WHEN state IN ('made', 'cancelling', 'cancelled')
             THEN num_nonnulls(shop_order_id, made_number) = 2
             ELSE made_number IS NULL OR state = 'needs_person' END
    ),
    CONSTRAINT order_copy_cancelled_check CHECK (
        (cancelled_number IS NOT NULL) = (state = 'cancelled')
    )
);

CREATE INDEX order_copy_of_shop ON public.order_copy (connection_id);

-- What the copy sells, as the shop knew it when the order was made.
CREATE TABLE public.order_copy_line (
    copy_id uuid NOT NULL REFERENCES public.order_copy (id),
    line_no integer NOT NULL CHECK (line_no >= 0), -- the order's
    platform_variant_id text NOT NULL CHECK (platform_variant_id <> ''),
    from_stock boolean NOT NULL, -- else of a number the merchant set aside
    PRIMARY KEY (copy_id, line_no)
);

CREATE TRIGGER order_copy_line_append_only BEFORE DELETE OR UPDATE ON public.order_copy_line FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

CREATE TABLE public.order_copy_request (
    id uuid PRIMARY KEY,
    copy_id uuid NOT NULL REFERENCES public.order_copy (id),
    operation public.order_copy_operation NOT NULL,
    number integer NOT NULL CHECK (number >= 1),
    target_shop_order_id text,
    state public.vendor_request_state NOT NULL,
    sends integer NOT NULL DEFAULT 0 CHECK (sends >= 0),
    created_at timestamp with time zone NOT NULL,
    completed_at timestamp with time zone,
    UNIQUE (copy_id, operation, number),
    CONSTRAINT order_copy_request_target_check
        CHECK ((target_shop_order_id IS NOT NULL) = (operation = 'cancel')),
    CONSTRAINT order_copy_request_completed_check
        CHECK ((completed_at IS NOT NULL) = (state IN ('succeeded', 'refused')))
);
