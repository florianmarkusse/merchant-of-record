-- Where the fake shop's admin finds our app's page (docs/design-storefront.md §9). Empty
-- for an app registered before; the seed registers it again.

ALTER TABLE fake_vendor.shop_fake_app ADD COLUMN app_url text;
