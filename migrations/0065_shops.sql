-- Our app in merchants' shops, the shops that installed it, and what they send us
-- (docs/design-storefront.md §3, §9). What is encrypted is sealed by
-- `mor.sealed` under the key numbered `sealed_with`, bound to its row.

CREATE TYPE public.shop_platform AS ENUM ('fake');
CREATE TYPE public.shop_token_mode AS ENUM ('signed_key', 'refresh_token');
CREATE TYPE public.shop_connection_state AS ENUM ('connected', 'needs_reconnect', 'uninstalled');

ALTER TYPE public.actor_kind ADD VALUE 'merchant_shop';
ALTER TYPE public.aggregate_type ADD VALUE 'shop_app';
ALTER TYPE public.aggregate_type ADD VALUE 'shop_connection';
ALTER TYPE public.message_type ADD VALUE 'shop_inbox_stored';
ALTER TYPE public.message_type ADD VALUE 'shop_notice_unmatched';
ALTER TYPE public.message_type ADD VALUE 'shop_connected';
ALTER TYPE public.message_type ADD VALUE 'shop_access_due';
ALTER TYPE public.message_type ADD VALUE 'shop_access_doubted';
ALTER TYPE public.consumer_name ADD VALUE 'shop_inbox_decode';
ALTER TYPE public.consumer_name ADD VALUE 'shop_notice_match';
ALTER TYPE public.consumer_name ADD VALUE 'shop_access_renew';

CREATE TABLE public.shop_app (
    id uuid PRIMARY KEY,
    platform public.shop_platform NOT NULL,
    kind public.provider_account_kind NOT NULL,
    name text NOT NULL UNIQUE CHECK (name <> ''),
    base_url text NOT NULL,
    timeout_ms integer NOT NULL CHECK (timeout_ms > 0),
    token_mode public.shop_token_mode NOT NULL,
    client_id text NOT NULL CHECK (client_id <> ''),
    client_secret bytea NOT NULL,
    signing_key_id text CHECK (signing_key_id <> ''),
    signing_key bytea,
    sealed_with integer NOT NULL CHECK (sealed_with >= 1),
    created_at timestamp with time zone NOT NULL,
    CONSTRAINT shop_app_signing_key_check CHECK (
        num_nonnulls(signing_key_id, signing_key)
        = CASE token_mode WHEN 'signed_key' THEN 2 ELSE 0 END
    )
);

-- `access_number` counts the tokens the shop gave us: the newest is in force.
CREATE TABLE public.shop_connection (
    id uuid PRIMARY KEY,
    app_id uuid NOT NULL REFERENCES public.shop_app (id),
    merchant_id uuid NOT NULL REFERENCES public.merchant (id),
    shop_domain text NOT NULL CHECK (shop_domain ~ '^[a-z0-9][a-z0-9.-]*$'),
    state public.shop_connection_state NOT NULL,
    access_number integer NOT NULL CHECK (access_number >= 1),
    access_token bytea,
    access_ends_at timestamp with time zone,
    refresh_token bytea,
    sealed_with integer CHECK (sealed_with >= 1),
    connected_at timestamp with time zone NOT NULL,
    UNIQUE (app_id, shop_domain),
    UNIQUE (merchant_id, id),
    -- Tokens the shop refused are not kept.
    CONSTRAINT shop_connection_access_check CHECK (
        num_nonnulls(access_token, access_ends_at, sealed_with)
        = CASE state WHEN 'connected' THEN 3 ELSE 0 END
        AND (state = 'connected' OR refresh_token IS NULL)
    )
);

CREATE TABLE public.shop_connection_change (
    connection_id uuid NOT NULL REFERENCES public.shop_connection (id),
    number integer NOT NULL CHECK (number >= 1),
    state public.shop_connection_state NOT NULL,
    changed_at timestamp with time zone NOT NULL,
    actor_kind public.actor_kind NOT NULL,
    actor_id text NOT NULL,
    PRIMARY KEY (connection_id, number)
);

CREATE TRIGGER shop_connection_change_append_only BEFORE DELETE OR UPDATE ON public.shop_connection_change FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

-- Whose shop it is, set by staff before it installs the app: the highest number holds.
CREATE TABLE public.shop_link (
    app_id uuid NOT NULL REFERENCES public.shop_app (id),
    shop_domain text NOT NULL CHECK (shop_domain ~ '^[a-z0-9][a-z0-9.-]*$'),
    number integer NOT NULL CHECK (number >= 1),
    merchant_id uuid NOT NULL REFERENCES public.merchant (id),
    created_at timestamp with time zone NOT NULL,
    actor_kind public.actor_kind NOT NULL,
    actor_id text NOT NULL,
    PRIMARY KEY (app_id, shop_domain, number)
);

CREATE TRIGGER shop_link_append_only BEFORE DELETE OR UPDATE ON public.shop_link FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

-- Unique on the platform's own id and not on the body, as a shop uninstalled twice may
-- send the same bytes. A platform that gives none sends a repeat as a new row.
CREATE TABLE public.shop_inbox (
    id uuid PRIMARY KEY,
    app_id uuid NOT NULL REFERENCES public.shop_app (id),
    delivery_id text CHECK (delivery_id <> ''),
    shop_domain text NOT NULL,
    topic text NOT NULL,
    body bytea NOT NULL,
    received_at timestamp with time zone NOT NULL,
    UNIQUE (app_id, delivery_id)
);

CREATE TRIGGER shop_inbox_append_only BEFORE DELETE OR UPDATE ON public.shop_inbox FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

CREATE TABLE public.shop_notice_unmatched (
    inbox_id uuid PRIMARY KEY REFERENCES public.shop_inbox (id),
    app_id uuid NOT NULL REFERENCES public.shop_app (id),
    shop_domain text NOT NULL,
    recorded_at timestamp with time zone NOT NULL
);

CREATE INDEX shop_notice_unmatched_shop ON public.shop_notice_unmatched (app_id, shop_domain);

-- What a product is in the shop it came from; empty for one made by hand.
ALTER TABLE public.product
    ADD COLUMN connection_id uuid,
    ADD COLUMN platform_product_id text CHECK (platform_product_id <> ''),
    ADD COLUMN platform_version text CHECK (platform_version <> ''),
    ADD CONSTRAINT product_connection_fkey
        FOREIGN KEY (merchant_id, connection_id)
        REFERENCES public.shop_connection (merchant_id, id),
    ADD CONSTRAINT product_platform_key UNIQUE (connection_id, platform_product_id),
    ADD CONSTRAINT product_id_connection_key UNIQUE (id, connection_id),
    ADD CONSTRAINT product_platform_check CHECK (
        num_nonnulls(connection_id, platform_product_id, platform_version) IN (0, 3)
    );

ALTER TABLE public.variant
    ADD COLUMN connection_id uuid,
    ADD COLUMN platform_variant_id text CHECK (platform_variant_id <> ''),
    ADD CONSTRAINT variant_connection_fkey
        FOREIGN KEY (product_id, connection_id)
        REFERENCES public.product (id, connection_id),
    ADD CONSTRAINT variant_platform_key UNIQUE (connection_id, platform_variant_id),
    ADD CONSTRAINT variant_platform_check CHECK (
        (connection_id IS NULL) = (platform_variant_id IS NULL)
    );
