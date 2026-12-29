-- Magento (Adobe Commerce / Magento 2) shop platform, non-expiring static credentials,
-- polling-only sync, and per-shop media origins (docs/design-storefront.md §2, §6, §9, §12).

ALTER TABLE public.shop_app
    ADD COLUMN sync_mode public.shop_sync_mode NOT NULL DEFAULT 'webhooks',
    ALTER COLUMN client_id DROP NOT NULL,
    ALTER COLUMN client_secret DROP NOT NULL,
    ALTER COLUMN sealed_with DROP NOT NULL;

ALTER TABLE public.shop_app
    ALTER COLUMN sync_mode DROP DEFAULT;

ALTER TABLE public.shop_app
    ADD CONSTRAINT shop_app_client_credentials_check CHECK (
        num_nonnulls(client_id, client_secret, sealed_with)
        = CASE token_mode WHEN 'static_credential' THEN 0 ELSE 3 END
    );

ALTER TABLE public.shop_connection
    DROP CONSTRAINT shop_connection_access_check,
    ADD COLUMN media_origin text CHECK (media_origin ~ '^https://[a-z0-9.-]+(:[0-9]+)?$'),
    ADD CONSTRAINT shop_connection_access_check CHECK (
        num_nonnulls(access_token, sealed_with)
        = CASE state WHEN 'connected' THEN 2 ELSE 0 END
        AND (state = 'connected' OR (access_ends_at IS NULL AND refresh_token IS NULL))
    );
