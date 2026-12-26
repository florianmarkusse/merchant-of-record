-- Products, what each still needs before it is sold, and classifying them
-- (docs/design-storefront.md §3, §4).

CREATE TYPE public.product_state AS ENUM ('active', 'inactive');
CREATE TYPE public.suggestion_source AS ENUM ('merchant_code');

-- Who made the goods (docs/merchant-contract.md, term 33). A correction is a new row.
CREATE TABLE public.maker (
    id uuid PRIMARY KEY,
    merchant_id uuid NOT NULL REFERENCES public.merchant (id),
    name text NOT NULL CHECK (name <> ''),
    line1 text NOT NULL CHECK (line1 <> ''),
    line2 text CHECK (line2 <> ''),
    city text NOT NULL CHECK (city <> ''),
    region text CHECK (region <> ''),
    postcode text CHECK (postcode <> ''),
    country character(2) NOT NULL CHECK (country ~ '^[A-Z]{2}$'),
    created_at timestamp with time zone NOT NULL,
    actor_kind public.actor_kind NOT NULL,
    actor_id text NOT NULL,
    UNIQUE (merchant_id, id)
);

CREATE TRIGGER maker_append_only BEFORE DELETE OR UPDATE ON public.maker FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

-- What holds for each product that does not say otherwise.
CREATE TABLE public.catalog_defaults (
    merchant_id uuid PRIMARY KEY REFERENCES public.merchant (id),
    origin_country character(2) CHECK (origin_country ~ '^[A-Z]{2}$'),
    maker_id uuid,
    changed_at timestamp with time zone NOT NULL,
    actor_kind public.actor_kind NOT NULL,
    actor_id text NOT NULL,
    FOREIGN KEY (merchant_id, maker_id) REFERENCES public.maker (merchant_id, id)
);

CREATE TABLE public.product_type_weight (
    merchant_id uuid NOT NULL REFERENCES public.merchant (id),
    product_type text NOT NULL CHECK (product_type <> ''),
    weight_g integer NOT NULL CHECK (weight_g > 0),
    changed_at timestamp with time zone NOT NULL,
    actor_kind public.actor_kind NOT NULL,
    actor_id text NOT NULL,
    PRIMARY KEY (merchant_id, product_type)
);

-- `origin_country`, `weight_g` and `maker_id` are the product's own, for what its
-- variants do not say.
CREATE TABLE public.product (
    id uuid PRIMARY KEY,
    merchant_id uuid NOT NULL REFERENCES public.merchant (id),
    state public.product_state NOT NULL,
    product_type text CHECK (product_type <> ''),
    material text CHECK (material <> ''),
    category text CHECK (category <> ''),
    origin_country character(2) CHECK (origin_country ~ '^[A-Z]{2}$'),
    weight_g integer CHECK (weight_g > 0),
    maker_id uuid,
    option_names text[] NOT NULL,
    image_urls text[] NOT NULL,
    created_at timestamp with time zone NOT NULL,
    actor_kind public.actor_kind NOT NULL,
    actor_id text NOT NULL,
    FOREIGN KEY (merchant_id, maker_id) REFERENCES public.maker (merchant_id, id)
);

CREATE INDEX product_merchant ON public.product (merchant_id);

CREATE TABLE public.product_text (
    product_id uuid NOT NULL REFERENCES public.product (id),
    language text NOT NULL CHECK (language ~ '^[a-z]{2}$'),
    title text NOT NULL CHECK (title <> ''),
    description text NOT NULL,
    PRIMARY KEY (product_id, language)
);

-- A shop may leave a SKU out or give it twice, so neither is refused here: such a
-- variant is not sold. Stock below zero is what a shop shows after an oversale.
CREATE TABLE public.variant (
    id uuid PRIMARY KEY,
    product_id uuid NOT NULL REFERENCES public.product (id),
    position integer NOT NULL CHECK (position >= 0),
    option_values text[] NOT NULL,
    merchant_sku text CHECK (merchant_sku <> ''),
    price_minor bigint NOT NULL CHECK (price_minor >= 0),
    currency public.currency NOT NULL,
    weight_g integer CHECK (weight_g > 0),
    origin_country character(2) CHECK (origin_country ~ '^[A-Z]{2}$'),
    merchant_hs_code text CHECK (merchant_hs_code ~ '^[0-9]{4,10}$'),
    stock integer NOT NULL
);

CREATE INDEX variant_product ON public.variant (product_id);

-- What a source says a product's code is; never the classification itself. The highest
-- number per product and source is what it says now, no code being that it says none.
CREATE TABLE public.classification_suggestion (
    id uuid PRIMARY KEY,
    product_id uuid NOT NULL REFERENCES public.product (id),
    source public.suggestion_source NOT NULL,
    number integer NOT NULL CHECK (number >= 1),
    source_version integer NOT NULL CHECK (source_version >= 1),
    hs_code text CHECK (hs_code ~ '^[0-9]{6,10}$'),
    sureness_percent integer CHECK (sureness_percent BETWEEN 0 AND 100),
    created_at timestamp with time zone NOT NULL,
    UNIQUE (product_id, source, number),
    UNIQUE (product_id, id),
    CHECK (hs_code IS NOT NULL OR sureness_percent IS NULL)
);

CREATE TRIGGER classification_suggestion_append_only BEFORE DELETE OR UPDATE ON public.classification_suggestion FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

-- Our code for a product, and what it was decided from as that read then. The highest
-- number per product is in force; each of its SKUs gets its own sku_classification.
CREATE TABLE public.product_classification (
    id uuid PRIMARY KEY,
    product_id uuid NOT NULL REFERENCES public.product (id),
    number integer NOT NULL CHECK (number >= 1),
    hs_code text NOT NULL CHECK (hs_code ~ '^[0-9]{6,10}$'),
    title text NOT NULL,
    description text NOT NULL,
    product_type text,
    material text,
    merchant_hs_codes text[] NOT NULL,
    created_at timestamp with time zone NOT NULL,
    actor_kind public.actor_kind NOT NULL,
    actor_id text NOT NULL,
    UNIQUE (product_id, number),
    UNIQUE (product_id, id)
);

CREATE TRIGGER product_classification_append_only BEFORE DELETE OR UPDATE ON public.product_classification FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

-- The suggestions that whoever decided was shown: confirmed or corrected.
CREATE TABLE public.product_classification_suggestion (
    product_id uuid NOT NULL,
    product_classification_id uuid NOT NULL,
    suggestion_id uuid NOT NULL,
    PRIMARY KEY (product_classification_id, suggestion_id),
    FOREIGN KEY (product_id, product_classification_id)
        REFERENCES public.product_classification (product_id, id),
    FOREIGN KEY (product_id, suggestion_id)
        REFERENCES public.classification_suggestion (product_id, id)
);

CREATE TRIGGER product_classification_suggestion_append_only BEFORE DELETE OR UPDATE ON public.product_classification_suggestion FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

-- Empty for a SKU classified on its own.
ALTER TABLE public.sku_classification
    ADD COLUMN product_classification_id uuid
        REFERENCES public.product_classification (id);
