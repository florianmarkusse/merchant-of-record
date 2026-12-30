-- Selling inside the merchant's own shop (docs/design-in-shop.md §2).

-- What our extension there signs its requests with, sealed. A shop with one sells so.
ALTER TABLE public.shop_connection
    ADD COLUMN extension_key bytea,
    ADD COLUMN extension_key_sealed_with integer
        CHECK (extension_key_sealed_with >= 1),
    ADD CONSTRAINT shop_connection_extension_key_check CHECK (
        num_nonnulls(extension_key, extension_key_sealed_with) IN (0, 2)
        AND (state <> 'uninstalled' OR extension_key IS NULL)
    );

-- Each key a merchant made (`selling`) or took away, and who did.
CREATE TABLE public.shop_extension_change (
    connection_id uuid NOT NULL REFERENCES public.shop_connection (id),
    number integer NOT NULL CHECK (number >= 1),
    selling boolean NOT NULL,
    created_at timestamp with time zone NOT NULL,
    actor_kind public.actor_kind NOT NULL,
    actor_id text NOT NULL,
    PRIMARY KEY (connection_id, number)
);
CREATE TRIGGER shop_extension_change_append_only BEFORE DELETE OR UPDATE ON public.shop_extension_change FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

-- Where a checkout came from: a storefront, a shop, or neither for one of the API.
-- `country`: where its buyer said to live before it had an address.
ALTER TABLE public.checkout_session
    ADD COLUMN connection_id uuid REFERENCES public.shop_connection (id),
    ADD COLUMN country character(2),
    ADD CONSTRAINT checkout_session_source_check
        CHECK (num_nonnulls(storefront_id, connection_id) <= 1);

-- A request of a shop's extension, for good: one sent again gets the same checkout.
-- `session_id` is filled in before the transaction that inserts the row commits.
CREATE TABLE public.shop_checkout (
    connection_id uuid NOT NULL REFERENCES public.shop_connection (id),
    request_id text NOT NULL CHECK (request_id <> ''),
    request_sha256 bytea NOT NULL CHECK (length(request_sha256) = 32),
    session_id uuid UNIQUE REFERENCES public.checkout_session (id),
    created_at timestamp with time zone NOT NULL,
    PRIMARY KEY (connection_id, request_id)
);
