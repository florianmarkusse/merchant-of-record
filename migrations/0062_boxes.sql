-- The boxes a merchant packs in, and a limit of its own for the lookups its storefront
-- starts (docs/design-storefront.md §4, §6).

-- One row per time a merchant set its boxes, whole, the newest in force.
CREATE TABLE public.merchant_box_set (
    id uuid PRIMARY KEY,
    merchant_id uuid NOT NULL REFERENCES public.merchant (id),
    number integer NOT NULL CHECK (number >= 1),
    created_at timestamp with time zone NOT NULL,
    actor_kind public.actor_kind NOT NULL,
    actor_id text NOT NULL,
    UNIQUE (merchant_id, number)
);

CREATE TRIGGER merchant_box_set_append_only BEFORE DELETE OR UPDATE ON public.merchant_box_set FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

-- Sizes are the outside, which is what a carrier measures and bills.
CREATE TABLE public.merchant_box (
    box_set_id uuid NOT NULL REFERENCES public.merchant_box_set (id),
    position integer NOT NULL CHECK (position >= 0),
    name text NOT NULL CHECK (name <> ''),
    length_mm integer NOT NULL CHECK (length_mm BETWEEN 1 AND 10000),
    width_mm integer NOT NULL CHECK (width_mm BETWEEN 1 AND 10000),
    height_mm integer NOT NULL CHECK (height_mm BETWEEN 1 AND 10000),
    weight_g integer NOT NULL CHECK (weight_g BETWEEN 0 AND 1000000),
    max_goods_g integer NOT NULL CHECK (max_goods_g BETWEEN 1 AND 1000000),
    PRIMARY KEY (box_set_id, position)
);

CREATE TRIGGER merchant_box_append_only BEFORE DELETE OR UPDATE ON public.merchant_box FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

-- Counted apart, so that a script on a public page cannot use up what the merchant's own
-- estimates may ask.
CREATE TYPE public.vendor_ask_source AS ENUM ('api', 'storefront');

ALTER TABLE public.merchant_vendor_asks ADD COLUMN source public.vendor_ask_source NOT NULL DEFAULT 'api';
ALTER TABLE public.merchant_vendor_asks ALTER COLUMN source DROP DEFAULT;
ALTER TABLE public.merchant_vendor_asks DROP CONSTRAINT merchant_vendor_asks_pkey;
ALTER TABLE public.merchant_vendor_asks ADD PRIMARY KEY (merchant_id, day, source);
