-- A product's category follows from our HS code for it, unless a person chose another
-- (docs/design-storefront.md §4). Nothing wrote the column yet but the seed.

-- Loads made before this name no prefixes: the next load does.
ALTER TABLE public.market_category ADD COLUMN hs_prefixes text[] NOT NULL DEFAULT '{}';
ALTER TABLE public.market_category ALTER COLUMN hs_prefixes DROP DEFAULT;

ALTER TABLE public.product DROP COLUMN category;

-- The highest number per product is in force, no category being that the code decides.
CREATE TABLE public.product_category_choice (
    product_id uuid NOT NULL REFERENCES public.product (id),
    number integer NOT NULL CHECK (number >= 1),
    category text CHECK (category <> ''),
    created_at timestamp with time zone NOT NULL,
    actor_kind public.actor_kind NOT NULL,
    actor_id text NOT NULL,
    PRIMARY KEY (product_id, number)
);

CREATE TRIGGER product_category_choice_append_only BEFORE DELETE OR UPDATE ON public.product_category_choice FOR EACH ROW EXECUTE FUNCTION public.refuse_change();
