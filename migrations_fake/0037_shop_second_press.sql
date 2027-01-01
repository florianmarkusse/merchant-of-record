-- What our extension in a fake shop keeps (docs/design-in-shop.md §2): of a cart's last
-- checkout its address and the lines it was for, and the countries we sell into, as last
-- heard, with when it asks again.

ALTER TABLE fake_vendor.shop_fake_cart
    ADD COLUMN checkout_address text,
    ADD COLUMN checkout_lines text;

ALTER TABLE fake_vendor.shop_fake_shop
    ADD COLUMN countries text NOT NULL DEFAULT '[]',
    ADD COLUMN countries_ask_at timestamp with time zone;
