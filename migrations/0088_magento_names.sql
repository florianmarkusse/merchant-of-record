-- New enum values for Magento (Adobe Commerce / Magento 2): committed before
-- `0089_magento.sql` uses them in CHECK constraints.

ALTER TYPE public.shop_platform ADD VALUE 'magento';
ALTER TYPE public.shop_token_mode ADD VALUE 'static_credential';
CREATE TYPE public.shop_sync_mode AS ENUM ('webhooks', 'polling');
