-- Whether a shop's prices include tax, and how its merchant says to read them then;
-- and who set a product's own values last (docs/design-storefront.md §4, §9).

-- Empty: not read yet. `tax_setting_number` counts how often it was read as another
-- than before, so that an answer holds for one of them.
ALTER TABLE public.shop_connection
    ADD COLUMN prices_include_tax boolean,
    ADD COLUMN tax_setting_number integer NOT NULL DEFAULT 0 CHECK (tax_setting_number >= 0),
    ADD CONSTRAINT shop_connection_tax_setting_check
        CHECK (prices_include_tax IS NULL OR tax_setting_number >= 1);
ALTER TABLE public.shop_connection ALTER COLUMN tax_setting_number DROP DEFAULT;

CREATE TYPE public.price_reading AS ENUM ('as_listed', 'tax_taken_out');

-- What the merchant answered: the highest number holds, while the setting it was given
-- for does.
CREATE TABLE public.shop_price_answer (
    connection_id uuid NOT NULL REFERENCES public.shop_connection (id),
    number integer NOT NULL CHECK (number >= 1),
    tax_setting_number integer NOT NULL CHECK (tax_setting_number >= 1),
    reading public.price_reading NOT NULL,
    rate_numerator bigint,
    rate_denominator bigint,
    created_at timestamp with time zone NOT NULL,
    actor_kind public.actor_kind NOT NULL,
    actor_id text NOT NULL,
    PRIMARY KEY (connection_id, number),
    CONSTRAINT shop_price_answer_rate_check CHECK (
        num_nonnulls(rate_numerator, rate_denominator)
        = CASE reading WHEN 'tax_taken_out' THEN 2 ELSE 0 END
    ),
    CONSTRAINT shop_price_answer_rate_size_check CHECK (
        rate_numerator > 0 AND rate_numerator < rate_denominator
    )
);

CREATE FUNCTION public.shop_price_answer_guard() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    IF public.shop_is_being_deleted(OLD.connection_id) THEN
      RETURN OLD;
    END IF;
  END IF;
  RAISE EXCEPTION '% is append-only: % refused', TG_TABLE_NAME, TG_OP;
END $$;

CREATE TRIGGER shop_price_answer_append_only BEFORE DELETE OR UPDATE ON public.shop_price_answer FOR EACH ROW EXECUTE FUNCTION public.shop_price_answer_guard();

-- Of its own origin, weight and maker; empty while they are as it was made.
ALTER TABLE public.product
    ADD COLUMN own_changed_at timestamp with time zone,
    ADD COLUMN own_actor_kind public.actor_kind,
    ADD COLUMN own_actor_id text,
    ADD CONSTRAINT product_own_change_check CHECK (
        num_nonnulls(own_changed_at, own_actor_kind, own_actor_id) IN (0, 3)
    );
