-- What carriers do with parcels that come back, what merchants choose for theirs, and
-- the return window of a destroyed parcel (docs/design-refunds.md §8).

ALTER TABLE public.shipment
    DROP CONSTRAINT shipment_return_window_check,
    ADD CONSTRAINT shipment_return_window_check CHECK (
        CASE tracking_status
            WHEN 'delivered' THEN return_window_ends_at IS NOT NULL
            WHEN 'returned' THEN true
            WHEN 'destroyed' THEN true
            ELSE return_window_ends_at IS NULL
        END
    );

-- What a service does with a parcel it cannot deliver. No row says the same as
-- `unknown`.
CREATE TYPE public.undeliverable_outcome AS ENUM ('returned', 'destroyed', 'unknown');

CREATE TABLE public.undeliverable_rule (
    load_id uuid NOT NULL REFERENCES public.market_load (id),
    line_no integer NOT NULL,
    service text NOT NULL,
    country_iso2 character(2),
    group_code text,
    outcome public.undeliverable_outcome NOT NULL,
    status public.research_status NOT NULL,
    source text NOT NULL,
    PRIMARY KEY (load_id, line_no),
    FOREIGN KEY (load_id, service) REFERENCES public.shipping_service (load_id, code),
    FOREIGN KEY (load_id, country_iso2) REFERENCES public.market_country (load_id, iso2),
    FOREIGN KEY (load_id, group_code) REFERENCES public.market_group (load_id, code),
    CHECK (country_iso2 IS NULL OR group_code IS NULL)
);

CREATE TRIGGER undeliverable_rule_append_only BEFORE DELETE OR UPDATE ON public.undeliverable_rule FOR EACH ROW EXECUTE FUNCTION public.market_refuse_change();

-- Which services carry a parcel back from a buyer's country, and to where.
CREATE TABLE public.return_service (
    load_id uuid NOT NULL REFERENCES public.market_load (id),
    line_no integer NOT NULL,
    service text NOT NULL,
    from_iso2 character(2),
    from_group text,
    to_iso2 character(2),
    to_group text,
    standing public.row_standing NOT NULL,
    source text NOT NULL,
    PRIMARY KEY (load_id, line_no),
    FOREIGN KEY (load_id, service) REFERENCES public.shipping_service (load_id, code),
    FOREIGN KEY (load_id, from_iso2) REFERENCES public.market_country (load_id, iso2),
    FOREIGN KEY (load_id, from_group) REFERENCES public.market_group (load_id, code),
    FOREIGN KEY (load_id, to_iso2) REFERENCES public.market_country (load_id, iso2),
    FOREIGN KEY (load_id, to_group) REFERENCES public.market_group (load_id, code),
    CHECK ((from_iso2 IS NULL) <> (from_group IS NULL)),
    CHECK ((to_iso2 IS NULL) <> (to_group IS NULL))
);

CREATE TRIGGER return_service_append_only BEFORE DELETE OR UPDATE ON public.return_service FOR EACH ROW EXECUTE FUNCTION public.market_refuse_change();

-- What a merchant wants done with goods sent back: one row per time it set them, whole,
-- the newest in force, with a choice for every buyer country it named and a default
-- (country null).
CREATE TABLE public.merchant_return_settings (
    id uuid PRIMARY KEY,
    merchant_id uuid NOT NULL REFERENCES public.merchant (id),
    number integer NOT NULL CHECK (number >= 1),
    created_at timestamp with time zone NOT NULL,
    actor_kind public.actor_kind NOT NULL,
    actor_id text NOT NULL,
    UNIQUE (merchant_id, number)
);

CREATE TRIGGER merchant_return_settings_append_only BEFORE DELETE OR UPDATE ON public.merchant_return_settings FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

CREATE TYPE public.return_choice AS ENUM ('keep_it', 'return_to');

CREATE TABLE public.merchant_return_choice (
    id uuid PRIMARY KEY,
    settings_id uuid NOT NULL REFERENCES public.merchant_return_settings (id),
    buyer_country character(2),
    choice public.return_choice NOT NULL,
    name text CHECK (name <> ''),
    email text CHECK (email <> ''),
    phone_dial_code text CHECK (phone_dial_code ~ '^\+[0-9]{1,4}$'),
    phone_number text CHECK (phone_number ~ '^[0-9]{4,15}$'),
    line1 text CHECK (line1 <> ''),
    line2 text,
    city text CHECK (city <> ''),
    region text,
    postcode text,
    country character(2),
    UNIQUE NULLS NOT DISTINCT (settings_id, buyer_country),
    CONSTRAINT merchant_return_choice_address CHECK (
        num_nonnulls(name, email, phone_dial_code, phone_number, line1, city, country)
        = CASE choice WHEN 'return_to' THEN 7 ELSE 0 END
        AND (choice = 'return_to' OR num_nonnulls(line2, region, postcode) = 0)
    )
);

CREATE TRIGGER merchant_return_choice_append_only BEFORE DELETE OR UPDATE ON public.merchant_return_choice FOR EACH ROW EXECUTE FUNCTION public.refuse_change();
