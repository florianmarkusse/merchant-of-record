-- A buyer's details go 7 days after its checkout ended (docs/design-in-shop.md §2).

ALTER TYPE public.message_type ADD VALUE 'checkout_details_erasure_due';
ALTER TYPE public.consumer_name ADD VALUE 'checkout_details_erase';

-- An erased address keeps its country, as quotes point at it, and nothing of the person.
ALTER TABLE public.checkout_address
    ADD COLUMN erased_at timestamp with time zone,
    ALTER COLUMN name DROP NOT NULL,
    ALTER COLUMN email DROP NOT NULL,
    ALTER COLUMN phone_dial_code DROP NOT NULL,
    ALTER COLUMN phone_number DROP NOT NULL,
    ALTER COLUMN line1 DROP NOT NULL,
    ALTER COLUMN city DROP NOT NULL,
    ADD CONSTRAINT checkout_address_erased_check CHECK (
        CASE WHEN erased_at IS NULL
            THEN num_nonnulls(name, email, phone_dial_code, phone_number, line1, city) = 6
            ELSE num_nonnulls(name, email, phone_dial_code, phone_number, line1, line2,
                              city, region, postcode) = 0
        END
    );

-- Erasing it once is the one change allowed, and never of the address of an order. The
-- CHECK above says what goes with `erased_at`.
CREATE FUNCTION public.checkout_address_only_erased() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  IF TG_OP = 'DELETE' OR OLD.erased_at IS NOT NULL OR NEW.erased_at IS NULL
     OR NEW.id <> OLD.id OR NEW.session_id <> OLD.session_id
     OR NEW.country <> OLD.country OR NEW.created_at <> OLD.created_at THEN
    RAISE EXCEPTION 'checkout_address is append-only: % refused', TG_OP;
  END IF;
  IF EXISTS (SELECT 1 FROM public.order_ o
             WHERE o.session_id = OLD.session_id AND o.address_id = OLD.id) THEN
    RAISE EXCEPTION 'checkout_address % is that of an order', OLD.id;
  END IF;
  RETURN NEW;
END $$;
DROP TRIGGER checkout_address_append_only ON public.checkout_address;
CREATE TRIGGER checkout_address_only_erased BEFORE DELETE OR UPDATE ON public.checkout_address FOR EACH ROW EXECUTE FUNCTION public.checkout_address_only_erased();

-- The digest is of a body with the buyer's details, so it goes with them.
ALTER TABLE public.shop_checkout
    ALTER COLUMN request_sha256 DROP NOT NULL,
    ADD CONSTRAINT shop_checkout_erased_check
        CHECK (request_sha256 IS NOT NULL OR session_id IS NOT NULL);
