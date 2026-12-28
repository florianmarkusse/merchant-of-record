-- How many the storefront sells, and what a payment takes of it
-- (docs/design-storefront.md §7); and a payment its buyer left open is ended
-- (docs/design-payments.md §4).

ALTER TYPE public.message_type ADD VALUE 'payment_abandon_due';
ALTER TYPE public.consumer_name ADD VALUE 'psp_payment_abandon';

-- A variant a shop named to us: its id is the `variant`'s, also once the shop took it
-- away and brings it back, so what was counted of it goes on. It goes with the shop.
CREATE TABLE public.shop_variant (
    id uuid PRIMARY KEY,
    connection_id uuid NOT NULL REFERENCES public.shop_connection (id),
    platform_variant_id text NOT NULL CHECK (platform_variant_id <> ''),
    UNIQUE (connection_id, platform_variant_id),
    UNIQUE (id, connection_id)
);

INSERT INTO public.shop_variant (id, connection_id, platform_variant_id)
SELECT id, connection_id, platform_variant_id FROM public.variant
WHERE connection_id IS NOT NULL;

ALTER TABLE public.variant
    ADD CONSTRAINT variant_shop_variant_fkey
        FOREIGN KEY (id, connection_id)
        REFERENCES public.shop_variant (id, connection_id);

-- What a line was made of; empty for one of the API. No foreign key: a shop takes a
-- variant away without waiting for a checkout.
ALTER TABLE public.checkout_session_line ADD COLUMN variant_id uuid;

-- How many the merchant lets us sell, from when it said so: of one variant, or of each
-- variant of the shop where `variant_id` is empty. The highest number holds. An empty
-- quantity takes back what it said before.
CREATE TABLE public.storefront_quantity (
    id uuid PRIMARY KEY,
    connection_id uuid NOT NULL REFERENCES public.shop_connection (id),
    variant_id uuid,
    number integer NOT NULL CHECK (number >= 1),
    quantity integer CHECK (quantity >= 0),
    created_at timestamp with time zone NOT NULL,
    actor_kind public.actor_kind NOT NULL,
    actor_id text NOT NULL,
    UNIQUE NULLS NOT DISTINCT (connection_id, variant_id, number),
    CONSTRAINT storefront_quantity_variant_fkey
        FOREIGN KEY (variant_id, connection_id)
        REFERENCES public.shop_variant (id, connection_id)
);

CREATE TRIGGER storefront_quantity_append_only BEFORE DELETE OR UPDATE ON public.storefront_quantity FOR EACH ROW EXECUTE FUNCTION public.shop_price_answer_guard();

-- What a payment took. It counts until the attempt ends without money for an order, which
-- its state says. It stays with the order when the shop is deleted, so it names the variant
-- and the merchant's number without a foreign key.
CREATE TABLE public.stock_taking (
    attempt_id uuid NOT NULL REFERENCES public.payment_attempt (id),
    variant_id uuid NOT NULL,
    number integer NOT NULL CHECK (number >= 1), -- from 1 per variant, as they were made
    quantity integer NOT NULL CHECK (quantity >= 1),
    quantity_id uuid, -- the merchant's number it is of; empty: of the shop's stock
    there_were integer, -- that number, or the stock then; empty: the shop does not count it
    PRIMARY KEY (attempt_id, variant_id),
    UNIQUE (variant_id, number),
    CONSTRAINT stock_taking_there_were_check
        CHECK (quantity <= there_were AND (quantity_id IS NULL OR there_were IS NOT NULL))
);

CREATE TRIGGER stock_taking_append_only BEFORE DELETE OR UPDATE ON public.stock_taking FOR EACH ROW EXECUTE FUNCTION public.refuse_change();
