-- A merchant's international shop with us, and its buyers' carts
-- (docs/design-storefront.md §3, §6).

ALTER TYPE public.aggregate_type ADD VALUE 'cart';
ALTER TYPE public.message_type ADD VALUE 'cart_expiry_due';
ALTER TYPE public.consumer_name ADD VALUE 'cart_expire';

CREATE TYPE public.storefront_state AS ENUM ('preview', 'live', 'paused', 'closed');

CREATE TABLE public.storefront (
    id uuid PRIMARY KEY,
    merchant_id uuid NOT NULL UNIQUE REFERENCES public.merchant (id),
    slug text NOT NULL UNIQUE,
    state public.storefront_state NOT NULL,
    preview_token text NOT NULL UNIQUE CHECK (length(preview_token) >= 43),
    marketplace_listed boolean NOT NULL,
    created_at timestamp with time zone NOT NULL,
    -- One label of a host name.
    CONSTRAINT storefront_slug_check
        CHECK (slug ~ '^[a-z0-9]+(-[a-z0-9]+)*$' AND length(slug) <= 63)
);

-- Every state it was in: the highest number is the one it has.
CREATE TABLE public.storefront_change (
    storefront_id uuid NOT NULL REFERENCES public.storefront (id),
    number integer NOT NULL CHECK (number >= 1),
    state public.storefront_state NOT NULL,
    changed_at timestamp with time zone NOT NULL,
    actor_kind public.actor_kind NOT NULL,
    actor_id text NOT NULL,
    PRIMARY KEY (storefront_id, number)
);
CREATE TRIGGER storefront_change_append_only BEFORE DELETE OR UPDATE ON public.storefront_change FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

-- Which storefront a session was started in; empty for one of the API.
ALTER TABLE public.checkout_session
    ADD COLUMN storefront_id uuid REFERENCES public.storefront (id);

CREATE TABLE public.cart (
    id uuid PRIMARY KEY,
    storefront_id uuid NOT NULL REFERENCES public.storefront (id),
    -- SHA-256 of what the buyer's cookie holds, so that no copy of ours opens a cart.
    token_digest bytea NOT NULL UNIQUE CHECK (length(token_digest) = 32),
    session_id uuid REFERENCES public.checkout_session (id), -- the newest made from it
    changed_at timestamp with time zone NOT NULL
);

-- `variant_id` has no foreign key: a shop takes a variant away without waiting for a
-- cart, and the cart then says that it is gone.
CREATE TABLE public.cart_line (
    cart_id uuid NOT NULL REFERENCES public.cart (id),
    variant_id uuid NOT NULL,
    position integer NOT NULL CHECK (position >= 1),
    quantity integer NOT NULL CHECK (quantity >= 1),
    PRIMARY KEY (cart_id, variant_id),
    UNIQUE (cart_id, position)
);

-- One for each merchant with a shop. Its slug is of its id, as only code makes one of a
-- name. No prod database exists yet, so these are of dev and the sandbox.
INSERT INTO public.storefront
  (id, merchant_id, slug, state, preview_token, marketplace_listed, created_at)
SELECT uuidv7(), c.merchant_id,
       'shop-' || right(replace(c.merchant_id::text, '-', ''), 12),
       (CASE WHEN bool_and(c.state = 'uninstalled') THEN 'closed' ELSE 'preview' END)
         ::public.storefront_state,
       replace(gen_random_uuid()::text || gen_random_uuid()::text, '-', ''),
       false, min(c.connected_at)
FROM public.shop_connection c GROUP BY c.merchant_id;

INSERT INTO public.storefront_change
  (storefront_id, number, state, changed_at, actor_kind, actor_id)
SELECT s.id, 1, s.state, s.created_at, 'system', 'migration_0078'
FROM public.storefront s;
